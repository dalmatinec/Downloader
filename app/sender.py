"""Рассыльщик: берёт ближайшую задачу (слот → группа), пересылает пост, разбирает ошибки."""
from __future__ import annotations

import asyncio
import json
import logging
import random
import time

from .accounts import AccountManager, acc_label
from .db import DB, now
from .errors import Kind, classify
from .notify import Notifier

log = logging.getLogger(__name__)

DELETE_CHECK_AFTER = 120   # через сколько секунд проверять, не удалили ли пост


class Sender:
    def __init__(self, db: DB, mgr: AccountManager, notifier: Notifier):
        self.db = db
        self.mgr = mgr
        self.notifier = notifier
        self.wake = asyncio.Event()
        self.started_at = time.time()
        self._not_member: dict[tuple[int, int], int] = {}
        self._checks: set[asyncio.Task] = set()

    def poke(self) -> None:
        """Разбудить рассыльщика (например, после «Разослать сейчас»)."""
        self.wake.set()

    async def _sleep(self, seconds: float) -> None:
        self.wake.clear()
        try:
            await asyncio.wait_for(self.wake.wait(), timeout=max(0.5, seconds))
        except asyncio.TimeoutError:
            pass

    async def run(self) -> None:
        while True:
            if await self.db.setting("paused") == "1" or not self.mgr.cfg.storage_chat_id:
                await self._sleep(15)
                continue
            act = self.mgr.active()
            if not act:
                await self._sleep(15)
                continue
            acc_id, client = act
            wait = self.mgr.flood_until.get(acc_id, 0) - time.time()
            if wait > 0:
                await asyncio.sleep(min(wait, 30))
                continue
            job = await self.db.due_job(await self.db.setting_int("group_gap"))
            if not job:
                nxt = await self.db.next_due_at()
                await self._sleep(min(max((nxt or 0) - now(), 1), 30) if nxt else 30)
                continue
            sent = await self._send(acc_id, client, job)
            if sent:
                dmin = await self.db.setting_int("send_delay_min")
                dmax = max(dmin, await self.db.setting_int("send_delay_max"))
                await asyncio.sleep(random.uniform(dmin, dmax))
            else:
                await asyncio.sleep(3)

    async def _send(self, acc_id: int, client, job) -> bool:
        sid, gid = job["slot_id"], job["group_id"]
        title = job["title"] or str(job["chat_id"])
        posts = await self.db.posts(sid)
        if not posts:
            await self.db.postpone(sid, gid, 300)
            return False
        post = posts[job["post_idx"] % len(posts)]
        ids = json.loads(post["storage_ids"])
        group = await self.db.group(gid)

        try:
            state = await self.mgr.ensure_member(acc_id, client, group)
            if state == "pending":
                await self.db.set_sg_status(sid, gid, "wait", "ждет одобрения заявки на вступление")
                await self.db.postpone(sid, gid, 1800)
                return False
            if state == "nolink":
                acc = await self.db.account(acc_id)
                await self._group_problem(
                    sid, gid, title, f"аккаунт {acc_label(acc)} не состоит в группе, а ссылки для вступления нет. "
                                     "Добавь его в группу вручную или пришли ссылку в карточке группы")
                return False
            if state.startswith("failed:"):
                await self._group_problem(sid, gid, title, "не получилось вступить: " + state.split(":", 1)[1])
                return False

            storage = await self.mgr.storage_peer(acc_id, client)
            sent = await client.forward_messages(job["chat_id"], ids, from_peer=storage)
        except Exception as e:
            v = classify(e)
            await self.db.inc_stat("failed")
            log.warning("Слот %s в %s: %s", job["slot_name"], title, v.reason)

            if v.account_lost:
                await self.db.set_sg_status(sid, gid, "wait", "аккаунт выбыл, отправит запасной")
                await self.mgr.report_lost(acc_id, v)
            elif v.kind == Kind.FLOOD:
                self.mgr.flood_until[acc_id] = time.time() + v.seconds + 5
                await self.db.set_sg_status(sid, gid, "wait", f"Telegram попросил подождать {v.seconds // 60 + 1} мин")
                await self.db.postpone(sid, gid, v.seconds + 5)
                if v.seconds >= 600:
                    acc = await self.db.account(acc_id)
                    await self.notifier.send(
                        f"⏳ Telegram попросил {acc_label(acc)} подождать {v.seconds // 60} мин. Рассылка продолжится сама.",
                        key=f"flood:{acc_id}", cooldown=1800)
            elif v.kind == Kind.SLOWMODE:
                await self.db.set_sg_status(sid, gid, "wait", "в группе медленный режим")
                await self.db.pause_group(gid, now() + v.seconds + 10)
            elif v.kind == Kind.FORBIDDEN:
                await self._group_problem(sid, gid, title, v.reason)
            elif v.kind == Kind.NOT_MEMBER:
                key = (acc_id, gid)
                self._not_member[key] = self._not_member.get(key, 0) + 1
                if self._not_member[key] >= 2:
                    # аккаунт числится в группе, но писать туда не может: скорее всего выгнали или забанили
                    self._not_member.pop(key, None)
                    await self.db.set_membership(acc_id, gid, "kicked", v.reason)
                    await self._group_problem(sid, gid, title, "аккаунт не может писать, похоже его выгнали из группы")
                else:
                    self.mgr.forget_member(acc_id, job["chat_id"])
                    await self.db.set_membership(acc_id, gid, "left", v.reason)
                    await self.db.set_sg_status(sid, gid, "wait", "аккаунт заново вступает в группу")
                    await self.db.postpone(sid, gid, 120)
            elif v.kind == Kind.POST_MISSING:
                await self.db.set_sg_status(sid, gid, "error", f"пост {posts.index(post) + 1}: {v.reason}")
                await self.db.postpone(sid, gid, 60, skip_post=True)
                await self.notifier.send(
                    f"📝 Слот {job['slot_name']}: пост {posts.index(post) + 1} не отправляется, {v.reason}. "
                    "Замени его: Слоты, слот, Посты.", key=f"post:{post['id']}", cooldown=6 * 3600)
            elif v.kind == Kind.NETWORK:
                await self.db.set_sg_status(sid, gid, "wait", "нет связи с Telegram")
                await self.db.postpone(sid, gid, 60)
            else:
                await self.db.set_sg_status(sid, gid, "error", v.reason)
                await self.db.postpone(sid, gid, 600)
                await self.notifier.send(f"⚠️ {_esc(title)}: {_esc(v.reason)}", key=f"other:{gid}",
                                         cooldown=3600, important=False)
            return False

        self._not_member.pop((acc_id, gid), None)
        await self.db.mark_sent(sid, gid, job["interval_min"])
        await self.db.inc_stat("sent")
        if group["status"] == "error":
            await self.db.clear_group_error(gid)
            self.notifier.forget(f"group:{gid}")
        log.info("Отправлено: слот %s в %s", job["slot_name"], title)
        first = sent[0] if isinstance(sent, list) and sent else sent
        if getattr(first, "id", None):
            task = asyncio.create_task(self._check_deleted(client, sid, gid, job["chat_id"], first.id, title))
            self._checks.add(task)
            task.add_done_callback(self._checks.discard)
        return True

    async def _check_deleted(self, client, sid: int, gid: int, chat_id: int, msg_id: int, title: str) -> None:
        """Через пару минут смотрим, не удалили ли пост в группе (антиспам бот, правила группы)."""
        await asyncio.sleep(DELETE_CHECK_AFTER)
        try:
            msg = await client.get_messages(chat_id, ids=msg_id)
        except Exception:
            return
        if msg is not None:
            return
        await self.db.set_sg_status(sid, gid, "deleted", "пост удалили в группе почти сразу после отправки")
        await self.notifier.send(
            f"🗑 <b>{_esc(title)}</b>: пост удалили почти сразу после отправки. "
            "Скорее всего в группе антиспам бот или реклама запрещена правилами.",
            key=f"deleted:{gid}", cooldown=24 * 3600, important=False)

    async def _group_problem(self, sid: int, gid: int, title: str, reason: str) -> None:
        hours = await self.db.setting_int("error_pause_hours")
        await self.db.set_group_error(gid, reason, hours * 3600)
        await self.db.set_sg_status(sid, gid, "error", reason)
        await self.notifier.send(
            f"🚫 <b>{_esc(title)}</b>: {_esc(reason)}.\nГруппа на паузе {hours} ч, потом попробую снова.",
            key=f"group:{gid}", cooldown=24 * 3600, important=False)


def _esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
