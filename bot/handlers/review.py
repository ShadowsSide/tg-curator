from __future__ import annotations

import asyncio
import html
import re
import time
from dataclasses import dataclass, field

from aiogram import BaseMiddleware, F, Router
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, Message, TelegramObject, User as TgUser

from .. import entities as ent
from ..album import ALBUM_MERGE_WINDOW
from ..callbacks import Answer
from ..config import Settings
from ..core import NO_PREVIEW, Core, explicit_reply
from ..db import Prompt
from ..errors import Notice, notice
from ..permissions import ReviewerCheck, ReviewerOnly, ReviewerPolicy
from ..i18n import t
from ..keyboards import AdminUserCB, ReviewCB, route, user_confirm_kb
from ..media import parse_media_ref
from ..render import dump_link_preview, extract_item, message_item, user_link
from ..timeutil import TimeTooFar, parse_time

MAX_REASON = 500
# 回复提示时这些错误可以改了再回复一次，提示保留；其他错误（比如投稿已被别人处理）提示作废
RETRYABLE = ("prompt_text_needed", "custom_time_bad", "custom_time_far", "time_past", "too_long", "text_empty",
             "media_only_photo_video", "media_replace_one", "media_too_many")
REVIEWER_MEDIA = ("pending",)  # 审核员只能在待审核时改媒体
# 命令里的用户 ID：正整数，只认 ASCII 数字（isdigit 也认 ²、全角数字，int() 却不一定能转），位数在 SQLite 整数范围内
USER_ID = re.compile(r"[1-9][0-9]{0,15}")
MAX_ACTIVE_DAYS = 3650


# 按钮 → 提示的种类；FOLD 里的按钮来自面板（理由面板、媒体面板），发提示时把控制按钮消息恢复原样
PROMPT_KIND = {"custom": "time", "edit": "edit", "creason": "reason", "madd": "madd", "mrep": "mrep"}
FOLD = ("creason", "madd", "mrep")
ON_CONTROL = ("time", "reason")  # 回复这些提示成功后，确认回复在控制按钮消息下面（见 _finish）


@dataclass
class _AlbumAnswer:
    """回复“添加 / 替换”提示的一个相册的处理情况。"""
    prompt: Prompt
    until: float  # 到期（monotonic 时间），之后到的部分不认
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)  # 同一个相册的几批依次处理
    error: Notice | None = None  # 第一批失败的原因


def _confirm_toast(action: str) -> str:
    """出确认面板时的提示。删除稿件不可恢复，按钮上写不下（手机上显示不全），放在这里说。"""
    return "toast_confirm_purge" if action == "purge" else "toast_confirm"


def _anonymous_admin(m: Message) -> bool:
    """以群的身份匿名发言的管理员：from_user 是 Telegram 的匿名管理员机器人，看不出是谁。"""
    return m.sender_chat is not None and m.sender_chat.id == m.chat.id


def _actor(m: Message, lang: str) -> TgUser:
    """这条消息算在谁名下（记在稿件上的审核员、改稿人、封禁人）。
    匿名管理员的 from_user 是 Telegram 的匿名管理员机器人，名字是 “Group”：改成“匿名管理员”，
    设了头衔的带上头衔（author_signature），多个匿名管理员时还能分辨。"""
    if not _anonymous_admin(m):
        return m.from_user
    name = (t(lang, "anonymous_admin_titled", title=m.author_signature) if m.author_signature
            else t(lang, "anonymous_admin"))
    return m.from_user.model_copy(update={"first_name": name, "last_name": None})


def _is_owner(m: Message, prompt: Prompt) -> bool:
    """这条消息是不是点按钮的那个人发的。匿名管理员看不出是谁，一律算数。"""
    return m.from_user.id == prompt.user_id or _anonymous_admin(m)


def _parse_user_id(text: str) -> int | None:
    return int(text) if USER_ID.fullmatch(text) else None


def _user_id_arg(command: CommandObject) -> int | None:
    return _parse_user_id((command.args or "").strip())


def _days_arg(command: CommandObject, default: int = 30) -> int:
    """/active 的天数：不是 1 以上的数字就用默认值，太大的按 MAX_ACTIVE_DAYS 算。"""
    arg = (command.args or "").strip()
    if not re.fullmatch(r"[0-9]{1,6}", arg) or int(arg) == 0:
        return default
    return min(int(arg), MAX_ACTIVE_DAYS)


def _clean_reason(text: str) -> str | None:
    text = text.strip()
    return text[:MAX_REASON] or None


def _split_user(args: str) -> tuple[int | None, str | None]:
    """'/ban 123456 理由'：开头是用户 ID 时返回 (用户ID, 理由)，否则 (None, None)。"""
    # 按任意空白分开：ID 后面换行、全角空格再写理由也认
    head, rest = (args.split(None, 1) + ["", ""])[:2]
    user_id = _parse_user_id(head)
    return (user_id, _clean_reason(rest)) if user_id is not None else (None, None)


async def _banned_submitter(core: Core, sid: int) -> bool:
    sub = await core.get_submission(sid)
    user = await core.get_user(sub.user_id) if sub else None
    return bool(user and user.banned)


async def _replied_sid(m: Message, core: Core) -> int | None:
    """命令针对的投稿：回复的那条投稿消息（预览、控制按钮消息、转来的留言）。"""
    reply = explicit_reply(m)
    return await core.sid_for_review_message(reply.message_id) if reply else None


# 处理完就删掉的命令：结果都在机器人的回复或动作里（拒绝、封禁的理由也写在回复里）。
# 不删 /msg：审核群里只有它记着发给投稿人的内容；不删 /edit：它有自己的“只留最近一次”（Core.replace_edit_ack）
CLEANUP_COMMANDS = frozenset({"stats", "queue", "active", "user", "help", "cancel", "no", "ban", "unban"})


class DeleteCommand(BaseMiddleware):
    """命令处理完删掉命令消息。放在 ReviewerOnly 里面：没权限的人发的不删；
    只看 Command 过滤器认出的命令（data["command"]）：/no@别的机器人、/foo 这类不是本机器人处理的，不删。"""

    async def __call__(self, handler, event: TelegramObject, data: dict):
        result = await handler(event, data)  # SkipHandler 或出错时不会走到下面
        command = data.get("command")
        if isinstance(event, Message) and command and command.command in CLEANUP_COMMANDS:
            await data["core"].delete_command(event.message_id)
        return result


async def _reply(m: Message, core: Core, sid: int | None, text: str, **kwargs) -> None:
    """命令的回复：有对应投稿就挂在它的控制按钮消息下面，命令删掉后回复的引用不会落空；没有就照常回复命令。"""
    if sid is None:
        await m.reply(text, **kwargs)
    else:
        await core.reply_on_control(sid, text, **kwargs)


def build_router(settings: Settings) -> Router:
    router = Router(name="review")
    router.message.filter(F.chat.id == settings.review_chat_id)
    router.callback_query.filter(F.message.chat.id == settings.review_chat_id)
    # 只有审核员能用审核群里的按钮和命令（REVIEWERS 配置）
    guard = ReviewerOnly(ReviewerCheck(ReviewerPolicy.parse(settings.reviewers), settings.review_chat_id),
                         settings.language)
    router.message.middleware(guard)
    router.message.middleware(DeleteCommand())  # 在 guard 之后注册，只处理审核员的命令
    router.callback_query.middleware(guard)

    # ---------- 控制按钮 ----------

    @router.callback_query(ReviewCB.filter())
    async def on_button(cq: CallbackQuery, callback_data: ReviewCB, core: Core, answer: Answer) -> None:
        sid = callback_data.sid
        who = cq.from_user
        lang = core.lang

        # 拒绝先选理由、发布 / 拒绝 / 封禁先确认（见 keyboards.route）；走到最后才真正执行
        step, action, v = route(callback_data.a, callback_data.v, bool(settings.reject_templates))
        if step == "reasons":
            await core.show_reject_reasons(sid)
            await answer(t(lang, "toast_pick_reason"))
            return
        if step == "confirm" and action in ("unban", "purge") and not await _banned_submitter(core, sid):
            # 早就解封了（比如用了 /unban），控制按钮消息上的按钮是旧的：不出确认面板，直接收起
            await core.refresh_control(sid)
            await answer(t(lang, "toast_not_banned"), show_alert=True)
            return
        if step == "confirm":
            await core.show_confirm(sid, action, v)
            await answer(t(lang, _confirm_toast(action)))
            return

        if action == "spoiler":
            await answer((await core.toggle_spoiler(sid)).text(lang))
        elif action == "silent":
            await answer((await core.toggle_silent(sid)).text(lang))
        elif action == "pub":
            await answer(t(lang, "toast_publishing"))
            err = await core.publish(sid, reviewer=who, version=v)
            if err:
                await cq.message.reply(err.text(lang))  # 回复在这条投稿的控制按钮消息下面
        elif action == "retry":
            await answer(t(lang, "toast_retrying"))
            sub = await core.get_submission(sid)
            if sub and cq.message and cq.message.message_id != sub.review_msg_id:
                # 定时发布失败提醒上的按钮：先收起，免得留着一个过时的按钮（重试结果照样回复在这条提醒下面）
                try:
                    await cq.message.edit_reply_markup(reply_markup=None)
                except TelegramBadRequest:  # 已经收起了（连点两次）、消息已删除
                    pass
            err = await core.publish(sid, reviewer=who, from_states=("failed",), version=v)
            if err:
                await cq.message.reply(err.text(lang))
        elif action == "sched":
            await core.show_schedule_picker(sid)
            await answer()
        elif action == "back":
            await core.refresh_control(sid)
            await answer()
        elif action == "preset":
            err = await core.schedule(sid, v, who)
            await answer(err.text(lang) if err else t(lang, "toast_scheduled", when=core.fmt(v)),
                            show_alert=bool(err))
        elif action in PROMPT_KIND:  # 发一条提示，审核员回复它（见 on_prompt_reply）
            if action in FOLD:
                await core.refresh_control(sid)
            await core.ask(sid, PROMPT_KIND[action], who, cq.message.message_id, v)
            await answer()
        elif action == "media":
            err = await core.show_media_panel(sid)
            await answer(err.text(lang) if err else None, show_alert=bool(err))
        elif action == "mrm":
            index, version = parse_media_ref(v)
            err = await core.change_media(sid, "remove", index, [], who.full_name, REVIEWER_MEDIA, by_submitter=False,
                                          version=version)
            if err:
                await core.refresh_control(sid)  # 收起确认面板
            await answer(err.text(lang) if err else t(lang, "toast_media_removed", n=index), show_alert=bool(err))
        elif action == "unsched":
            err = await core.unschedule(sid)
            await answer(err.text(lang) if err else t(lang, "toast_unscheduled"))
        elif action == "reject":
            reason = settings.reject_template(v)
            err = await core.reject(sid, who, reason)
            # 按钮提示最多 200 字符，理由是用户配置的，可能很长
            ok = t(lang, "toast_rejected_with", reason=reason[:150]) if reason else t(lang, "toast_rejected")
            await answer(err.text(lang) if err else ok, show_alert=bool(err))
        elif action == "ban":
            sub = await core.get_submission(sid)
            if not sub:
                await answer(t(lang, "sub_not_found", sid=sid), show_alert=True)
                return
            user = await core.get_user(sub.user_id)
            if user and user.banned:  # 确认期间被别人封禁了（/ban、卡片）：只收起确认面板
                await answer(t(lang, "toast_already_banned"), show_alert=True)
                await core.refresh_control(sid)
                return
            # 检查都通过了才回应：要拒绝 TA 全部未处理的稿件、逐条刷新控制按钮消息，可能很慢（被限流时更久），
            # 等做完再回应会超时。结果不另发消息：控制按钮消息会显示已封禁
            await answer(t(lang, "toast_banning"))
            rejected = await core.ban_user(sub.user_id, who)
            if sid not in rejected:  # 确认期间被别人处理了（发布、拒绝）：收起确认面板，显示“解除封禁”
                await core.refresh_control(sid)
        elif action == "unban":
            sub = await core.get_submission(sid)
            ok = bool(sub) and await core.unban_user(sub.user_id)
            await core.refresh_control(sid)
            await answer(t(lang, "toast_unbanned" if ok else "toast_not_banned"), show_alert=not ok)
        elif action == "purge":
            sub = await core.get_submission(sid)
            if not sub:
                await answer(t(lang, "sub_not_found", sid=sid), show_alert=True)
                return
            # 先回应再删：逐条删很多消息可能超过 15 秒，按钮回应超时会被 Telegram 拒绝；结果另发一条消息
            await answer(t(lang, "toast_purging"))
            res = await core.purge_review_messages(sub.user_id)
            await core.refresh_control(sid)  # 删成功时这条控制按钮消息已经没了（不会再刷新）；没删掉就收起确认面板
            # 不用回复：控制按钮消息可能已经删掉了
            await core.bot.send_message(cq.message.chat.id, res.text(lang))
        else:
            await answer()

    @router.callback_query(AdminUserCB.filter())
    async def on_user_card(cq: CallbackQuery, callback_data: AdminUserCB, core: Core, answer: Answer) -> None:
        """/user 卡片上的封禁 / 解封 / 删除稿件：先确认；状态已经变了（别人刚封禁 / 解封过）就只刷新卡片。"""
        uid, a, lang = callback_data.uid, callback_data.a, core.lang
        action = a.removesuffix("_ok")
        user = await core.get_user(uid)
        banned = bool(user and user.banned)
        toast, alert, result = None, False, None
        if action in ("ban", "unban") and banned == (action == "ban"):  # 已经是想要的状态了
            toast, alert = t(lang, "toast_already_banned" if banned else "toast_not_banned"), True
        elif action == "purge" and not banned:  # 删除只对被封禁的人；已经被解封了，按钮是旧的
            toast, alert = t(lang, "toast_not_banned"), True
        elif a in ("ban", "unban", "purge"):
            try:
                await cq.message.edit_reply_markup(reply_markup=user_confirm_kb(uid, a, lang))
            except TelegramBadRequest as e:
                if "not modified" not in str(e):  # 连点两下：确认按钮已经显示出来了
                    raise
            await answer(t(lang, _confirm_toast(a)))
            return
        elif a == "ban_ok":  # 上面已经查过是否已被封禁；先回应再封禁（同控制按钮消息上的封禁），卡片会显示结果
            await answer(t(lang, "toast_banning"))
            await core.ban_user(uid, cq.from_user)
        elif a == "unban_ok":
            await core.unban_user(uid)
            toast, alert = t(lang, "toast_unbanned"), False
        elif a == "purge_ok":
            # 先回应再删（同控制按钮消息上的 🗑）：结果在刷新卡片后回复在卡片下面
            await answer(t(lang, "toast_purging"))
            result = (await core.purge_review_messages(uid)).text(lang)
        text, kb = await core.user_card(uid)
        try:
            await cq.message.edit_text(text, reply_markup=kb, link_preview_options=NO_PREVIEW)
        except TelegramBadRequest as e:
            if "not modified" not in str(e):
                raise
        if result:
            await cq.message.reply(result)
        else:
            await answer(toast, show_alert=bool(toast) and alert)

    # ---------- 回复提示 ----------

    # 写着命令的回复不匹配：交给命令处理函数（权限检查才认得出是本机器人的命令），/roll@别的机器人 这类没人处理
    @router.message(F.reply_to_message, ~F.func(lambda m: (m.text or m.caption or "").startswith("/")))
    async def on_prompt_reply(m: Message, core: Core) -> None:
        """回复了机器人的提示（“请回复本消息……”）。不是提示、不是点按钮的那个人，就交给后面的处理函数。"""
        reply = explicit_reply(m)
        prompt = await core.get_prompt(m.chat.id, reply.message_id) if reply else None
        if not prompt or not _is_owner(m, prompt):
            raise SkipHandler
        if prompt.kind in ("madd", "mrep"):
            if m.media_group_id:  # 回复的是相册：收齐所有项再一起处理；前面的部分已经开始处理，这几项就算后到的
                ans = _answered(m.media_group_id)
                core.albums.add(m, (lambda messages: _answer_late_media(ans, messages, core)) if ans else
                                (lambda messages: _answer_album(prompt, m.media_group_id, messages, core)))
            else:
                await _answer_media(prompt, [m], core)
            return
        await _finish(prompt, m, core, *await _answer_prompt(prompt, m, core))

    # 已经开始处理的“添加 / 替换”相册：相册编号 → 处理情况。后到的部分（晚于 ALBUM_DELAY）靠它接着处理。
    # 只记在内存里：重启后才到的部分不认
    answered: dict[str, _AlbumAnswer] = {}

    def _answered(album: str) -> _AlbumAnswer | None:
        ans = answered.get(album)
        return ans if ans and ans.until >= time.monotonic() else None

    @router.message(F.media_group_id)
    async def album_rest(m: Message, core: Core) -> None:
        """相册里没带回复的其余项（如果有）：并进正在收集的那个相册；
        相册前面的部分已经处理过（这几项晚到了）：同一个人发的就接着处理；
        都不是就先收着：带 /msg 的那项可能还在后面，到了会改成整组转达，没有的话当作普通回复处理。"""
        if (m.caption or "").startswith("/"):
            raise SkipHandler  # 说明里写了命令（如 /msg）的那项交给命令处理
        if core.albums.join(m):
            return
        ans = _answered(m.media_group_id)
        if ans and _is_owner(m, ans.prompt):
            core.albums.add(m, lambda messages: _answer_late_media(ans, messages, core))
        else:
            core.albums.add(m, lambda messages: _hint_relay_reply(messages[0], core), weak=True)

    async def _finish(prompt: Prompt, m: Message, core: Core, err: Notice | None, done: str,
                      replies: list[Message] | None = None) -> None:
        """回复提示的结果：成功就删掉提示；出错时能改了再试的保留提示，其他的作废。
        replies：审核员回复提示发的全部消息（相册是每一项），默认就是 m。"""
        if err:
            await m.reply(err.text(core.lang))
            if err.key not in RETRYABLE:
                await core.finish_prompt(prompt)
            return
        await core.finish_prompt(prompt)
        if prompt.kind in ON_CONTROL:
            # 定时、拒绝理由：确认挂在控制按钮消息下面，看得出是哪条投稿；审核员回复的时间 / 理由和命令一样删掉
            await core.reply_on_control(prompt.sid, done)
            await core.delete_command(m.message_id)
            return
        ack = await m.reply(done)
        # 改稿成功：审核员回复的内容（文字，或添加 / 替换用的图片）和确认只留最近一次的，下次改稿时删掉。
        # 相册后到的部分回复在它自己下面（见 _answer_late_media），删掉前面这几张不影响
        if prompt.kind in ("edit", "madd", "mrep"):
            await core.replace_edit_ack(prompt.sid, [x.message_id for x in replies or [m]] + [ack.message_id])

    async def _answer_media(prompt: Prompt, messages: list[Message], core: Core) -> Notice | None:
        """回复了“添加 / 替换”的提示：发来的图片视频（可以是相册）加进投稿或换掉第 arg 个。"""
        err = await _apply_media(prompt, messages, "add" if prompt.kind == "madd" else "replace", core)
        await _finish(prompt, messages[0], core, err, t(core.lang, "admin_edited"), replies=messages)
        return err

    async def _answer_album(prompt: Prompt, album: str, messages: list[Message], core: Core) -> None:
        """相册的第一批。开始处理前就记下来（中间没有 await）：处理期间到的部分也要认出是后到的。"""
        now = time.monotonic()
        for key in [k for k, ans in answered.items() if ans.until < now]:
            del answered[key]
        ans = answered[album] = _AlbumAnswer(prompt, now + ALBUM_MERGE_WINDOW)
        async with ans.lock:
            ans.error = await _answer_media(prompt, messages, core)

    async def _answer_late_media(ans: _AlbumAnswer, messages: list[Message], core: Core) -> None:
        """“添加 / 替换”相册后到的部分：添加就接着加进去；替换只能用一张，告诉审核员这几张没用上；
        前面的部分没成功，后到的也不加，免得审核员以为都没加进去、重发时多出几张。
        用锁排在前面的部分之后：同时改稿件时，后保存的会盖掉先保存的。"""
        prompt, first, n = ans.prompt, messages[0], len(messages)
        async with ans.lock:
            if prompt.kind == "mrep":
                note = await first.reply(t(core.lang, "media_late_unused", n=n))
            else:
                err = ans.error or await _apply_media(prompt, messages, "add", core)
                if err:  # 没加进去：留着，审核员要看原因
                    await first.reply(t(core.lang, "media_late_failed", n=n, reason=err.text(core.lang)))
                    return
                note = await first.reply(t(core.lang, "media_late_added", n=n))
            # 和前面那批一起，算这次改稿留下的消息，下次改稿时删掉
            await core.add_edit_ack(prompt.sid, [x.message_id for x in messages] + [note.message_id])

    async def _apply_media(prompt: Prompt, messages: list[Message], op: str, core: Core) -> Notice | None:
        items = [extract_item(x) for x in messages]
        if any(it is None or it["type"] == "text" for it in items):
            return notice("media_only_photo_video")
        index, version = parse_media_ref(prompt.arg)
        # 添加不看序号；而且相册后到的部分要加在前面已经加过（版本已变）的内容后面，所以只有替换核对版本
        return await core.change_media(prompt.sid, op, index, items, _actor(messages[0], core.lang).full_name,
                                       REVIEWER_MEDIA, by_submitter=False, version=version if op == "replace" else None)

    async def _answer_prompt(prompt: Prompt, m: Message, core: Core) -> tuple[Notice | None, str]:
        """按提示的种类执行，返回 (错误, 成功时的回复)。"""
        sid, lang, who = prompt.sid, core.lang, _actor(m, core.lang)
        body = m.text or m.caption or ""
        entities = ent.dump(m.entities or m.caption_entities)
        if prompt.kind not in PROMPT_KIND.values():
            # 已经去掉的提示种类（例如以前的“联系投稿人”提示）：作废，不能落到下面的“拒绝理由”分支
            return notice("msg_usage_admin"), ""
        if not body.strip():
            return notice("prompt_text_needed"), ""
        if prompt.kind == "time":
            try:
                ts = parse_time(body, settings.tz)
            except TimeTooFar:
                return notice("custom_time_far"), ""
            if ts is None:
                return notice("custom_time_bad"), ""
            return await core.schedule(sid, ts, who), t(lang, "custom_time_done", when=core.fmt(ts))
        if prompt.kind == "edit":
            err = await core.edit(sid, who.full_name, body, entities, dump_link_preview(m.link_preview_options))
            return err, t(lang, "admin_edited")
        reason = _clean_reason(body)
        return (await core.reject(sid, who, reason),
                t(lang, "rejected_reply") + t(lang, "reason_line", reason=html.escape(reason)))

    @router.message(Command("cancel"))
    async def cancel_cmd(m: Message, core: Core) -> None:
        """放弃等待回复的提示：回复某条提示发送就只放弃它，直接发送放弃自己在审核群里所有的提示。
        只能放弃自己的（匿名管理员除外），和回复提示的规则一样。"""
        reply = explicit_reply(m)
        prompt = await core.get_prompt(m.chat.id, reply.message_id) if reply else None
        if prompt:
            prompts = [prompt] if _is_owner(m, prompt) else []
        elif _anonymous_admin(m):  # 提示记的是点按钮的人的真实身份，匿名发言对不上：请他回复那条提示
            await m.reply(t(core.lang, "prompt_cancel_anonymous"))
            return
        else:
            prompts = await core.prompts_of(m.chat.id, m.from_user.id)
        for p in prompts:
            await core.cancel_prompt(p)
        await m.reply(t(core.lang, "prompt_cancelled" if prompts else "prompt_none"))

    # ---------- 命令 ----------

    @router.message(Command("help"))
    async def help_(m: Message, core: Core) -> None:
        await m.answer(t(core.lang, "review_help"))

    @router.message(Command("stats"))
    async def stats(m: Message, core: Core) -> None:
        await core.post_stats()

    @router.message(Command("queue"))
    async def queue(m: Message, core: Core) -> None:
        await m.answer(await core.queue_text())

    @router.message(Command("active"))
    async def active(m: Message, command: CommandObject, core: Core) -> None:
        days = _days_arg(command)
        await m.answer(await core.activity_text(days), link_preview_options=NO_PREVIEW)

    @router.message(Command("user"))
    async def user(m: Message, command: CommandObject, core: Core) -> None:
        uid = _user_id_arg(command)
        if uid is None:
            await m.answer(t(core.lang, "usage_user"))
            return
        text, kb = await core.user_card(uid)
        await m.answer(text, reply_markup=kb, link_preview_options=NO_PREVIEW)

    @router.message(Command("no"))
    async def reject_cmd(m: Message, command: CommandObject, core: Core) -> None:
        args = command.args or ""
        sid = await _replied_sid(m, core)
        if sid is None:
            await m.reply(t(core.lang, "reply_to_submission" if explicit_reply(m) else "usage_no"))
            return
        reason = _clean_reason(args)

        err = await core.reject(sid, _actor(m, core.lang), reason)
        if err:
            await _reply(m, core, sid, err.text(core.lang))
            return
        await _reply(m, core, sid, t(core.lang, "rejected_reply")
                     + (t(core.lang, "reason_line", reason=html.escape(reason)) if reason else ""))

    @router.message(Command("edit"))
    async def edit_cmd(m: Message, core: Core) -> None:
        # 用原始 text + entities，去掉开头的 /edit，新内容里的超链接、emoji 等格式全部保留
        body, entities = ent.strip_command(m.text or m.caption or "", ent.dump(m.entities or m.caption_entities))
        sid = await _replied_sid(m, core)
        if sid is None:
            await m.reply(t(core.lang, "reply_to_submission" if explicit_reply(m) else "usage_edit"))
            return

        if not body.strip():
            err, _ = await core.show_text(sid, m.chat.id, reply_to=m.message_id)
            await m.reply(err.text(core.lang) if err else t(core.lang, "admin_echo_hint"))
            return

        err = await core.edit(sid, _actor(m, core.lang).full_name, body, entities,
                              dump_link_preview(m.link_preview_options))
        if err:  # 失败的留着：审核员要看原因、改了再发
            await m.reply(err.text(core.lang))
            return
        ack = await m.reply(t(core.lang, "admin_edited"))
        await core.replace_edit_ack(sid, [m.message_id, ack.message_id])  # 只留最近一次的修改消息和确认

    @router.message(Command("msg"))
    async def msg_cmd(m: Message, core: Core) -> None:
        """审核员给投稿人发消息：回复投稿发送 /msg 内容。"""
        if m.media_group_id:  # 说明里写 /msg 的相册：收齐后整组转达
            core.albums.add(m, lambda messages: _relay_to_user(m, messages, core))
            return
        await _relay_to_user(m, [m], core)

    async def _relay_to_user(cmd: Message, messages: list[Message], core: Core) -> None:
        """cmd：带 /msg 的那条；messages：要转达的全部（单条就是它自己，相册是所有项）。"""
        body, entities = ent.strip_command(cmd.text or cmd.caption or "", ent.dump(cmd.entities or cmd.caption_entities))
        sid = await _replied_sid(cmd, core)
        if sid is None:
            await cmd.reply(t(core.lang, "reply_to_submission" if explicit_reply(cmd) else "msg_usage_admin"))
            return
        items = [message_item(x, body, entities) if x.message_id == cmd.message_id
                 else message_item(x, x.caption or "", ent.dump(x.caption_entities)) for x in messages]
        if any(it is None for it in items):
            await cmd.reply(t(core.lang, "msg_empty"))
            return
        err = await core.relay_to_user(sid, _actor(cmd, core.lang), items)
        await cmd.reply(err.text(core.lang) if err else t(core.lang, "msg_sent_to_user"))

    @router.message(Command("ban"))
    async def ban_cmd(m: Message, command: CommandObject, core: Core) -> None:
        args = command.args or ""
        sid = await _replied_sid(m, core)
        if sid is not None:
            user_id, reason = (await core.get_submission(sid)).user_id, _clean_reason(args)
        elif explicit_reply(m):
            await m.reply(t(core.lang, "reply_to_submission"))
            return
        else:
            user_id, reason = _split_user(args)
            if user_id is None:
                await m.reply(t(core.lang, "usage_ban"))
                return

        rejected = await core.ban_user(user_id, _actor(m, core.lang), reason)
        if sid is not None and sid not in rejected:  # 回复的那条（已发布 / 已拒绝）也显示“解除封禁”
            await core.refresh_control(sid)
        user = await core.get_user(user_id)
        text = t(core.lang, "banned_reply", link=user_link(user, user_id), uid=user_id)
        if reason:
            text += t(core.lang, "reason_line", reason=html.escape(reason))
        if rejected:
            text += t(core.lang, "banned_reply_rejected", n=len(rejected))
        await _reply(m, core, sid, text, link_preview_options=NO_PREVIEW)

    @router.message(Command("unban"))
    async def unban_cmd(m: Message, command: CommandObject, core: Core) -> None:
        uid = _user_id_arg(command)
        sid = await _replied_sid(m, core) if uid is None else None
        if sid is not None:
            uid = (await core.get_submission(sid)).user_id
        if uid is None:
            await m.reply(t(core.lang, "usage_unban"))
            return
        if not await core.unban_user(uid):
            await _reply(m, core, sid, t(core.lang, "not_banned", uid=uid))
            return
        if sid is not None:  # 收起回复的那条控制按钮消息上的“解除封禁”；别的控制按钮消息上的旧按钮点了再收起
            await core.refresh_control(sid)
        await _reply(m, core, sid, t(core.lang, "unbanned_reply", uid=uid))

    @router.message(F.reply_to_message)
    async def plain_reply(m: Message, core: Core) -> None:
        await _hint_relay_reply(m, core)

    async def _hint_relay_reply(m: Message, core: Core) -> None:
        """直接回复了投稿人转来的消息但没写 /msg：提醒一下，免得以为对方收到了（相册只提醒一次）。"""
        reply = explicit_reply(m)
        if reply and await core.is_review_relay_message(reply.message_id):
            await m.reply(t(core.lang, "msg_hint_admin"))

    return router
