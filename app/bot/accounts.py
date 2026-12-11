"""Аккаунты-юзерботы: список, вход по номеру или строке сессии, очередь резервов."""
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
from .ui import HOME, AccCb, Nav, St, btn, esc, fmt_ts, kb, render

router = Router()
router.message.filter(F.chat.type == "private")

TEXT_INPUT = F.text & ~F.text.startswith("/")
CANCEL = btn("✖️ Отмена", Nav(to="accounts"))


async def accounts_view(db: DB):
    accs = await db.accounts()
    lines = ["<b>👤 Аккаунты</b>", "",
             "🟢 основной рассылает. 🟡 резервы молчат, но заранее вступают в группы и сами подхватят "
             "рассылку, если основной удалят, заморозят, забанят или он словит спамблок. Очередь — сверху вниз."]
    if not accs:
        lines += ["", "Аккаунтов нет — добавь первый."]
    rows = [[btn(f"{i}. {STATUS_TEXT[a['status']][:1]} {acc_label(a)}", AccCb(a="view", id=a["id"]))]
            for i, a in enumerate(accs, 1)]
    rows.append([btn("📱 Войти по номеру", AccCb(a="phone")), btn("🔑 Строка сессии", AccCb(a="session"))])
    rows.append([HOME])
    return "\n".join(lines), kb(*rows)


async def account_view(db: DB, mgr: AccountManager, cfg: Config, acc_id: int):
    a = await db.account(acc_id)
    if not a:
        return "Аккаунт не найден.", kb([btn("« Аккаунты", Nav(to="accounts"))])
    accs = await db.accounts()
    pos = [x["id"] for x in accs].index(acc_id) + 1
    total_groups = len([g for g in await db.groups() if g["chat_id"]])
    lines = [f"👤 <b>{esc(acc_label(a))}</b>", ""]
    if a["name"]:
        lines.append(f"Имя: {esc(a['name'])}")
    lines.append(f"📱 {esc(a['phone'] or '—')} · id <code>{a['tg_id']}</code>")
    lines.append(f"Статус: {STATUS_TEXT[a['status']]} · №{pos} в очереди")
    if a["status_reason"] and a["status"] not in ("active", "reserve"):
        lines.append(f"Причина: {esc(a['status_reason'])} ({fmt_ts(a['status_at'], cfg.tz)})")
    if a["id"] in mgr.offline:
        lines.append(f"📶 Нет связи: {esc(mgr.offline[a['id']])}")
    flood = mgr.flood_until.get(a["id"], 0)
    if flood > time.time():
        lines.append(f"⏳ FloodWait ещё {int(flood - time.time()) // 60 + 1} мин")
    lines.append(f"👥 Состоит в группах рассылки: {await db.joined_count(a['id'])} из {total_groups}")
    lines.append(f"🚪 Вступлений за сутки: {await db.joins_last_day(a['id'])} из "
                 f"{await db.setting_int('joins_per_day')}")
    if a["status"] in ("limited", "frozen"):
        lines += ["", "💡 Зайди в этот аккаунт и напиши @SpamBot. Если ограничение сняли — нажми «Вернуть в резерв»."]

    rows = []
    if a["status"] == "reserve":
        rows.append([btn("⭐ Сделать основным", AccCb(a="activate", id=acc_id))])
    rows.append([btn("⬆️ Выше", AccCb(a="up", id=acc_id)), btn("⬇️ Ниже", AccCb(a="down", id=acc_id)),
                 btn("🩺 Проверить", AccCb(a="check", id=acc_id))])
    if a["status"] in ("active", "reserve"):
        rows.append([btn("⛔ Отключить", AccCb(a="disable", id=acc_id))])
    else:
        rows.append([btn("↩️ Вернуть в резерв", AccCb(a="restore", id=acc_id))])
    rows.append([btn("🗑 Удалить", AccCb(a="del", id=acc_id))])
    rows.append([btn("« Аккаунты", Nav(to="accounts"))])
    return "\n".join(lines), kb(*rows)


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
    await call.answer(f"❌ {err}" if err else "⭐ Теперь он основной", show_alert=bool(err))
    await render(call, *await account_view(db, mgr, cfg, callback_data.id))


@router.callback_query(AccCb.filter(F.a == "check"))
async def cb_check(call: CallbackQuery, callback_data: AccCb, db: DB, mgr: AccountManager, cfg: Config):
    await call.answer("Проверяю…")
    result = await mgr.check(callback_data.id)
    await call.message.answer(result)
    await render(call, *await account_view(db, mgr, cfg, callback_data.id), new=True)


@router.callback_query(AccCb.filter(F.a == "disable"))
async def cb_disable(call: CallbackQuery, callback_data: AccCb, db: DB, mgr: AccountManager, cfg: Config):
    await mgr.disable(callback_data.id)
    await render(call, *await account_view(db, mgr, cfg, callback_data.id))


@router.callback_query(AccCb.filter(F.a == "restore"))
async def cb_restore(call: CallbackQuery, callback_data: AccCb, db: DB, mgr: AccountManager, cfg: Config):
    err = await mgr.restore(callback_data.id)
    await call.answer(f"❌ {err}" if err else "↩️ Вернул в резерв", show_alert=bool(err))
    await render(call, *await account_view(db, mgr, cfg, callback_data.id))


@router.callback_query(AccCb.filter(F.a == "del"))
async def cb_del(call: CallbackQuery, callback_data: AccCb, db: DB):
    a = await db.account(callback_data.id)
    if not a:
        return await call.answer("Аккаунт не найден")
    await render(call, f"🗑 Удалить {esc(acc_label(a))}?\nСессия бота на аккаунте будет завершена, "
                       "сам аккаунт останется как был.",
                 kb([btn("✅ Да, удалить", AccCb(a="delok", id=a["id"])),
                     btn("✖️ Нет", AccCb(a="view", id=a["id"]))]))


@router.callback_query(AccCb.filter(F.a == "delok"))
async def cb_delok(call: CallbackQuery, callback_data: AccCb, db: DB, mgr: AccountManager):
    await mgr.remove(callback_data.id)
    await call.answer("Аккаунт удалён")
    await render(call, *await accounts_view(db))


# ================= вход по номеру =================
@router.callback_query(AccCb.filter(F.a == "phone"))
async def cb_phone(call: CallbackQuery, state: FSMContext):
    await state.set_state(St.acc_phone)
    await render(call, "📱 Пришли номер аккаунта в международном формате:\n<code>+77001234567</code>", kb([CANCEL]))


@router.message(St.acc_phone, TEXT_INPUT)
async def on_phone(message: Message, state: FSMContext, mgr: AccountManager):
    phone = "+" + re.sub(r"\D", "", message.text)
    if len(phone) < 8:
        return await message.answer("Не похоже на номер. Пример: <code>+77001234567</code>", reply_markup=kb([CANCEL]))
    try:
        await mgr.login_start(message.from_user.id, phone)
    except te.PhoneNumberInvalidError:
        return await message.answer("❌ Telegram говорит, что номер неверный. Проверь и пришли ещё раз.",
                                    reply_markup=kb([CANCEL]))
    except te.PhoneNumberBannedError:
        await state.clear()
        return await message.answer("❌ Этот номер забанен в Telegram.", reply_markup=kb([CANCEL]))
    except Exception as e:
        await state.clear()
        return await message.answer(f"❌ Не удалось отправить код: {esc(classify(e).reason)}",
                                    reply_markup=kb([CANCEL]))
    await state.set_state(St.acc_code)
    await state.update_data(phone=phone)
    await message.answer(
        "📩 Telegram прислал код — в приложение на этом аккаунте или по SMS.\n\n"
        "❗ Введи его <b>через пробелы</b>: <code>1 2 3 4 5</code>\n"
        "Если отправить код одним числом, Telegram может посчитать, что его украли, и аннулировать.",
        reply_markup=kb([CANCEL]))


@router.message(St.acc_code, TEXT_INPUT)
async def on_code(message: Message, state: FSMContext, db: DB, mgr: AccountManager, cfg: Config):
    code = re.sub(r"\D", "", message.text)
    if not mgr.login_pending(message.from_user.id):
        await state.clear()
        return await message.answer("Вход сброшен, начни заново.", reply_markup=kb([CANCEL]))
    if not 4 <= len(code) <= 6:
        return await message.answer("Код — это 5 цифр. Пришли через пробелы: <code>1 2 3 4 5</code>",
                                    reply_markup=kb([CANCEL]))
    try:
        result = await mgr.login_code(message.from_user.id, code)
    except te.PhoneCodeInvalidError:
        return await message.answer("❌ Неверный код, попробуй ещё раз.", reply_markup=kb([CANCEL]))
    except te.PhoneCodeExpiredError:
        await state.clear()
        await mgr.login_cancel(message.from_user.id)
        return await message.answer("⌛ Код истёк (или Telegram его аннулировал). Начни вход заново.",
                                    reply_markup=kb([btn("📱 Заново", AccCb(a="phone")), CANCEL]))
    except Exception as e:
        await state.clear()
        await mgr.login_cancel(message.from_user.id)
        return await message.answer(f"❌ Не удалось войти: {esc(classify(e).reason)}", reply_markup=kb([CANCEL]))
    if result == "password":
        await state.set_state(St.acc_password)
        return await message.answer("🔐 На аккаунте стоит облачный пароль. Пришли его — сообщение сразу удалю.",
                                    reply_markup=kb([CANCEL]))
    await state.clear()
    await _done(message, db, mgr, cfg, result)


@router.message(St.acc_password, TEXT_INPUT)
async def on_password(message: Message, state: FSMContext, db: DB, mgr: AccountManager, cfg: Config):
    password = message.text
    with suppress(Exception):
        await message.delete()
    if not mgr.login_pending(message.from_user.id):
        await state.clear()
        return await message.answer("Вход сброшен, начни заново.", reply_markup=kb([CANCEL]))
    try:
        acc = await mgr.login_password(message.from_user.id, password)
    except te.PasswordHashInvalidError:
        return await message.answer("❌ Неверный пароль, попробуй ещё раз.", reply_markup=kb([CANCEL]))
    except Exception as e:
        await state.clear()
        await mgr.login_cancel(message.from_user.id)
        return await message.answer(f"❌ Не удалось войти: {esc(classify(e).reason)}", reply_markup=kb([CANCEL]))
    await state.clear()
    await _done(message, db, mgr, cfg, acc)


# ================= строка сессии =================
@router.callback_query(AccCb.filter(F.a == "session"))
async def cb_session(call: CallbackQuery, state: FSMContext):
    await state.set_state(St.acc_session)
    await render(call, "🔑 Пришли строку сессии Telethon (StringSession). Сообщение сразу удалю.", kb([CANCEL]))


@router.message(St.acc_session, TEXT_INPUT)
async def on_session(message: Message, state: FSMContext, db: DB, mgr: AccountManager, cfg: Config):
    session = message.text.strip()
    with suppress(Exception):
        await message.delete()
    await state.clear()
    try:
        acc = await mgr.add_session(session)
    except Exception as e:
        return await message.answer(f"❌ Сессия не подошла: {esc(classify(e).reason if not isinstance(e, ValueError) else e)}",
                                    reply_markup=kb([CANCEL]))
    await _done(message, db, mgr, cfg, acc)


async def _done(message: Message, db: DB, mgr: AccountManager, cfg: Config, acc) -> None:
    acc = await db.account(acc["id"])
    role = "он основной и уже рассылает" if acc["status"] == "active" else "он в резерве"
    await message.answer(f"✅ Аккаунт {esc(acc_label(acc))} добавлен — {role}.")
    await render(message, *await account_view(db, mgr, cfg, acc["id"]))
