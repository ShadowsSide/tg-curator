"""投稿人一侧：收到内容、创建草稿、提交到审核群、取消。"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import replace

from aiogram.exceptions import TelegramAPIError
from aiogram.types import Message, User as TgUser

from .. import media, spam
from ..album import ALBUM_MERGE_WINDOW
from ..errors import Notice, notice
from ..i18n import t
from ..db import SUBMITTER_EDITABLE, Submission
from ..keyboards import control_kb, media_count
from ..render import control_text, describe, extract_item, send_items
from ..timeutil import now_ts

from .base import CoreBase, NO_PREVIEW, _reply_to, _reason_line, explicit_reply

log = logging.getLogger(__name__)
JOIN_TRIES = 3  # 相册后到的部分并进投稿时，碰上投稿刚被改过就重新读、重新合并，最多几次


class SubmissionsMixin(CoreBase):
    # ---------- 用户侧 ----------

    async def touch(self, user: TgUser) -> None:
        await self.db.touch_user(user.id, user.username, user.full_name, self.lang_of(user))

    async def receive(self, messages: list[Message]) -> None:
        """收到用户内容（单条或整个相册），创建草稿并让用户选署名/匿名。
        相册的每一项是分开到达的，晚于 ALBUM_DELAY 到的部分会单独交过来：并进同一个相册生成的投稿。"""
        first = messages[0]
        if not first.media_group_id:
            await self._receive(messages)
            return
        # 同一个相册的几部分依次处理：前一部分的草稿和提示消息都建好了，后一部分才能并进去
        key = (first.from_user.id, first.media_group_id)
        lock, users = self._album_locks.get(key) or (asyncio.Lock(), 0)
        self._album_locks[key] = (lock, users + 1)
        try:
            async with lock:
                await self._receive(messages)
        finally:
            lock, users = self._album_locks[key]
            if users == 1:
                del self._album_locks[key]
            else:
                self._album_locks[key] = (lock, users - 1)

    async def _receive(self, messages: list[Message]) -> None:
        first = messages[0]
        user = first.from_user
        lang = self.lang_of(user)
        await self.touch(user)

        db_user = await self.db.get_user(user.id)
        if db_user and db_user.banned:
            await first.reply(t(lang, "banned") + _reason_line(lang, db_user.ban_reason))
            return
        items = [extract_item(m) for m in messages]
        if any(i is None for i in items):
            await first.reply(t(lang, "unsupported"))
            return

        late = None  # 相册后到的部分没能并进原来的投稿：原因，新草稿的提示里说明
        if first.media_group_id:
            target = await self.db.find_by_album(user.id, first.media_group_id, now_ts() - ALBUM_MERGE_WINDOW)
            if target:
                late = await self._join_album(target, first, items, lang)
                if late is None:
                    return
        # 回复自己的投稿发来的图片视频多半是要加进那条投稿，不占新名额，到了上限也照常给“加到这条投稿”；
        # 要是改点“署名 / 匿名”当新投稿，提交时再按上限拦（见 submit）
        merge_to = await self._merge_target(first, items)
        if not merge_to and await self._at_limit(user.id):
            await first.reply(t(lang, "too_many"))
            return

        # 用户自己给媒体加了剧透时，默认保留剧透
        spoiler = any(i.get("spoiler") for i in items)
        sid = await self.db.create_draft(user.id, items, silent=self.s.default_silent, spoiler=spoiler,
                                         media_group_id=first.media_group_id)
        if merge_to:
            await self.db.update(sid, merge_to=merge_to)
        sub = await self.db.get(sid)
        text = self._draft_prompt(sub, lang)
        if late:
            text = t(lang, "album_late_separate", reason=late.text(lang)) + "\n\n" + text
        prompt = await first.reply(text, reply_markup=await self.user_keyboard(sub, lang))
        await self.db.update(sid, user_msg_id=prompt.message_id)

    @staticmethod
    def _draft_prompt(sub: Submission, lang: str) -> str:
        """草稿的“请选择投稿方式”提示。"""
        text = t(lang, "choose_mode", desc=describe(sub.items, lang))
        return text + t(lang, "choose_or_merge") if sub.merge_to else text

    async def _join_album(self, target: Submission, first: Message, items: list[dict], lang: str) -> Notice | None:
        """把相册后到的部分并进同一个相册生成的投稿 target：
        - 还是草稿：直接加进去，原来那条“请选择投稿方式”改成新的数量，不再发新的提示
        - 已提交、待审核：加进去，审核群收到修改后的预览，并告诉投稿人
        返回 None 表示已经并进去；否则返回原因（比如已经开始审核），调用方把这部分当成新投稿。"""
        # 每次都按最新读到的投稿合并、带版本号写：合并期间投稿人可能用 Telegram 的编辑改了别的项，
        # 按旧内容写会把那次修改盖掉。版本变了（被改过）或刚好被提交了，就重新读一次再合并
        sid = target.id
        for _ in range(JOIN_TRIES):
            target = await self.db.get(sid)
            if not target:
                return notice("sub_not_found", sid=sid)
            known = {it.get("msg_id") for it in target.items}
            new = [it for it in items if it.get("msg_id") not in known]  # 重启前后同一项收到两次：只算一次
            if not new:
                return None
            merged = [*target.items, *new]  # 后到的部分在相册里也排在后面
            if len(merged) > media.MAX_MEDIA:
                return notice("media_too_many", max=media.MAX_MEDIA)
            if target.status == "draft":
                spoiler = int(any(it.get("spoiler") for it in merged))
                if await self.db.update_if(sid, ("draft",), version=target.version, items=merged, spoiler=spoiler):
                    await self._refresh_draft_prompt(sid, lang)
                    return None
                continue
            err = self._check_editable(target, sid, ("pending",))
            if not err:
                editor = t(self.lang, "submitter_label", name=first.from_user.full_name)
                err = await self._save_edit(target, merged, editor, ("pending",), by_submitter=True)
                if err and err.key == "edit_conflict":
                    continue
            if err:
                return err
            await self.refresh_user_kb(sid)
            await first.reply(t(lang, "album_late_merged", desc=describe(new, lang)))
            return None
        return notice("edit_conflict")

    async def _refresh_draft_prompt(self, sid: int, lang: str) -> None:
        """草稿内容变了：原来那条“请选择投稿方式”改成新的数量和按钮。"""
        sub = await self.db.get(sid)
        if not sub.user_msg_id:
            return
        try:
            await self.bot.edit_message_text(
                chat_id=sub.user_id, message_id=sub.user_msg_id, text=self._draft_prompt(sub, lang),
                reply_markup=await self.user_keyboard(sub, lang))
        except TelegramAPIError as e:
            log.info("更新草稿 #%s 的提示失败：%s", sub.id, e)

    async def _at_limit(self, user_id: int, statuses: tuple[str, ...] = ("draft", "pending")) -> bool:
        """未处理投稿到了 MAX_PENDING_PER_USER；设成 0 表示不限。"""
        limit = self.s.max_pending_per_user
        return bool(limit) and await self.db.count_open_by_user(user_id, statuses) >= limit

    async def _merge_target(self, first: Message, items: list[dict]) -> int | None:
        """回复自己的一条投稿（还能修改的）发来的图片视频：可以加到那条投稿里，返回它的编号。
        审核员改过的稿件投稿人不能再改（见 _save_edit），加不进去，不给这个选择；
        按图片视频的规则加不进去的（那条投稿里有文件 / 音频、合起来超过 10 个……）也不给，当成新投稿。"""
        reply = explicit_reply(first)
        if not reply or not media_count(items):
            return None
        found = await self.db.find_by_user_message(first.from_user.id, reply.message_id)
        target = await self.db.get(found[0]) if found else None
        if (target and target.user_id == first.from_user.id and target.status in SUBMITTER_EDITABLE
                and not target.reviewer_edited and media.add(target.items, items)[1] is None):
            return target.id
        return None

    async def merge_draft(self, sid: int, user_id: int, editor: str) -> Notice | None:
        """把草稿里的图片视频加到它回复的那条投稿（merge_to）里，草稿随即作废。"""
        draft = await self.db.get(sid)
        if not draft or draft.user_id != user_id or not draft.merge_to:
            return notice("invalid_sub")
        # 先把草稿作废再加图：连点两下时只有抢到的那一次能加，不会加两遍；加不进去就恢复成草稿
        if not await self.db.transition(sid, ("draft",), "cancelled"):
            return notice("already_handled")
        err = await self.change_media(draft.merge_to, "add", 0, draft.items, editor, SUBMITTER_EDITABLE,
                                      by_submitter=True)
        if err:
            await self.db.transition(sid, ("cancelled",), "draft")
            return err
        if draft.user_msg_id:
            # 草稿的提示会改成“已加到你之前的投稿里”：算那条投稿的回复，回复它能找到那条投稿，下次改稿时一起删掉
            await self.db.update(sid, user_msg_id=None)
            await self._swap_ids(draft.merge_to, "user_ack", [draft.user_msg_id], append=True)
        return None

    async def remove_own_media(self, sid: int, user_id: int, index: int, editor: str, version: int) -> Notice | None:
        """投稿人删掉自己投稿里的第 index 个图片视频（草稿、待审核时）。version：删除面板是按哪个内容版本显示的。"""
        sub = await self.db.get(sid)
        if not sub or sub.user_id != user_id:
            return notice("invalid_sub")
        return await self.change_media(sid, "remove", index, [], editor, SUBMITTER_EDITABLE, by_submitter=True,
                                       version=version)

    async def submit(self, sid: int, user_id: int, anonymous: bool) -> Notice | None:
        sub = await self.db.get(sid)
        if not sub or sub.user_id != user_id:
            return notice("invalid_sub")
        # 封禁时会作废 TA 的草稿，但封禁前一刻才建好的草稿可能漏掉：提交时再查一次，作废这份草稿
        db_user = await self.db.get_user(user_id)
        if db_user and db_user.banned:
            await self.db.transition(sid, ("draft",), "cancelled")
            return notice("banned")
        err = await self._cooldown(user_id)
        if err:
            return err
        # 草稿建的时候已经按上限查过，这里只拦没查过的：回复旧投稿发图生成的草稿（见 _receive）
        if sub.merge_to and await self._at_limit(user_id, ("pending",)):
            return notice("too_many")
        hits = spam.check(sub.items, self.s.spam_rules)
        err = self._spam_blocked(hits)  # 草稿保留，改了内容可以重新提交
        if err:
            return err
        err = await self._length_error(replace(sub, anonymous=anonymous), sub.items)  # 草稿保留，改短了可以重新提交
        if err:
            return err
        if not await self.db.transition(sid, ("draft",), "pending", anonymous=int(anonymous), submitted_at=now_ts(),
                                        spam_flags=hits or None):
            return notice("already_handled")
        try:
            await self._send_to_review(sid)
        except Exception:  # 审核群看不到的待审核稿没人能处理：退回草稿，投稿人可以再点一次
            log.exception("投稿 #%s 发到审核群失败，退回草稿", sid)
            await self.db.transition(sid, ("pending",), "draft", submitted_at=None, spam_flags=None)
            return notice("submit_failed")
        await self.refresh_stats()
        return None

    async def _cooldown(self, user_id: int) -> Notice | None:
        """新用户冷却：还没有稿件发布过的投稿人，距上次提交不足 NEW_USER_COOLDOWN_MINUTES 分钟就不能再提交。"""
        minutes = self.s.new_user_cooldown_min
        if not minutes:
            return None
        summary = await self.db.user_summary(user_id)
        if summary["published"] or not summary["last_at"]:
            return None
        wait = summary["last_at"] + minutes * 60 - now_ts()
        return notice("cooldown", m=-(-wait // 60)) if wait > 0 else None  # 向上取整到分钟

    async def cancel_draft(self, sid: int, user_id: int) -> Notice | None:
        sub = await self.db.get(sid)
        if not sub or sub.user_id != user_id:
            return notice("invalid_sub")
        if not await self.db.transition(sid, ("draft",), "cancelled"):
            return notice("cannot_cancel")
        return None

    async def _send_to_review(self, sid: int) -> None:
        sub = await self.db.get(sid)
        user = await self.db.get_user(sub.user_id)
        # 预览就是频道里最终的样子（含落款），方便审核
        preview = await send_items(
            self.bot, self.s.review_chat_id, sub.items, sig=await self._signature(sub, link=True), spoiler=False,
        )
        try:
            ctrl = await self.bot.send_message(
                self.s.review_chat_id,
                control_text(sub, user, self.s.tz, None, self.lang),
                reply_markup=control_kb(sub, self.lang),
                reply_parameters=_reply_to(preview[0].message_id),
                link_preview_options=NO_PREVIEW,
            )
        except Exception:  # 没有控制按钮消息的预览没法操作，重新提交时还会再发一份
            await self._delete_old_preview([m.message_id for m in preview])
            raise
        await self.db.update(sid, review_msg_id=ctrl.message_id)
        await self.db.link_review_messages(sid, [m.message_id for m in preview] + [ctrl.message_id])
