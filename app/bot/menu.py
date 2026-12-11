"""Главное меню, журнал, пауза."""
from __future__ import annotations

import re

from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from ..accounts import AccountManager, acc_label
from ..config import Config
from ..db import DB
from ..sender import Sender
from .ui import HOME, Nav, btn, esc, fmt_next, fmt_ts, kb, render

router = Router()
router.message.filter(F.chat.type == "private")


async def home_view(db: DB, mgr: AccountManager, cfg: Config):
    act = mgr.active()
    acc = await db.account(act[0]) if act else None
    accounts = await db.accounts()
    reserves = sum(a["status"] == "reserve" for a in accounts)
    slots = await db.slots()
    on = sum(s["enabled"] for s in slots)
    groups = await db.groups()
    err = sum(g["status"] == "error" for g in groups)
    pend = sum(g["status"] == "pending" for g in groups)
    sent, failed = await db.stats_today()
    paused = await db.setting("paused") == "1"

    lines = ["<b>📡 Панель рассылки</b>", ""]
    if mgr.storage_error:
        lines += [f"⚠️ <b>Хранилище:</b> {esc(mgr.storage_error)}", ""]
    lines.append(f"👤 Рассылает: <b>{esc(acc_label(acc))}</b>" if acc else "👤 Рассылает: ⚠️ <b>нет аккаунта</b>")
    lines.append(f"🛟 В резерве: {reserves}")
    lines.append(f"🧩 Слоты: {on} работает из {len(slots)}")
    g_line = f"👥 Группы: {len(groups)}"
    if err:
        g_line += f" · ⚠️ {err} с ошибкой"
    if pend:
        g_line += f" · ⏳ {pend} ждут одобрения"
    lines.append(g_line)
    lines.append(f"📨 Сегодня: {sent} отправлено" + (f", {failed} ошибок" if failed else ""))
    if paused:
        lines += ["", "⏸ <b>Вся рассылка на паузе</b>"]
    elif acc:
        lines.append(f"⏭ Следующая отправка: {fmt_next(await db.next_due_at(), cfg.tz)}")

    markup = kb(
        [btn("🧩 Слоты", Nav(to="slots")), btn("👥 Группы", Nav(to="groups"))],
        [btn("👤 Аккаунты", Nav(to="accounts")), btn("⚙️ Настройки", Nav(to="settings"))],
        [btn("📜 Журнал", Nav(to="log")), btn("👮 Админы", Nav(to="admins"))],
        [btn("▶️ Запустить рассылку" if paused else "⏸ Пауза всей рассылки", Nav(to="pause")),
         btn("🔄", Nav(to="home"))],
    )
    return "\n".join(lines), markup


@router.message(CommandStart())
@router.message(Command("menu", "cancel"))
async def cmd_start(message: Message, state: FSMContext, db: DB, mgr: AccountManager, cfg: Config):
    if await state.get_state():
        await mgr.login_cancel(message.from_user.id)
        await state.clear()
    await render(message, *await home_view(db, mgr, cfg))


@router.callback_query(Nav.filter(F.to == "home"))
async def cb_home(call: CallbackQuery, db: DB, mgr: AccountManager, cfg: Config):
    await render(call, *await home_view(db, mgr, cfg))


@router.callback_query(Nav.filter(F.to == "noop"))
async def cb_noop(call: CallbackQuery):
    await call.answer()


@router.callback_query(Nav.filter(F.to == "pause"))
async def cb_pause(call: CallbackQuery, db: DB, mgr: AccountManager, cfg: Config, sender: Sender):
    paused = await db.setting("paused") == "1"
    await db.set_setting("paused", "0" if paused else "1")
    sender.poke()
    await call.answer("▶️ Рассылка запущена" if paused else "⏸ Рассылка на паузе")
    await render(call, *await home_view(db, mgr, cfg))


@router.callback_query(Nav.filter(F.to == "log"))
async def cb_log(call: CallbackQuery, db: DB, cfg: Config):
    events = await db.events(25)
    lines = ["<b>📜 Журнал</b> — последние события", ""]
    for e in events:
        text = re.sub(r"<[^>]+>", "", e["text"]).replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
        lines.append(f"<code>{fmt_ts(e['ts'], cfg.tz)}</code> {esc(text)}")
    if not events:
        lines.append("Пока пусто.")
    text = "\n".join(lines)
    if len(text) > 4000:
        text = text[:4000].rsplit("\n", 1)[0]
    await render(call, text, kb([btn("🔄", Nav(to="log")), HOME]))


@router.message()
async def fallback(message: Message, db: DB, mgr: AccountManager, cfg: Config):
    await render(message, *await home_view(db, mgr, cfg))
