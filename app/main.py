"""Точка входа: python -m app.main"""
from __future__ import annotations

import asyncio
import logging
import time
from logging.handlers import RotatingFileHandler

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.fsm.storage.memory import MemoryStorage

from . import config
from .accounts import AccountManager
from .bot import setup_routers
from .db import DB
from .notify import Notifier
from .sender import Sender

log = logging.getLogger("app")


def setup_logging(cfg: config.Config) -> None:
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    fh = RotatingFileHandler(cfg.data_dir / "bot.log", maxBytes=5_000_000, backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(sh)
    root.addHandler(fh)
    logging.getLogger("telethon").setLevel(logging.WARNING)
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)


async def supervised(name: str, factory, notifier: Notifier) -> None:
    """Перезапускает фоновую задачу, если она упала. Пауза растёт: 5 с, 10 с ... до 5 мин."""
    delay = 5
    while True:
        started = time.monotonic()
        try:
            await factory()
            log.warning("Задача %s завершилась, перезапускаю", name)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.exception("Задача %s упала", name)
            await notifier.send(f"⚠️ Сбой в модуле {name}. Перезапускаю его сам.\n<code>{type(e).__name__}: {e}</code>",
                                key=f"crash:{name}", cooldown=1800)
        if time.monotonic() - started > 600:
            delay = 5
        await asyncio.sleep(delay)
        delay = min(delay * 2, 300)


async def main() -> None:
    cfg = config.load()
    setup_logging(cfg)

    db = DB(cfg.db_path, cfg.tz)
    await db.connect()

    bot = Bot(cfg.bot_token, default=DefaultBotProperties(parse_mode="HTML", link_preview_is_disabled=True))
    notifier = Notifier(bot, db, cfg)
    mgr = AccountManager(cfg, db, bot, notifier)
    sender = Sender(db, mgr, notifier)

    dp = Dispatcher(storage=MemoryStorage())
    dp["cfg"] = cfg
    dp["db"] = db
    dp["mgr"] = mgr
    dp["sender"] = sender
    dp["notifier"] = notifier
    setup_routers(dp)

    if cfg.storage_chat_id:
        try:
            await bot.get_chat(cfg.storage_chat_id)
        except Exception as e:
            mgr.storage_error = f"бот не видит канал-хранилище: {e}"
            log.error(mgr.storage_error)
    else:
        mgr.storage_error = "не задан STORAGE_CHAT_ID"

    await mgr.start()

    tasks = [
        asyncio.create_task(supervised("рассылка", sender.run, notifier)),
        asyncio.create_task(supervised("проверка аккаунтов", mgr.health_loop, notifier)),
        asyncio.create_task(supervised("вступление в группы", mgr.join_loop, notifier)),
    ]
    await notifier.send("✅ Бот запущен. Нажми /start, чтобы открыть меню.", key="started", cooldown=60)
    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await mgr.stop()
        await db.close()
        await bot.session.close()


def run() -> None:
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit) as e:
        if isinstance(e, SystemExit) and e.code not in (None, 0):
            raise


if __name__ == "__main__":
    run()
