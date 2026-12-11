"""Уведомления админам в бота + запись в журнал."""
from __future__ import annotations

import logging
import time

from aiogram import Bot

from .config import Config
from .db import DB

log = logging.getLogger(__name__)


class Notifier:
    def __init__(self, bot: Bot, db: DB, cfg: Config):
        self.bot = bot
        self.db = db
        self.cfg = cfg
        self._last: dict[str, float] = {}

    async def recipients(self) -> set[int]:
        return set(self.cfg.owner_ids) | await self.db.admin_ids()

    async def send(self, text: str, *, key: str | None = None, cooldown: int = 3600,
                   important: bool = True) -> None:
        """important=False — шлём, только если в настройках включены уведомления об ошибках.
        key — не повторять одно и то же уведомление чаще, чем раз в cooldown секунд."""
        if key:
            t = time.monotonic()
            if t - self._last.get(key, -1e9) < cooldown:
                return
            self._last[key] = t
        try:
            await self.db.add_event(text)
        except Exception:
            log.exception("Не удалось записать событие")
        if not important and await self.db.setting("notify_errors") != "1":
            return
        for uid in await self.recipients():
            try:
                await self.bot.send_message(uid, text)
            except Exception as e:  # админ не запускал бота, заблокировал и т.п.
                log.warning("Не удалось отправить уведомление %s: %s", uid, e)

    def forget(self, key: str) -> None:
        self._last.pop(key, None)
