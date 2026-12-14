"""Core 的公共部分：初始化、生命周期、语言、通知、控制按钮消息，以及各模块共用的常量和工具函数。

语言：审核群、频道相关文字用 self.lang（LANGUAGE 配置）；发给投稿人的文字用投稿人自己的语言（user_lang）。
"""
from __future__ import annotations

import asyncio
import contextlib
import html
import logging

from aiogram import Bot
from aiogram.enums import ChatMemberStatus, ChatType
from aiogram.exceptions import (TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramNotFound,
                                TelegramUnauthorizedError)
from aiogram.types import ChatFullInfo, InlineKeyboardMarkup, LinkPreviewOptions, Message, ReplyParameters, User as TgUser

from ..album import AlbumCollector
from ..config import Settings
from ..db import DB, Submission, User
from ..errors import ConfigError, Notice, notice
from ..i18n import normalize, t
from ..throttle import Throttle
from ..media import parse_media_ref
from ..keyboards import confirm_kb, control_kb, media_count, media_kb, reasons_kb, schedule_kb, user_kb
from ..render import control_text, over_limit, signature
from ..timeutil import fmt_ts

log = logging.getLogger(__name__)

SCHEDULER_TICK = 15  # 秒
DRAFT_TTL = 24 * 3600
PROMPT_TTL = 24 * 3600  # 等待回复的提示超过这么久就删掉
STATS_MSG_KEY = "stats_msg_id"
STATS_DEBOUNCE = 3  # 秒：统计消息在这段时间内的多次更新合并成一次编辑（减少审核群里的请求，避免限流）
POSTPONE_MARGIN = 5  # 秒：发布被限流时，在 Telegram 要求的等待时间之后再多留一点余量
SHUTDOWN_WAIT = 45  # 秒：停止时最多等进行中的处理这么久；docker-compose.yml 的 stop_grace_period 要比它长
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)


def _reply_to(message_id: int | None) -> ReplyParameters | None:
    if not message_id:
        return None
    return ReplyParameters(message_id=message_id, allow_sending_without_reply=True)


class CoreBase:
    def __init__(self, bot: Bot, db: DB, settings: Settings):
        self.bot = bot
        self.db = db
        self.s = settings
        self.lang = settings.language
        self.albums = AlbumCollector(settings.album_delay, self.receive, self._album_failed)
        self.channel_post_base: str | None = None
        self.channel_chat_id: int | None = None
        self.channel_linked_chat_id: int | None = None  # 发布频道的关联群组（评论区）
        self._stats_lock = asyncio.Lock()
        self._stats_dirty = False
        self._stats_task: asyncio.Task | None = None
        self._tasks: list[asyncio.Task] = []
        self._scheduler_task: asyncio.Task | None = None
        self._stopping = asyncio.Event()
        self.throttle = Throttle()  # 投稿人的 /msg 和改稿：都会在审核群发消息，限制频率
        self._album_locks: dict[tuple[int, str], tuple[asyncio.Lock, int]] = {}  # (投稿人, 相册编号) → (锁, 使用中的数量)
        # 记下的消息编号（edit_ack、user_ack、user_preview）：读出旧的、写进新的要一起完成，并发改稿时才不会丢记录
        self._ids_lock = asyncio.Lock()

    # ---------- lifecycle ----------

    async def init(self) -> None:
        """启动时核对三个必填项：Telegram 明确拒绝时抛出 ConfigError；网络问题照常抛出，交给 Docker 重启重试。"""
        try:
            me = await self.bot.get_me()
        except (TelegramUnauthorizedError, TelegramNotFound):
            raise ConfigError("cfg_token_rejected") from None
        chat = await self._config_chat(self.s.channel_id, "cfg_channel_not_found")
        if chat.type != ChatType.CHANNEL:
            raise ConfigError("cfg_channel_type", value=self.s.channel_id)
        try:
            member = await self.bot.get_chat_member(chat.id, me.id)
        except (TelegramBadRequest, TelegramForbiddenError):
            member = None
        if not (member and member.status == ChatMemberStatus.ADMINISTRATOR and member.can_post_messages):
            raise ConfigError("cfg_channel_admin", value=self.s.channel_id)
        review = await self._config_chat(self.s.review_chat_id, "cfg_review_not_found")
        if review.type == ChatType.GROUP:
            # 普通群升级成超级群后 ID 会变（之后所有发送都失败），控制按钮消息的 t.me/c 链接也只对超级群有效
            raise ConfigError("cfg_review_basic_group", value=self.s.review_chat_id)
        if review.type != ChatType.SUPERGROUP:
            raise ConfigError("cfg_review_type", value=self.s.review_chat_id)
        if not await self.can_delete_in_review():
            log.warning("机器人不是审核群的管理员，或者没有“删除消息”权限：审核员的命令、改稿留下的消息、被封禁用户的稿件会删不掉。"
                        "请在审核群把机器人设为管理员，只给“删除消息”权限即可")

        self.channel_chat_id = chat.id
        self.channel_linked_chat_id = chat.linked_chat_id
        if chat.username:
            self.channel_post_base = f"https://t.me/{chat.username}/"
        else:
            self.channel_post_base = f"https://t.me/c/{str(chat.id).removeprefix('-100')}/"
        await self.db.reset_stuck_publishing()

    async def can_delete_in_review(self) -> bool:
        """机器人在审核群是不是有“删除消息”权限的管理员：有才删得掉审核员的命令、改稿留下的消息、被封禁用户的稿件。
        没有也能审核，所以启动时只提醒，不阻止启动。网络等其他错误照常抛出。"""
        try:
            member = await self.bot.get_chat_member(self.s.review_chat_id, self.bot.id)
        except (TelegramBadRequest, TelegramForbiddenError):
            return False
        return member.status == ChatMemberStatus.ADMINISTRATOR and bool(member.can_delete_messages)

    async def _config_chat(self, chat_id: int | str, missing: str) -> ChatFullInfo:
        try:
            return await self.bot.get_chat(chat_id)
        except (TelegramBadRequest, TelegramForbiddenError, TelegramNotFound):
            raise ConfigError(missing, value=chat_id) from None

    def start_background(self) -> None:
        self._scheduler_task = asyncio.create_task(self._scheduler_loop(), name="scheduler")
        self._tasks = [self._scheduler_task, asyncio.create_task(self._reminder_loop(), name="reminder"),
                       asyncio.create_task(self._backup_loop(), name="backup")]

    async def shutdown(self, handlers: set[asyncio.Task]) -> None:
        """停止（docker stop 发 SIGTERM）：已经开始的处理做完再退出，否则发到频道的稿件可能没记下状态，审核员会重复发布。
        等太久就取消，发布到一半的稿件下次启动时标成失败，由审核员确认后决定是否重试。"""
        self._stopping.set()
        finishing = asyncio.create_task(self._finish_work(handlers))
        _, pending = await asyncio.wait({finishing}, timeout=SHUTDOWN_WAIT)
        if pending:
            log.warning("等待进行中的处理超过 %s 秒，强制退出", SHUTDOWN_WAIT)
            left = [finishing, *handlers]
            for task in left:
                task.cancel()
            await asyncio.gather(*left, return_exceptions=True)
        await self.stop_background()

    async def _finish_work(self, handlers: set[asyncio.Task]) -> None:
        if handlers:
            await asyncio.wait(set(handlers))
        await self.albums.close()  # 处理函数可能刚把一项放进相册，所以排在它们之后；还没收齐的也处理掉，免得丢失
        if self._scheduler_task:
            await asyncio.wait({self._scheduler_task})

    async def stop_background(self) -> None:
        if self._stats_task:
            self._tasks.append(self._stats_task)
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def _swap_ids(self, sid: int, column: str, ids: list[int], *, append: bool = False) -> list[int]:
        """把投稿记下的一组消息编号（column）换成 ids（append：加在后面），返回原来的；投稿不存在返回空列表。"""
        async with self._ids_lock:
            sub = await self.db.get(sid)
            if not sub:
                return []
            old = getattr(sub, column) or []
            await self.db.update(sid, **{column: [*old, *ids] if append else ids})
        return old

    async def replace_edit_ack(self, sid: int, message_ids: list[int]) -> None:
        """审核员改稿成功后留下的修改消息和“已修改”确认，每条投稿只留最近一次：记下这次的，删掉上一次的。
        删不掉（超过 48 小时等）就留着。"""
        old = await self._swap_ids(sid, "edit_ack", message_ids)
        if not old:
            return
        try:
            await self.bot.delete_messages(self.s.review_chat_id, old)
        except TelegramAPIError as e:
            # 一条删不掉整批就失败：机器人不是管理员时删不了审核员的消息。逐条删，至少删掉机器人自己发的
            log.info("删除投稿 #%s 上一次改稿的消息失败（%s），改为逐条删除", sid, e)
            for mid in old:
                with contextlib.suppress(TelegramAPIError):
                    await self.bot.delete_message(self.s.review_chat_id, mid)

    async def delete_command(self, message_id: int) -> None:
        """审核员的命令处理完了，删掉命令本身。删不掉（没有“删除消息”权限、超过 48 小时）就留着，不影响结果。"""
        try:
            await self.bot.delete_message(self.s.review_chat_id, message_id)
        except TelegramAPIError as e:
            log.info("删除审核员的命令消息失败：%s", e)

    async def reply_on_control(self, sid: int, text: str, **kwargs) -> None:
        """回复在这条投稿的控制按钮消息下面（命令处理完会被删掉，回复不挂在命令上）。"""
        sub = await self.db.get(sid)
        await self.bot.send_message(self.s.review_chat_id, text,
                                    reply_parameters=_reply_to(sub.review_msg_id if sub else None), **kwargs)

    async def replace_user_ack(self, sid: int, message_ids: list[int]) -> None:
        """投稿人私聊里改稿 / 查看留下的命令和回复，每条投稿只留最近一次：记下这次的，删掉上一次的。
        投稿内容本身（原消息、加进去的图片）和沟通消息不在这里，不会删。删不掉（超过 48 小时等）就留着。"""
        old = await self._swap_ids(sid, "user_ack", message_ids)
        if not old:
            return
        sub = await self.db.get(sid)
        try:
            await self.bot.delete_messages(sub.user_id, old)
        except TelegramAPIError as e:
            log.info("删除投稿人 #%s 上一次改稿的消息失败：%s", sid, e)

    async def add_edit_ack(self, sid: int, message_ids: list[int]) -> None:
        """这次改稿又多了几条消息（相册后到的部分和对应的回复）：一起记下，下次改稿时删掉。"""
        await self._swap_ids(sid, "edit_ack", message_ids, append=True)

    # ---------- 语言 ----------

    def lang_of(self, user: TgUser) -> str:
        """根据投稿人的 Telegram 客户端语言决定（USER_LANGUAGE=auto 时），否则用固定配置。"""
        if self.s.user_language != "auto":
            return self.s.user_language
        return normalize(user.language_code, fallback=self.lang)

    async def user_lang(self, user_id: int) -> str:
        """给投稿人发通知时用：取最近一次记录的语言。"""
        if self.s.user_language != "auto":
            return self.s.user_language
        user = await self.db.get_user(user_id)
        return user.lang if user and user.lang else self.lang

    def fmt(self, ts: int | None, lang: str | None = None) -> str:
        return fmt_ts(ts, self.s.tz, lang or self.lang)

    # ---------- 给处理函数用的查询：处理函数只经过 Core，不直接访问数据库 ----------

    async def get_submission(self, sid: int) -> Submission | None:
        return await self.db.get(sid)

    async def get_user(self, user_id: int) -> User | None:
        return await self.db.get_user(user_id)

    async def sid_for_review_message(self, message_id: int) -> int | None:
        """审核群里这条消息（预览、控制按钮消息、转来的 /msg）属于哪条投稿。"""
        return await self.db.sid_by_review_message(message_id)

    async def find_user_message(self, user_id: int, message_id: int) -> tuple[int, int | None] | None:
        """投稿人私聊里这条消息属于哪条投稿：(投稿, 第几项) 或 (投稿, None)。"""
        return await self.db.find_by_user_message(user_id, message_id)

    async def sid_for_relay_message(self, user_id: int, message_id: int) -> int | None:
        return await self.db.sid_by_relay_message(user_id, message_id)

    async def is_review_relay_message(self, message_id: int) -> bool:
        return await self.db.is_review_relay_message(message_id)

    # ---------- helpers ----------

    def post_url(self, sub: Submission) -> str | None:
        if sub.channel_msg_id and self.channel_post_base:
            return f"{self.channel_post_base}{sub.channel_msg_id}"
        return None

    def review_msg_link(self, message_id: int | None) -> str | None:
        """审核群里某条消息的链接（群成员可点开跳转）。"""
        if not message_id:
            return None
        chat = str(self.s.review_chat_id).removeprefix("-100")
        return f"https://t.me/c/{chat}/{message_id}"

    def review_link(self, sub: Submission) -> str | None:
        """这条投稿控制按钮消息的链接，代替投稿编号来指认投稿。"""
        return self.review_msg_link(sub.review_msg_id)

    def edit_link(self, sub: Submission) -> str | None:
        """最新一份修改后预览的链接。草稿时改的没有预览（进审核群时发的就是最新内容）；
        预览被删除稿件清掉后 edit_preview 为空，不给链接。"""
        return self.review_msg_link(sub.edit_preview[0]) if sub.edit_preview else None

    async def _signature(self, sub: Submission, *, link: bool):
        """link：审核群预览里名字带投稿人链接；发到频道的不带。"""
        user = await self.db.get_user(sub.user_id)
        return signature(sub, user, self.lang, link=link)

    async def _length_error(self, sub: Submission, items: list[dict], *, signed: bool = True) -> Notice | None:
        """每一项是否超过 Telegram 的长度限制。signed：把落款算进承载说明文字的那一项（发送时会加上它）；
        草稿还没选署名 / 匿名，不算落款，提交时再检查。"""
        tail = (await self._signature(sub, link=False))[0] if signed else ""
        over = over_limit(items, tail)
        return notice("too_long", n=over[0], limit=over[1]) if over else None

    def _too_often(self, user_id: int) -> Notice | None:
        """投稿人这次操作会在审核群发一条消息：太频繁就拦下，告诉他还要等几秒。
        只查不记：成功后调用方再 throttle.record，失败（发不出去、和别人的修改冲突）的不占次数。"""
        wait = self.throttle.wait(user_id)
        return notice("too_often", s=wait) if wait else None

    def _spam_blocked(self, hits: list[dict]) -> Notice | None:
        """SPAM_ACTION=block 时命中规则就拦下（提交、投稿人改稿）。
        不告诉投稿人命中了哪个关键词，免得照着绕过。"""
        if not hits or self.s.spam_action != "block":
            return None
        return notice("spam_blocked_" + hits[0]["k"], **({"max": hits[0]["max"]} if "max" in hits[0] else {}))

    async def _album_failed(self, first: Message) -> None:
        """相册处理出错（不经过 handlers/errors.py）：和单条消息一样告诉发送的人这次没有完成。"""
        lang = self.lang_of(first.from_user) if first.chat.type == ChatType.PRIVATE else self.lang
        try:
            await first.reply(t(lang, "error_generic"))
        except TelegramAPIError as e:
            log.info("回复相册出错提示失败：%s", e)

    async def notify(self, sub: Submission, key: str, **kw) -> None:
        """用投稿人自己的语言通知他，回复在他的投稿提示消息下面。"""
        lang = await self.user_lang(sub.user_id)
        await self.notify_user(sub.user_id, t(lang, key, **kw), reply_to=sub.user_msg_id)

    async def notify_user(self, user_id: int, text: str, reply_to: int | None = None) -> None:
        try:
            await self.bot.send_message(user_id, text, reply_parameters=_reply_to(reply_to))
        except TelegramAPIError as e:  # 用户把机器人拉黑、从没启动过机器人等
            log.info("通知用户 %s 失败：%s", user_id, e)

    async def refresh_control(self, sid: int) -> None:
        sub = await self.db.get(sid)
        if not sub or not sub.review_msg_id:
            return
        user = await self.db.get_user(sub.user_id)
        try:
            await self.bot.edit_message_text(
                text=control_text(sub, user, self.s.tz, self.post_url(sub), self.lang, self.edit_link(sub)),
                chat_id=self.s.review_chat_id,
                message_id=sub.review_msg_id,
                reply_markup=control_kb(sub, self.lang, banned=bool(user and user.banned)),
                link_preview_options=NO_PREVIEW,
            )
        except TelegramAPIError as e:  # 只是显示没更新，不能打断调用方（比如发布）接下来的状态变化
            if "not modified" not in str(e):
                log.warning("更新控制按钮消息 #%s 失败：%s", sid, e)

    async def show_schedule_picker(self, sid: int) -> None:
        await self._swap_control_kb(sid, schedule_kb(sid, self.s.schedule_presets, self.s.tz, self.lang))

    async def show_confirm(self, sid: int, action: str, v: int = 0) -> None:
        """发布 / 拒绝 / 封禁的二次确认：把控制按钮消息的按钮换成“确认 / 返回”。拒绝时 v 是选的理由。"""
        detail = {"reject": self.s.reject_template(v), "mrm": t(self.lang, "media_nth", n=parse_media_ref(v)[0])}.get(action)
        await self._swap_control_kb(sid, confirm_kb(sid, action, self.lang, v, detail))

    async def show_media_panel(self, sid: int) -> Notice | None:
        """审核员的媒体面板（添加 / 替换 / 删除）。只在待审核时能用；含文件、GIF 等其他类型时不能用。"""
        sub = await self.db.get(sid)
        if not sub:
            return notice("sub_not_found", sid=sid)
        if sub.status != "pending":
            return notice("media_not_pending")
        is_text = len(sub.items) == 1 and sub.items[0]["type"] == "text"
        if not is_text and not media_count(sub.items):
            return notice("media_mixed_types")
        await self._swap_control_kb(sid, media_kb(sub, self.lang))
        return None

    async def user_keyboard(self, sub: Submission, lang: str) -> InlineKeyboardMarkup | None:
        """投稿人提示消息上的按钮；草稿要标出上次选的署名 / 匿名。"""
        last = await self.db.last_choice(sub.user_id) if sub.status == "draft" else None
        return user_kb(sub, lang, last)

    async def refresh_user_kb(self, sid: int) -> None:
        """更新投稿人私聊里那条提示消息上的按钮（图片数量变了，“删除图片”可能出现或消失）。"""
        sub = await self.db.get(sid)
        if not sub or not sub.user_msg_id:
            return
        try:
            await self.bot.edit_message_reply_markup(
                chat_id=sub.user_id, message_id=sub.user_msg_id,
                reply_markup=await self.user_keyboard(sub, await self.user_lang(sub.user_id)))
        except TelegramAPIError as e:  # 按钮没变、消息太旧等
            if "not modified" not in str(e):
                log.info("更新投稿人 #%s 的按钮失败：%s", sid, e)

    async def show_reject_reasons(self, sid: int) -> None:
        await self._swap_control_kb(sid, reasons_kb(sid, self.s.reject_templates, self.lang))

    async def _swap_control_kb(self, sid: int, kb: InlineKeyboardMarkup) -> None:
        """只换控制按钮消息的按钮（定时面板、确认面板），文字不变；点“返回”时由 refresh_control 恢复。"""
        sub = await self.db.get(sid)
        if not sub or not sub.review_msg_id:
            return
        with ignore_not_modified():  # 连点两下：面板已经是这个样子
            await self.bot.edit_message_reply_markup(
                chat_id=self.s.review_chat_id, message_id=sub.review_msg_id, reply_markup=kb,
            )


def _reason_line(lang: str, reason: str | None) -> str:
    return t(lang, "reason_line", reason=html.escape(reason)) if reason else ""


def explicit_reply(m: Message) -> Message | None:
    """用户真正“回复”的那条消息。
    审核群开了话题功能时，话题里的每条消息都会隐式地回复话题的第一条消息（创建话题的服务消息），那不算回复。"""
    r = m.reply_to_message
    if r is None:
        return None
    if r.forum_topic_created or (m.is_topic_message and r.message_id == m.message_thread_id):
        return None
    return r


@contextlib.contextmanager
def ignore_not_modified():
    """编辑消息时内容和按钮都没变（多是连点两下），Telegram 报 “message is not modified”：忽略，其他错误照常抛出。"""
    try:
        yield
    except TelegramBadRequest as e:
        if "not modified" not in str(e):
            raise


def mention(user: TgUser) -> str:
    return f'<a href="tg://user?id={user.id}">{html.escape(user.full_name)}</a>'
