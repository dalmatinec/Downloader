"""Аккаунты: список, вход по номеру или строке сессии, основной и запасные."""
from __future__ import annotations

import re
import time
from contextlib import suppress

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message
from telethon import errors as te

from ..accounts import STATUS_TEXT, AccountManager, acc_label
from ..config import Config
from ..db import DB
from ..errors import classify
from .ui import HOME, AccCb, Nav, St, btn, esc, fmt_ts, grid, kb, render

router = Router()
router.message.filter(F.chat.type == "private")

TEXT_INPUT = F.text & ~F.text.startswith("/")
BACK = btn("⬅️ Назад", Nav(to="accounts"))


async def accounts_view(db: DB):
    accs = await db.accounts()
    lines = ["👤 <b>Аккаунты</b>", "",
             "🟢 Основной: рассылает посты.",
             "🟡 Запасной: молчит и ждет. Если основной забанят, заморозят или удалят, запасной сам начнет рассылать.",
             "", "Замена идет по порядку, сверху вниз."]
    if not accs:
        lines += ["", "Аккаунтов пока нет. Нажми Добавить аккаунт."]
    elif not any(a["status"] == "reserve" for a in accs):
        lines += ["", "⚠️ Нет запасного аккаунта. Добавь хотя бы один, чтобы рассылка не встала."]
    items = [btn(f"{STATUS_TEXT[a['status']][:1]} {acc_label(a)}", AccCb(a="view", id=a["id"])) for a in accs]
    rows = grid(items) + [[btn("➕ Добавить аккаунт", AccCb(a="add")), HOME]]
    return "\n".join(lines), kb(*rows)


async def account_view(db: DB, mgr: AccountManager, cfg: Config, acc_id: int):
    a = await db.account(acc_id)
    if not a:
        return "Аккаунт не найден.", kb([BACK])
    accs = await db.accounts()
    pos = [x["id"] for x in accs].index(acc_id) + 1
    total_groups = len([g for g in await db.groups() if g["chat_id"]])
    lines = [f"👤 <b>{esc(acc_label(a))}</b>", ""]
    lines.append(f"Статус: {STATUS_TEXT[a['status']]}")
    if a["status"] == "reserve":
        lines.append(f"Место в очереди замены: {pos}")
    if a["status_reason"] and a["status"] not in ("active", "reserve"):
        lines.append(f"Причина: {esc(a['status_reason'])}, {fmt_ts(a['status_at'], cfg.tz)}")
    if a["id"] in mgr.offline:
        lines.append(f"📶 Нет связи: {esc(mgr.offline[a['id']])}")
    flood = mgr.flood_until.get(a["id"], 0)
    if flood > time.time():
        lines.append(f"⏳ Telegram просит подождать еще {int(flood - time.time()) // 60 + 1} мин")
    lines.append("")
    if a["name"]:
        lines.append(f"Имя: {esc(a['name'])}")
    lines.append(f"📱 Номер: {esc(a['phone'] or 'не указан')}")
    lines.append(f"👥 Вступил в группы: {await db.joined_count(a['id'])} из {total_groups}")
    if a["status"] in ("limited", "frozen"):
        lines += ["", "💡 Зайди в этот аккаунт и напиши @SpamBot. Когда ограничение снимут, нажми Вернуть в запас."]

    buttons = []
    if a["status"] == "reserve":
        buttons.append(btn("⭐ Сделать основным", AccCb(a="activate", id=acc_id)))
    buttons.append(btn("🩺 Проверить", AccCb(a="check", id=acc_id)))
    if a["status"] in ("active", "reserve"):
        buttons += [btn("⬆️ Выше в очереди", AccCb(a="up", id=acc_id)),
                    btn("⬇️ Ниже в очереди", AccCb(a="down", id=acc_id)),
                    btn("⛔ Отключить", AccCb(a="disable", id=acc_id))]
    else:
        buttons.append(btn("↩️ Вернуть в запас", AccCb(a="restore", id=acc_id)))
    buttons += [btn("🗑 Удалить", AccCb(a="del", id=acc_id)), BACK]
    return "\n".join(lines), kb(*grid(buttons))


@router.callback_query(Nav.filter(F.to == "accounts"))
async def cb_accounts(call: CallbackQuery, db: DB):
    await render(call, *await accounts_view(db))


@router.callback_query(AccCb.filter(F.a == "view"))
async def cb_view(call: CallbackQuery, callback_data: AccCb, db: DB, mgr: AccountManager, cfg: Config):
    await render(call, *await account_view(db, mgr, cfg, callback_data.id))


@router.callback_query(AccCb.filter(F.a.in_({"up", "down"})))
async def cb_move(call: CallbackQuery, callback_data: AccCb, db: DB, mgr: AccountManager, cfg: Config):
    await db.move_account(callback_data.id, -1 if callback_data.a == "up" else 1)
    await render(call, *await account_view(db, mgr, cfg, callback_data.id))


@router.callback_query(AccCb.filter(F.a == "activate"))
async def cb_activate(call: CallbackQuery, callback_data: AccCb, db: DB, mgr: AccountManager, cfg: Config):
    err = await mgr.set_active(callback_data.id)
    await call.answer(f"❌ {err}" if err else "⭐ Теперь этот аккаунт основной", show_alert=bool(err))
    await render(call, *await account_view(db, mgr, cfg, callback_data.id))


@router.callback_query(AccCb.filter(F.a == "check"))
async def cb_check(call: CallbackQuery, callback_data: AccCb, db: DB, mgr: AccountManager, cfg: Config):
    await call.answer("Проверяю")
    result = await mgr.check(callback_data.id)
    await call.message.answer(result)
    await render(call, *await account_view(db, mgr, cfg, callback_data.id), new=True)


@router.callback_query(AccCb.filter(F.a == "disable"))
async def cb_disable(call: CallbackQuery, callback_data: AccCb, db: DB, mgr: AccountManager, cfg: Config):
    await mgr.disable(callback_data.id)
    await call.answer("⛔ Аккаунт отключен")
    await render(call, *await account_view(db, mgr, cfg, callback_data.id))


@router.callback_query(AccCb.filter(F.a == "restore"))
async def cb_restore(call: CallbackQuery, callback_data: AccCb, db: DB, mgr: AccountManager, cfg: Config):
    err = await mgr.restore(callback_data.id)
    await call.answer(f"❌ {err}" if err else "↩️ Аккаунт снова в запасе", show_alert=bool(err))
    await render(call, *await account_view(db, mgr, cfg, callback_data.id))


@router.callback_query(AccCb.filter(F.a == "del"))
async def cb_del(call: CallbackQuery, callback_data: AccCb, db: DB):
    a = await db.account(callback_data.id)
    if not a:
        return await call.answer("Аккаунт не найден")
    await render(call, f"🗑 Удалить {esc(acc_label(a))} из бота?\n\nБот выйдет из этого аккаунта. "
                       "Сам аккаунт в Telegram останется.",
                 kb([btn("✅ Да, удалить", AccCb(a="delok", id=a["id"])),
                     btn("✖️ Нет", AccCb(a="view", id=a["id"]))]))


@router.callback_query(AccCb.filter(F.a == "delok"))
async def cb_delok(call: CallbackQuery, callback_data: AccCb, db: DB, mgr: AccountManager):
    await mgr.remove(callback_data.id)
    await call.answer("Аккаунт удален")
    await render(call, *await accounts_view(db))


# ================= добавление =================
@router.callback_query(AccCb.filter(F.a == "add"))
async def cb_add(call: CallbackQuery, db: DB):
    first = not await db.accounts()
    role = ("Это будет первый аккаунт, он станет основным." if first
            else "Новый аккаунт встанет в запас, в конец очереди.")
    await render(call,
                 "➕ <b>Добавить аккаунт</b>\n\n"
                 f"{role}\n\n"
                 "📱 <b>По номеру.</b> Пришлешь номер телефона, потом код из Telegram. Самый простой способ.\n\n"
                 "🔑 <b>Строка сессии.</b> Если у тебя уже есть готовая сессия Telethon.",
                 kb([btn("📱 По номеру", AccCb(a="phone")), btn("🔑 Строка сессии", AccCb(a="session"))], [BACK]))


@router.callback_query(AccCb.filter(F.a == "phone"))
async def cb_phone(call: CallbackQuery, state: FSMContext):
    await state.set_state(St.acc_phone)
    await render(call, "📱 <b>Шаг 1 из 2</b>\n\nПришли номер телефона аккаунта с кодом страны.\n"
                       "Например: <code>+77001234567</code>", kb([BACK]))


@router.message(St.acc_phone, TEXT_INPUT)
async def on_phone(message: Message, state: FSMContext, mgr: AccountManager):
    phone = "+" + re.sub(r"\D", "", message.text)
    if len(phone) < 8:
        return await message.answer("Не похоже на номер. Пример: <code>+77001234567</code>", reply_markup=kb([BACK]))
    try:
        await mgr.login_start(message.from_user.id, phone)
    except te.PhoneNumberInvalidError:
        return await message.answer("❌ Telegram не принял номер. Проверь и пришли еще раз.", reply_markup=kb([BACK]))
    except te.PhoneNumberBannedError:
        await state.clear()
        return await message.answer("❌ Этот номер заблокирован в Telegram.", reply_markup=kb([BACK]))
    except Exception as e:
        await state.clear()
        return await message.answer(f"❌ Не получилось отправить код: {esc(classify(e).reason)}",
                                    reply_markup=kb([BACK]))
    await state.set_state(St.acc_code)
    await message.answer(
        "📩 <b>Шаг 2 из 2</b>\n\n"
        "Telegram прислал код на этот аккаунт. Он придет в приложение Telegram или по SMS.\n\n"
        "❗ Напиши код <b>через пробелы</b>, вот так: <code>1 2 3 4 5</code>\n"
        "Если отправить код слитно, Telegram может его отменить.",
        reply_markup=kb([BACK]))


@router.message(St.acc_code, TEXT_INPUT)
async def on_code(message: Message, state: FSMContext, db: DB, mgr: AccountManager, cfg: Config):
    code = re.sub(r"\D", "", message.text)
    if not mgr.login_pending(message.from_user.id):
        await state.clear()
        return await message.answer("Вход сбросился. Начни заново.", reply_markup=kb([BACK]))
    if not 4 <= len(code) <= 6:
        return await message.answer("Код это 5 цифр. Напиши через пробелы: <code>1 2 3 4 5</code>",
                                    reply_markup=kb([BACK]))
    try:
        result = await mgr.login_code(message.from_user.id, code)
    except te.PhoneCodeInvalidError:
        return await message.answer("❌ Код неверный. Попробуй еще раз.", reply_markup=kb([BACK]))
    except te.PhoneCodeExpiredError:
        await state.clear()
        await mgr.login_cancel(message.from_user.id)
        return await message.answer("⌛ Код устарел или Telegram его отменил. Начни вход заново.",
                                    reply_markup=kb([btn("📱 Заново", AccCb(a="phone")), BACK]))
    except Exception as e:
        await state.clear()
        await mgr.login_cancel(message.from_user.id)
        return await message.answer(f"❌ Не получилось войти: {esc(classify(e).reason)}", reply_markup=kb([BACK]))
    if result == "password":
        await state.set_state(St.acc_password)
        return await message.answer("🔐 На аккаунте стоит облачный пароль. Пришли его.\n"
                                    "Сообщение с паролем я сразу удалю.", reply_markup=kb([BACK]))
    await state.clear()
    await _done(message, db, mgr, cfg, result)


@router.message(St.acc_password, TEXT_INPUT)
async def on_password(message: Message, state: FSMContext, db: DB, mgr: AccountManager, cfg: Config):
    password = message.text
    with suppress(Exception):
        await message.delete()
    if not mgr.login_pending(message.from_user.id):
        await state.clear()
        return await message.answer("Вход сбросился. Начни заново.", reply_markup=kb([BACK]))
    try:
        acc = await mgr.login_password(message.from_user.id, password)
    except te.PasswordHashInvalidError:
        return await message.answer("❌ Пароль неверный. Попробуй еще раз.", reply_markup=kb([BACK]))
    except Exception as e:
        await state.clear()
        await mgr.login_cancel(message.from_user.id)
        return await message.answer(f"❌ Не получилось войти: {esc(classify(e).reason)}", reply_markup=kb([BACK]))
    await state.clear()
    await _done(message, db, mgr, cfg, acc)


@router.callback_query(AccCb.filter(F.a == "session"))
async def cb_session(call: CallbackQuery, state: FSMContext):
    await state.set_state(St.acc_session)
    await render(call, "🔑 Пришли строку сессии Telethon.\nСообщение я сразу удалю.", kb([BACK]))


@router.message(St.acc_session, TEXT_INPUT)
async def on_session(message: Message, state: FSMContext, db: DB, mgr: AccountManager, cfg: Config):
    session = message.text.strip()
    with suppress(Exception):
        await message.delete()
    await state.clear()
    try:
        acc = await mgr.add_session(session)
    except ValueError as e:
        return await message.answer(f"❌ Сессия не подошла: {esc(e)}", reply_markup=kb([BACK]))
    except Exception as e:
        return await message.answer(f"❌ Сессия не подошла: {esc(classify(e).reason)}", reply_markup=kb([BACK]))
    await _done(message, db, mgr, cfg, acc)


async def _done(message: Message, db: DB, mgr: AccountManager, cfg: Config, acc) -> None:
    acc = await db.account(acc["id"])
    role = "Он основной и будет рассылать." if acc["status"] == "active" else "Он в запасе и ждет своей очереди."
    await message.answer(f"✅ Аккаунт {esc(acc_label(acc))} добавлен. {role}")
    await render(message, *await account_view(db, mgr, cfg, acc["id"]))
