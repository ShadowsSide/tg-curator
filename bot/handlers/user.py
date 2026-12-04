from __future__ import annotations

from aiogram import F, Router
from aiogram.enums import ChatType, ContentType
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, Message

from .. import entities as ent
from ..callbacks import Answer
from ..core import Core, explicit_reply
from ..db import SUBMITTER_EDITABLE
from ..i18n import t
from ..keyboards import UserCB, UserMediaCB, user_media_kb
from ..media import parse_media_ref
from ..render import dump_link_preview, extract_item, message_item

# 用户自己发的内容（能投稿的和不支持的都在内）。其余是置顶、自动删除计时等服务消息，种类多且还在增加，所以列这边。
# UNKNOWN 是 aiogram 还不认识的新类型，当作内容，至少回一句“不支持”
USER_CONTENT = frozenset({
    ContentType.TEXT, ContentType.PHOTO, ContentType.VIDEO, ContentType.ANIMATION, ContentType.DOCUMENT,
    ContentType.AUDIO, ContentType.VOICE, ContentType.VIDEO_NOTE, ContentType.STICKER, ContentType.LIVE_PHOTO,
    ContentType.PAID_MEDIA, ContentType.STORY, ContentType.CHECKLIST, ContentType.CONTACT, ContentType.DICE,
    ContentType.GAME, ContentType.POLL, ContentType.VENUE, ContentType.LOCATION, ContentType.RICH_MESSAGE,
    ContentType.WIDGET, ContentType.GIVEAWAY, ContentType.GIVEAWAY_WINNERS, ContentType.INVOICE,  # 后三种只能转发进来
    ContentType.UNKNOWN,
})


def build_router() -> Router:
    router = Router(name="user")
    router.message.filter(F.chat.type == ChatType.PRIVATE)
    router.callback_query.filter(F.message.chat.type == ChatType.PRIVATE)
    router.edited_message.filter(F.chat.type == ChatType.PRIVATE)

    @router.message(CommandStart())
    @router.message(Command("help"))
    async def start(m: Message, core: Core) -> None:
        await core.touch(m.from_user)
        await m.answer(t(core.lang_of(m.from_user), "welcome"))

    @router.message(Command("me"))
    async def me(m: Message, core: Core) -> None:
        await m.answer(await core.user_text(m.from_user.id, for_admin=False, lang=core.lang_of(m.from_user)))

    @router.message(Command("edit"))
    async def edit_cmd(m: Message, core: Core) -> None:
        if m.media_group_id:  # 说明里写 /edit 的相册：收齐后整组交给 /edit，其余几项不能当成新投稿
            core.albums.add(m, lambda messages: _edit(m, core, media=len(messages)))
            return
        await _edit(m, core, media=0 if m.text else 1)

    async def _edit(m: Message, core: Core, media: int) -> None:
        """/edit：改文字，或只发 /edit 查看。media：随命令一起发来的图片视频有几个（不会用上，回复里说明）。"""
        uid = m.from_user.id
        lang = core.lang_of(m.from_user)
        unused = t(lang, "u_edit_media_unused", n=media) if media else ""
        body, entities = ent.strip_command(m.text or m.caption or "", ent.dump(m.entities or m.caption_entities))

        # 必须回复要修改的那条投稿（投稿内容本身，或机器人关于它的提示消息）才生效
        reply = explicit_reply(m)
        if not reply:
            await m.reply(t(lang, "u_edit_reply_needed"))
            return
        found = await core.find_user_message(uid, reply.message_id)
        if not found:
            await m.reply(t(lang, "u_edit_reply_own"))
            return
        sid = found[0]

        sub = await core.get_submission(sid)
        if not sub or sub.user_id != uid:
            await m.reply(t(lang, "u_edit_not_found"))
            return
        # 改稿 / 查看成功后，命令和回复只留最近一次的（见 core.replace_user_ack）；失败的留着，要看原因
        if not body.strip():  # 只发 /edit：看投稿现在的样子（审核员改过、锁定后也能看）；还能改时再发文字方便复制
            await core.send_user_preview(sid, reply_to=m.message_id)
            if sub.reviewer_edited or sub.status not in SUBMITTER_EDITABLE:
                hint = await m.reply((t(lang, "u_preview_locked") if sub.reviewer_edited
                                      else t(lang, "u_preview_view_only")) + unused)
                await core.replace_user_ack(sid, [m.message_id, hint.message_id])
                return
            err, echo = await core.show_text(sid, m.chat.id, reply_to=m.message_id)
            hint = await m.reply((err.text(lang) if err else t(lang, "u_edit_echo_hint")) + unused)
            await core.replace_user_ack(sid, [m.message_id, *([echo] if echo else []), hint.message_id])
            return

        err = await core.edit(sid, _editor(core, m), body, entities, dump_link_preview(m.link_preview_options),
                              allowed=SUBMITTER_EDITABLE, by_submitter=True)
        done = await m.reply((err.text(lang) if err else _edited_text(lang, sid, sub.status)) + unused)
        if not err:
            await core.replace_user_ack(sid, [m.message_id, done.message_id])

    @router.message(Command("msg"))
    async def msg_cmd(m: Message, core: Core) -> None:
        """投稿人给审核员发消息：必须回复审核员的消息或自己的投稿。"""
        if m.media_group_id:  # 说明里写 /msg 的相册：收齐后整组转达，其余几项不能当成新投稿
            core.albums.add(m, lambda messages: _relay_to_review(m, messages, core))
            return
        await _relay_to_review(m, [m], core)

    async def _relay_to_review(cmd: Message, messages: list[Message], core: Core) -> None:
        """cmd：带 /msg 的那条；messages：要转达的全部（单条就是它自己，相册是所有项）。"""
        lang = core.lang_of(cmd.from_user)
        body, entities = ent.strip_command(cmd.text or cmd.caption or "", ent.dump(cmd.entities or cmd.caption_entities))
        reply = explicit_reply(cmd)
        found = await core.find_user_message(cmd.from_user.id, reply.message_id) if reply else None
        if not found:
            await cmd.reply(t(lang, "msg_usage_user"))
            return
        items = [message_item(x, body, entities) if x.message_id == cmd.message_id
                 else message_item(x, x.caption or "", ent.dump(x.caption_entities)) for x in messages]
        if any(it is None for it in items):
            await cmd.reply(t(lang, "msg_empty"))
            return
        err = await core.relay_to_review(found[0], cmd.from_user, items, [x.message_id for x in messages])
        await cmd.reply(err.text(lang) if err else t(lang, "msg_sent_to_review"))

    @router.edited_message()
    async def native_edit(m: Message, core: Core) -> None:
        """投稿人用 Telegram 自带的“编辑”改了投稿的原消息。"""
        found = await core.find_user_message(m.from_user.id, m.message_id)
        if not found or found[1] is None:
            return  # 不是投稿内容（比如普通聊天、命令），忽略
        sid = found[0]
        new_item = extract_item(m)
        if new_item is None:
            return
        sub = await core.get_submission(sid)
        lang = core.lang_of(m.from_user)
        err = await core.replace_item(sid, m.message_id, new_item, _editor(core, m), SUBMITTER_EDITABLE)
        done = await m.reply(err.text(lang) if err else _edited_text(lang, sid, sub.status))
        if not err:  # 改的是投稿原消息本身，不删；只记“已更新”的回复
            await core.replace_user_ack(sid, [done.message_id])

    @router.message(F.media_group_id)
    async def album_part(m: Message, core: Core) -> None:
        # 用相册直接回复了审核员的消息但没写 /msg：和单条一样提醒用 /msg（整组只提醒一次），不当成新投稿。
        # weak：相册里带 /msg 的那项（先到后到都一样）指定的“整组转达”优先，其余几项同样回复了审核员，不能把它改掉
        reply = explicit_reply(m)
        if reply and await core.sid_for_relay_message(m.from_user.id, reply.message_id):
            core.albums.add(m, lambda messages: _hint_msg(messages[0], core), weak=True)
            return
        core.albums.add(m)

    async def _hint_msg(m: Message, core: Core) -> None:
        await m.reply(t(core.lang_of(m.from_user), "msg_hint_user"))

    @router.message()
    async def single(m: Message, core: Core) -> None:
        if m.content_type not in USER_CONTENT:
            return  # 置顶、自动删除计时等服务消息不是用户发的内容，不回复“不支持”
        if m.text and m.text.startswith("/"):
            await m.answer(t(core.lang_of(m.from_user), "unknown_cmd"))
            return
        # 直接回复了审核员的消息但没写 /msg：提醒用 /msg，而不是当成一条新投稿
        reply = explicit_reply(m)
        if reply and await core.sid_for_relay_message(m.from_user.id, reply.message_id):
            await m.reply(t(core.lang_of(m.from_user), "msg_hint_user"))
            return
        await core.receive([m])

    @router.callback_query(UserMediaCB.filter())
    async def media_buttons(cq: CallbackQuery, callback_data: UserMediaCB, core: Core, answer: Answer) -> None:
        """投稿人自己改图片：把新发的图片加到旧投稿（merge）、删除面板（mdel / mrm / mback）。"""
        sid, a, v, uid = callback_data.sid, callback_data.a, callback_data.v, cq.from_user.id
        lang = core.lang_of(cq.from_user)
        editor = t(core.lang, "submitter_label", name=cq.from_user.full_name)
        if a == "merge":
            err = await core.merge_draft(sid, uid, editor)
            if not err:
                await cq.message.edit_text(t(lang, "merged"))
            await answer(err.text(lang) if err else t(lang, "merged_toast"), show_alert=bool(err))
            return
        if a == "mrm":
            index, version = parse_media_ref(v)
            err = await core.remove_own_media(sid, uid, index, editor, version)  # 成功时按钮由 core 恢复
            await answer(err.text(lang) if err else t(lang, "toast_media_removed", n=index), show_alert=bool(err))
            if not err:
                return
        sub = await core.get_submission(sid)
        if not sub or sub.user_id != uid:
            await answer(t(lang, "u_edit_not_found"), show_alert=True)
            return
        # 打开删除面板；返回、删除失败、或者已经不能改了（审核开始后点旧按钮）：恢复成当前状态的按钮
        panel = a == "mdel" and sub.status in SUBMITTER_EDITABLE
        try:
            await cq.message.edit_reply_markup(
                reply_markup=user_media_kb(sub, lang) if panel else await core.user_keyboard(sub, lang))
        except TelegramBadRequest as e:
            if "not modified" not in str(e):
                raise
        if a == "mdel" and not panel:
            await answer(t(lang, "media_locked"), show_alert=True)
        elif a != "mrm":
            await answer()

    @router.callback_query(UserCB.filter())
    async def choice(cq: CallbackQuery, callback_data: UserCB, core: Core, answer: Answer) -> None:
        sid = callback_data.sid
        lang = core.lang_of(cq.from_user)
        if callback_data.a == "cancel":
            err = await core.cancel_draft(sid, cq.from_user.id)
            if not err:
                await cq.message.edit_text(t(lang, "cancelled"))
            await answer(err.text(lang) if err else t(lang, "cancelled"))
            return

        anonymous = callback_data.a == "anon"
        err = await core.submit(sid, cq.from_user.id, anonymous)
        if err:
            await answer(err.text(lang), show_alert=True)
            return
        mode = t(lang, "mode_anon" if anonymous else "mode_signed")
        await cq.message.edit_text(t(lang, "submitted", mode=mode, sid=sid),
                                   reply_markup=await core.user_keyboard(await core.get_submission(sid), lang))
        await answer(t(lang, "submitted_toast"))

    return router


def _edited_text(lang: str, sid: int, status: str) -> str:
    return t(lang, "edited_draft") if status == "draft" else t(lang, "edited_pending", sid=sid)


def _editor(core: Core, m: Message) -> str:
    """控制按钮消息上“已修改（谁）”的显示，用审核群的语言。"""
    return t(core.lang, "submitter_label", name=m.from_user.full_name)
