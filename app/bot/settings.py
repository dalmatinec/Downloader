"""Настройки антифлуда, админы и подсказка с ID канала хранилища."""
from __future__ import annotations

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, ChatMemberUpdated, Message, MessageOriginUser

from ..config import Config
from ..db import DB
from ..sender import Sender
from .ui import HOME, AdmCb, Nav, SetCb, St, btn, esc, grid, kb, parse_range, render

router = Router()
router.message.filter(F.chat.type == "private")
chat_router = Router()

TEXT_INPUT = F.text & ~F.text.startswith("/")
BACK = btn("⬅️ Назад", Nav(to="settings"))

# ключ: (кнопка, тип, мин, макс, объяснение, пример)
FIELDS = {
    "send_delay": ("⏱ Пауза отправки", "range", 3, 3600,
                   "Сколько секунд ждать между отправками. Бот каждый раз берет случайное число от и до.", "20-45"),
    "group_gap": ("🔂 Пауза группы", "int", 0, 86400,
                  "Не отправлять в одну группу чаще, чем раз в столько секунд. "
                  "Нужно, если группа стоит в нескольких слотах.", "90"),
    "join_delay": ("🚪 Пауза вступления", "range", 30, 86400,
                   "Сколько секунд ждать между вступлениями в группы. От и до.", "120-300"),
    "joins_per_day": ("📈 Вступлений в сутки", "int", 1, 200,
                      "Сколько групп один аккаунт может вступить за сутки. Лучше 10 или 20, не больше.", "15"),
    "error_pause_hours": ("⏸ Пауза после ошибки", "int", 1, 168,
                          "Если в группу не получилось отправить, через сколько часов попробовать снова.", "6"),
}
TOGGLES = {
    "prejoin_reserves": "🛟 Запасные вступают заранее",
    "notify_errors": "🔔 Уведомления об ошибках",
}


async def settings_view(db: DB):
    s = await db.settings()
    onoff = {k: "вкл" if s[k] == "1" else "выкл" for k in TOGGLES}
    lines = ["⚙️ <b>Настройки</b>", "",
             f"⏱ Пауза между отправками: <b>{s['send_delay_min']}-{s['send_delay_max']} сек</b>",
             f"🔂 Одна группа не чаще чем раз в: <b>{s['group_gap']} сек</b>",
             f"🚪 Пауза между вступлениями: <b>{s['join_delay_min']}-{s['join_delay_max']} сек</b>",
             f"📈 Вступлений в сутки на аккаунт: <b>{s['joins_per_day']}</b>",
             f"⏸ Повтор после ошибки через: <b>{s['error_pause_hours']} ч</b>",
             f"🛟 Запасные вступают в группы заранее: <b>{onoff['prejoin_reserves']}</b>",
             f"🔔 Уведомления об ошибках групп: <b>{onoff['notify_errors']}</b>",
             "", "Если не уверен, оставь как есть. Эти значения защищают аккаунты от блокировки."]
    items = [btn(v[0], SetCb(k=k)) for k, v in FIELDS.items()]
    items += [btn(f"{label}: {onoff[k]}", SetCb(k=k)) for k, label in TOGGLES.items()]
    items += [btn("👮 Админы", Nav(to="admins")), HOME]
    return "\n".join(lines), kb(*grid(items))


@router.callback_query(Nav.filter(F.to == "settings"))
async def cb_settings(call: CallbackQuery, db: DB):
    await render(call, *await settings_view(db))


@router.callback_query(SetCb.filter())
async def cb_setting(call: CallbackQuery, callback_data: SetCb, state: FSMContext, db: DB, sender: Sender):
    k = callback_data.k
    if k in TOGGLES:
        await db.set_setting(k, "0" if await db.setting(k) == "1" else "1")
        sender.poke()
        return await render(call, *await settings_view(db))
    if k not in FIELDS:
        return await call.answer()
    label, _, _, _, about, example = FIELDS[k]
    await state.set_state(St.setting)
    await state.update_data(key=k)
    await render(call, f"<b>{label}</b>\n\n{about}\n\nПришли новое значение. Например: <code>{example}</code>",
                 kb([BACK]))


@router.message(St.setting, TEXT_INPUT)
async def on_setting(message: Message, state: FSMContext, db: DB, sender: Sender):
    k = (await state.get_data())["key"]
    _, typ, lo, hi, _, example = FIELDS[k]
    if typ == "range":
        r = parse_range(message.text)
        if not r or r[0] < lo or r[1] > hi:
            return await message.answer(f"Нужно два числа от {lo} до {hi}. Например: <code>{example}</code>",
                                        reply_markup=kb([BACK]))
        await db.set_setting(f"{k}_min", r[0])
        await db.set_setting(f"{k}_max", r[1])
    else:
        t = message.text.strip()
        if not t.isdigit() or not lo <= int(t) <= hi:
            return await message.answer(f"Нужно число от {lo} до {hi}. Например: <code>{example}</code>",
                                        reply_markup=kb([BACK]))
        await db.set_setting(k, int(t))
    await state.clear()
    sender.poke()
    await message.answer("✅ Сохранено")
    await render(message, *await settings_view(db))


# ================= админы =================
async def admins_view(db: DB, cfg: Config, uid: int):
    owner = uid in cfg.owner_ids
    admins = await db.admins()
    lines = ["👮 <b>Админы</b>", "",
             "👑 Владелец: " + ", ".join(f"<code>{x}</code>" for x in cfg.owner_ids)]
    for a in admins:
        lines.append(f"👤 {esc(a['name'] or 'без имени')}, ID <code>{a['user_id']}</code>")
    if not admins:
        lines.append("Других админов нет.")
    lines += ["", "Админ может все, кроме добавления и удаления админов."]
    items = []
    if owner:
        items = [btn(f"❌ {a['name'] or a['user_id']}", AdmCb(a="del", id=a["user_id"])) for a in admins]
        items.append(btn("➕ Добавить админа", AdmCb(a="add")))
        lines.append("Нажми на админа с ❌, чтобы убрать его.")
    items.append(BACK)
    return "\n".join(lines), kb(*grid(items))


@router.callback_query(Nav.filter(F.to == "admins"))
async def cb_admins(call: CallbackQuery, db: DB, cfg: Config):
    await render(call, *await admins_view(db, cfg, call.from_user.id))


@router.callback_query(AdmCb.filter(F.a == "del"))
async def cb_admin_del(call: CallbackQuery, callback_data: AdmCb, db: DB, cfg: Config):
    if call.from_user.id not in cfg.owner_ids:
        return await call.answer("Это может только владелец", show_alert=True)
    await db.remove_admin(callback_data.id)
    await call.answer("Админ убран")
    await render(call, *await admins_view(db, cfg, call.from_user.id))


@router.callback_query(AdmCb.filter(F.a == "add"))
async def cb_admin_add(call: CallbackQuery, state: FSMContext, cfg: Config):
    if call.from_user.id not in cfg.owner_ids:
        return await call.answer("Это может только владелец", show_alert=True)
    await state.set_state(St.admin_add)
    await render(call, "➕ Перешли сюда любое сообщение от этого человека или пришли его ID цифрами.\n\n"
                       "Потом пусть он сам откроет этого бота и нажмет /start.",
                 kb([btn("⬅️ Назад", Nav(to="admins"))]))


@router.message(St.admin_add)
async def on_admin_add(message: Message, state: FSMContext, db: DB, cfg: Config):
    uid, name = None, ""
    o = message.forward_origin
    if isinstance(o, MessageOriginUser):
        uid, name = o.sender_user.id, o.sender_user.full_name
    elif message.text and message.text.strip().isdigit():
        uid = int(message.text.strip())
    if not uid:
        return await message.answer("У человека закрыта пересылка, поэтому ID не видно. Пусть он напишет этому боту, "
                                    "бот покажет ему ID. Пришли этот ID сюда.",
                                    reply_markup=kb([btn("⬅️ Назад", Nav(to="admins"))]))
    await state.clear()
    await db.add_admin(uid, name)
    await message.answer(f"✅ Админ добавлен: {esc(name)} {uid}")
    await render(message, *await admins_view(db, cfg, message.from_user.id))


# ================= бота добавили в канал =================
@chat_router.my_chat_member()
async def on_my_chat_member(event: ChatMemberUpdated, bot: Bot, db: DB, cfg: Config):
    if event.chat.type not in ("channel", "supergroup", "group"):
        return
    if event.new_chat_member.status != "administrator":
        return
    who = event.from_user.id if event.from_user else 0
    if who not in cfg.owner_ids and not await db.is_admin(who):
        return
    if event.chat.id == cfg.storage_chat_id:
        return
    try:
        await bot.send_message(
            who,
            f"📦 Меня сделали админом в {esc(event.chat.title)}.\n"
            f"ID: <code>{event.chat.id}</code>\n\n"
            "Если это канал для хранения постов, впиши этот ID в файл .env в строку STORAGE_CHAT_ID "
            "и перезапусти бота.")
    except Exception:
        pass
