"""Настройки антифлуда, админы и подсказка с ID канала-хранилища."""
from __future__ import annotations

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, ChatMemberUpdated, Message, MessageOriginUser

from ..config import Config
from ..db import DB
from ..sender import Sender
from .ui import HOME, AdmCb, Nav, SetCb, St, btn, esc, kb, parse_range, render

router = Router()
router.message.filter(F.chat.type == "private")
chat_router = Router()

TEXT_INPUT = F.text & ~F.text.startswith("/")

# ключ → (подпись, тип, мин, макс, подсказка)
FIELDS = {
    "send_delay": ("⏱ Пауза между отправками", "range", 3, 3600,
                   "секунды «от-до», каждый раз берётся случайное число. Пример: <code>20-45</code>"),
    "group_gap": ("🔂 В одну группу не чаще, чем раз в", "int", 0, 86400,
                  "секунды. Важно, если группа стоит в нескольких слотах. Пример: <code>90</code>"),
    "join_delay": ("🚪 Пауза между вступлениями", "range", 30, 86400,
                   "секунды «от-до». Пример: <code>120-300</code>"),
    "joins_per_day": ("📈 Вступлений в сутки на аккаунт", "int", 1, 200,
                      "Telegram не любит массовые вступления, держи 10–20. Пример: <code>15</code>"),
    "error_pause_hours": ("⏸ Пауза группы после ошибки, ч", "int", 1, 168, "часы. Пример: <code>6</code>"),
}
TOGGLES = {
    "prejoin_reserves": "🛟 Резервы заранее вступают в группы",
    "notify_errors": "🔔 Уведомления об ошибках групп",
}


async def settings_view(db: DB):
    s = await db.settings()
    lines = ["<b>⚙️ Настройки</b>", ""]
    lines.append(f"{FIELDS['send_delay'][0]}: <b>{s['send_delay_min']}–{s['send_delay_max']} с</b>")
    lines.append(f"{FIELDS['group_gap'][0]}: <b>{s['group_gap']} с</b>")
    lines.append(f"{FIELDS['join_delay'][0]}: <b>{s['join_delay_min']}–{s['join_delay_max']} с</b>")
    lines.append(f"{FIELDS['joins_per_day'][0]}: <b>{s['joins_per_day']}</b>")
    lines.append(f"{FIELDS['error_pause_hours'][0]}: <b>{s['error_pause_hours']}</b>")
    for k, label in TOGGLES.items():
        lines.append(f"{label}: <b>{'вкл' if s[k] == '1' else 'выкл'}</b>")
    rows = [[btn(FIELDS[k][0], SetCb(k=k))] for k in FIELDS]
    rows += [[btn(f"{'✅' if s[k] == '1' else '▫️'} {label}", SetCb(k=k))] for k, label in TOGGLES.items()]
    rows.append([HOME])
    return "\n".join(lines), kb(*rows)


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
    label, _, _, _, hint = FIELDS[k]
    await state.set_state(St.setting)
    await state.update_data(key=k)
    await render(call, f"{label}\n\nПришли новое значение — {hint}", kb([btn("✖️ Отмена", Nav(to="settings"))]))


@router.message(St.setting, TEXT_INPUT)
async def on_setting(message: Message, state: FSMContext, db: DB, sender: Sender):
    k = (await state.get_data())["key"]
    label, typ, lo, hi, hint = FIELDS[k]
    if typ == "range":
        r = parse_range(message.text)
        if not r or r[0] < lo or r[1] > hi:
            return await message.answer(f"Нужно {hint} (от {lo} до {hi}).",
                                        reply_markup=kb([btn("✖️ Отмена", Nav(to="settings"))]))
        await db.set_setting(f"{k}_min", r[0])
        await db.set_setting(f"{k}_max", r[1])
    else:
        t = message.text.strip()
        if not t.isdigit() or not lo <= int(t) <= hi:
            return await message.answer(f"Нужно число от {lo} до {hi}.",
                                        reply_markup=kb([btn("✖️ Отмена", Nav(to="settings"))]))
        await db.set_setting(k, int(t))
    await state.clear()
    sender.poke()
    await render(message, *await settings_view(db))


# ================= админы =================
async def admins_view(db: DB, cfg: Config, uid: int):
    owner = uid in cfg.owner_ids
    lines = ["<b>👮 Админы</b>", "", "👑 Владельцы (из .env): " + ", ".join(f"<code>{x}</code>" for x in cfg.owner_ids)]
    admins = await db.admins()
    for a in admins:
        lines.append(f"• {esc(a['name'] or '')} <code>{a['user_id']}</code>")
    if not admins:
        lines.append("Других админов нет.")
    if owner:
        lines += ["", "Админ может всё, кроме управления админами."]
    rows = []
    if owner:
        rows += [[btn(f"❌ {a['name'] or a['user_id']}", AdmCb(a="del", id=a["user_id"]))] for a in admins]
        rows.append([btn("➕ Добавить админа", AdmCb(a="add"))])
    rows.append([HOME])
    return "\n".join(lines), kb(*rows)


@router.callback_query(Nav.filter(F.to == "admins"))
async def cb_admins(call: CallbackQuery, db: DB, cfg: Config):
    await render(call, *await admins_view(db, cfg, call.from_user.id))


@router.callback_query(AdmCb.filter(F.a == "del"))
async def cb_admin_del(call: CallbackQuery, callback_data: AdmCb, db: DB, cfg: Config):
    if call.from_user.id not in cfg.owner_ids:
        return await call.answer("Только владелец", show_alert=True)
    await db.remove_admin(callback_data.id)
    await call.answer("Админ удалён")
    await render(call, *await admins_view(db, cfg, call.from_user.id))


@router.callback_query(AdmCb.filter(F.a == "add"))
async def cb_admin_add(call: CallbackQuery, state: FSMContext, cfg: Config):
    if call.from_user.id not in cfg.owner_ids:
        return await call.answer("Только владелец", show_alert=True)
    await state.set_state(St.admin_add)
    await render(call, "➕ Перешли сюда любое сообщение от человека или пришли его числовой ID.\n"
                       "Потом пусть он сам нажмёт /start в этом боте.",
                 kb([btn("✖️ Отмена", Nav(to="admins"))]))


@router.message(St.admin_add)
async def on_admin_add(message: Message, state: FSMContext, db: DB, cfg: Config):
    uid, name = None, ""
    o = message.forward_origin
    if isinstance(o, MessageOriginUser):
        uid, name = o.sender_user.id, o.sender_user.full_name
    elif message.text and message.text.strip().isdigit():
        uid = int(message.text.strip())
    if not uid:
        return await message.answer("У человека скрыта пересылка — пришли его числовой ID "
                                    "(он увидит его, если напишет этому боту).",
                                    reply_markup=kb([btn("✖️ Отмена", Nav(to="admins"))]))
    await state.clear()
    await db.add_admin(uid, name)
    await message.answer(f"✅ Админ добавлен: {esc(name)} <code>{uid}</code>")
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
            f"📦 Меня сделали админом в «{esc(event.chat.title)}».\n"
            f"ID: <code>{event.chat.id}</code>\n\n"
            "Если это канал-хранилище для постов, впиши ID в .env как <code>STORAGE_CHAT_ID</code> и перезапусти бота.")
    except Exception:
        pass
