"""Главное меню, помощь, журнал, пауза."""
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
    spare = sum(a["status"] == "reserve" for a in accounts)
    slots = await db.slots()
    on = sum(s["enabled"] for s in slots)
    groups = await db.groups()
    err = sum(g["status"] == "error" for g in groups)
    sent, _ = await db.stats_today()
    paused = await db.setting("paused") == "1"

    lines = ["📡 <b>Панель рассылки</b>", ""]
    if mgr.storage_error:
        lines += [f"⚠️ Хранилище постов: {esc(mgr.storage_error)}", ""]
    if acc:
        lines.append(f"👤 Рассылает: <b>{esc(acc_label(acc))}</b>")
    else:
        lines.append("👤 Рассылает: ⚠️ <b>нет аккаунта</b>, добавь в разделе Аккаунты")
    lines.append(f"🛟 Запасных аккаунтов: {spare}")
    lines.append(f"📢 Слотов включено: {on} из {len(slots)}")
    lines.append(f"👥 Групп: {len(groups)}" + (f", с ошибкой: {err}" if err else ""))
    lines.append(f"📨 Отправлено сегодня: {sent}")
    if paused:
        lines += ["", "⏸ <b>Рассылка на паузе</b>"]
    elif acc:
        lines.append(f"⏭ Следующая отправка: {fmt_next(await db.next_due_at(), cfg.tz)}")

    markup = kb(
        [btn("📢 Слоты", Nav(to="slots")), btn("👥 Группы", Nav(to="groups"))],
        [btn("👤 Аккаунты", Nav(to="accounts")), btn("⚙️ Настройки", Nav(to="settings"))],
        [btn("📜 Журнал", Nav(to="log")), btn("❓ Помощь", Nav(to="help"))],
        [btn("▶️ Запустить" if paused else "⏸ Пауза", Nav(to="pause")), btn("🔄 Обновить", Nav(to="home"))],
    )
    return "\n".join(lines), markup


HELP = """❓ <b>Как это работает</b>

<b>1. Аккаунты</b>
Добавь основной аккаунт и 1 или 2 запасных.
🟢 Основной рассылает посты.
🟡 Запасные молчат и ждут.

<b>2. Группы</b>
Пришли ссылки на группы. Аккаунты сами в них вступят.

<b>3. Слоты</b>
Нажми Новый слот, перешли пост, выбери интервал и группы, нажми Запустить.

<b>Если аккаунт забанят, заморозят или удалят</b>
Бот сам переключится на запасной аккаунт и пришлет уведомление. Рассылка не остановится. Тебе нужно только добавить новый запасной аккаунт, чтобы запас был всегда.

<b>Если аккаунт получил спамблок</b>
Бот уберет его из работы. Зайди в этот аккаунт и напиши @SpamBot. Когда блок снимут, открой аккаунт в боте и нажми Вернуть в запас.

<b>Пауза</b>
Кнопка Пауза в меню останавливает всю рассылку. Нажми Запустить, чтобы продолжить."""


@router.message(CommandStart())
@router.message(Command("menu", "cancel"))
async def cmd_start(message: Message, state: FSMContext, db: DB, mgr: AccountManager, cfg: Config):
    if await state.get_state():
        await mgr.login_cancel(message.from_user.id)
        await state.clear()
    await render(message, *await home_view(db, mgr, cfg))


@router.message(Command("help"))
async def cmd_help(message: Message):
    await render(message, HELP, kb([HOME]))


@router.callback_query(Nav.filter(F.to == "home"))
async def cb_home(call: CallbackQuery, db: DB, mgr: AccountManager, cfg: Config):
    await render(call, *await home_view(db, mgr, cfg))


@router.callback_query(Nav.filter(F.to == "help"))
async def cb_help(call: CallbackQuery):
    await render(call, HELP, kb([btn("👤 К аккаунтам", Nav(to="accounts")), HOME]))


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
    lines = ["📜 <b>Журнал</b>, последние события", ""]
    for e in events:
        text = re.sub(r"<[^>]+>", "", e["text"]).replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
        lines.append(f"<code>{fmt_ts(e['ts'], cfg.tz)}</code> {esc(text)}")
    if not events:
        lines.append("Пока пусто.")
    text = "\n".join(lines)
    if len(text) > 4000:
        text = text[:4000].rsplit("\n", 1)[0]
    await render(call, text, kb([btn("🔄 Обновить", Nav(to="log")), HOME]))


@router.message()
async def fallback(message: Message, db: DB, mgr: AccountManager, cfg: Config):
    await render(message, *await home_view(db, mgr, cfg))
