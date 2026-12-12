"""Группы: добавление по ссылкам, импорт, карточка группы."""
from __future__ import annotations

import asyncio
import random

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from .. import links
from ..accounts import STATUS_TEXT, AccountManager, JoinError, NoAccount, acc_label
from ..config import Config
from ..db import DB, now
from ..errors import Kind, classify
from ..sender import Sender
from .ui import HOME, GroupCb, Nav, SlotGroupCb, St, btn, esc, fmt_ts, grid, kb, pager, render, short

router = Router()
router.message.filter(F.chat.type == "private")

TEXT_INPUT = F.text & ~F.text.startswith("/")
PAGE = 12

MEMBER = {
    "joined": "✅ в группе", "pending": "⏳ ждет одобрения", "failed": "❌ не смог вступить",
    "kicked": "🚫 выгнали", "left": "↩️ не в группе",
}


def group_icon(g) -> str:
    if not g["enabled"]:
        return "⏸"
    if g["status"] == "pending":
        return "⏳"
    if g["status"] == "error":
        return "⚠️"
    return "🟢"


async def groups_view(db: DB, page: int = 0):
    groups = await db.groups()
    pages = max(1, (len(groups) + PAGE - 1) // PAGE)
    page = max(0, min(page, pages - 1))
    lines = [f"👥 <b>Группы: {len(groups)}</b>", "",
             "🟢 работает    ⚠️ ошибка", "⏸ выключена    ⏳ ждет одобрения"]
    if not groups:
        lines += ["", "Групп пока нет. Нажми Добавить и пришли ссылки.",
                  "Или нажми Из аккаунта, чтобы взять группы, где аккаунт уже состоит."]
    items = [btn(f"{group_icon(g)} {short(g['title'] or g['link'], 16)}", GroupCb(a="view", id=g["id"], p=page))
             for g in groups[page * PAGE:(page + 1) * PAGE]]
    rows = grid(items)
    rows.append(pager(len(groups), page, PAGE, lambda p: GroupCb(a="list", p=p)))
    rows.append([btn("➕ Добавить", GroupCb(a="add")), btn("📥 Из аккаунта", GroupCb(a="import"))])
    rows.append([HOME])
    return "\n".join(lines), kb(*rows)


@router.callback_query(Nav.filter(F.to == "groups"))
async def cb_groups(call: CallbackQuery, db: DB):
    await render(call, *await groups_view(db))


@router.callback_query(GroupCb.filter(F.a == "list"))
async def cb_list(call: CallbackQuery, callback_data: GroupCb, db: DB):
    await render(call, *await groups_view(db, callback_data.p))


# ================= карточка =================
async def group_view(db: DB, mgr: AccountManager, cfg: Config, gid: int, page: int = 0):
    g = await db.group(gid)
    if not g:
        return "Группа не найдена.", kb([btn("⬅️ Назад", Nav(to="groups"))])
    lines = [f"👥 <b>{esc(g['title'] or g['link'])}</b>", ""]
    if not g["enabled"]:
        lines.append("Статус: ⏸ выключена")
    elif g["status"] == "pending":
        lines.append("Статус: ⏳ ждем, когда одобрят заявку на вступление")
    elif g["status"] == "error":
        lines.append(f"Статус: ⚠️ {esc(g['last_error'])}")
        if g["pause_until"] > now():
            lines.append(f"Попробую снова: {fmt_ts(g['pause_until'], cfg.tz)}")
    else:
        lines.append("Статус: 🟢 работает")
        if g["pause_until"] > now():
            lines.append(f"🐢 В группе медленный режим, жду до {fmt_ts(g['pause_until'], cfg.tz)}")
    slots = await db.slots_of_group(gid)
    lines.append("📢 Слоты: " + (", ".join(esc(s["name"]) for s in slots) if slots else "нет"))
    lines.append(f"📨 Последняя отправка: {fmt_ts(g['last_sent_at'], cfg.tz)}")

    members = {m["account_id"]: m for m in await db.group_memberships(gid)}
    accs = [a for a in await db.accounts() if a["status"] in ("active", "reserve")]
    outside = [a for a in accs if not (members.get(a["id"]) and members[a["id"]]["status"] == "joined")]
    if g["link"]:
        link_line = f"🔗 Ссылка: {esc(g['link'])}"
    elif not outside:
        link_line = "🔗 Ссылка не нужна, все аккаунты уже в группе"
    else:
        names = ", ".join(esc(acc_label(a)) for a in outside)
        link_line = (f"🔗 Ссылки нет. Не в группе: {names}. Добавь их в группу вручную, "
                     "бот сам это увидит. Или нажми Ссылка и пришли приглашение.")
    lines.insert(-2, link_line)
    if accs:
        lines += ["", "👤 Аккаунты в этой группе:"]
        for a in accs:
            m = members.get(a["id"])
            st = MEMBER.get(m["status"], m["status"]) if m else "▫️ еще не вступал"
            if m and m["status"] == "failed" and m["note"]:
                st += f": {esc(m['note'])}"
            lines.append(f"{STATUS_TEXT[a['status']][:1]} {esc(acc_label(a))}: {st}")

    has_error = g["status"] == "error" or g["pause_until"] > now()
    buttons = [btn("⏸ Выключить" if g["enabled"] else "▶️ Включить", GroupCb(a="toggle", id=gid, p=page))]
    if has_error:
        buttons.append(btn("🔄 Попробовать снова", GroupCb(a="reset", id=gid, p=page)))
    buttons += [btn("📢 Слоты", GroupCb(a="slots", id=gid, p=page)),
                btn("🔗 Ссылка", GroupCb(a="link", id=gid, p=page)),
                btn("🗑 Удалить", GroupCb(a="del", id=gid, p=page)),
                btn("⬅️ Назад", GroupCb(a="list", p=page))]
    return "\n".join(lines), kb(*grid(buttons))


@router.callback_query(GroupCb.filter(F.a == "view"))
async def cb_view(call: CallbackQuery, callback_data: GroupCb, db: DB, mgr: AccountManager, cfg: Config):
    await render(call, *await group_view(db, mgr, cfg, callback_data.id, callback_data.p))


@router.callback_query(GroupCb.filter(F.a == "toggle"))
async def cb_toggle(call: CallbackQuery, callback_data: GroupCb, db: DB, mgr: AccountManager, cfg: Config,
                    sender: Sender):
    g = await db.group(callback_data.id)
    if g:
        await db.set_group_enabled(g["id"], not g["enabled"])
        sender.poke()
    await render(call, *await group_view(db, mgr, cfg, callback_data.id, callback_data.p))


@router.callback_query(GroupCb.filter(F.a == "reset"))
async def cb_reset(call: CallbackQuery, callback_data: GroupCb, db: DB, mgr: AccountManager, cfg: Config,
                   sender: Sender):
    await db.clear_group_error(callback_data.id)
    await db.run("UPDATE groups SET pause_until=0 WHERE id=?", callback_data.id)
    await db.run("UPDATE memberships SET status='left' WHERE group_id=? AND status IN ('failed','kicked')",
                 callback_data.id)
    sender.poke()
    await call.answer("Хорошо, попробую снова")
    await render(call, *await group_view(db, mgr, cfg, callback_data.id, callback_data.p))


@router.callback_query(GroupCb.filter(F.a == "slots"))
async def cb_group_slots(call: CallbackQuery, callback_data: GroupCb, db: DB):
    gid = callback_data.id
    g = await db.group(gid)
    in_slots = {s["id"] for s in await db.slots_of_group(gid)}
    slots = await db.slots()
    items = [btn(f"{'✅' if s['id'] in in_slots else '▫️'} {short(s['name'], 16)}", GroupCb(a="st", id=gid, p=s["id"]))
             for s in slots]
    rows = grid(items)
    if not slots:
        rows.append([btn("📢 Создать слот", Nav(to="slots"))])
    rows.append([btn("⬅️ Назад", GroupCb(a="view", id=gid))])
    await render(call, f"📢 В каких слотах отправлять в группу {esc(g['title'])}?\n\n✅ отправлять    ▫️ нет",
                 kb(*rows))


@router.callback_query(GroupCb.filter(F.a == "st"))
async def cb_group_slot_toggle(call: CallbackQuery, callback_data: GroupCb, db: DB, sender: Sender):
    gid, sid = callback_data.id, callback_data.p
    on = sid not in {s["id"] for s in await db.slots_of_group(gid)}
    await db.set_slot_group(sid, gid, on)
    sender.poke()
    await cb_group_slots(call, GroupCb(a="slots", id=gid), db)


@router.callback_query(GroupCb.filter(F.a == "link"))
async def cb_link(call: CallbackQuery, callback_data: GroupCb, state: FSMContext):
    await state.set_state(St.group_link)
    await state.update_data(group_id=callback_data.id)
    await render(call, "🔗 Пришли ссылку на группу.\nПриглашение: <code>https://t.me/+AbCd123</code>\n"
                       "Или юзернейм: <code>@groupname</code>\n\nПо ней будут вступать запасные аккаунты.",
                 kb([btn("⬅️ Назад", GroupCb(a="view", id=callback_data.id))]))


@router.message(St.group_link, TEXT_INPUT)
async def on_link(message: Message, state: FSMContext, db: DB, mgr: AccountManager, cfg: Config):
    gid = (await state.get_data())["group_id"]
    link = links.parse(message.text)
    if not link or link.kind == "id":
        return await message.answer("Не похоже на ссылку. Пример: <code>https://t.me/+AbCd123</code>")
    await state.clear()
    await db.set_group_link(gid, link.normalized)
    await db.run("UPDATE memberships SET status='left' WHERE group_id=? AND status='failed'", gid)
    await render(message, *await group_view(db, mgr, cfg, gid))


@router.callback_query(GroupCb.filter(F.a == "del"))
async def cb_del(call: CallbackQuery, callback_data: GroupCb, db: DB):
    g = await db.group(callback_data.id)
    if not g:
        return await call.answer("Группа не найдена")
    await render(call, f"🗑 Убрать группу {esc(g['title'])} из рассылки?\nАккаунты из самой группы не выйдут.",
                 kb([btn("✅ Да, убрать", GroupCb(a="delok", id=g["id"], p=callback_data.p)),
                     btn("✖️ Нет", GroupCb(a="view", id=g["id"], p=callback_data.p))]))


@router.callback_query(GroupCb.filter(F.a == "delok"))
async def cb_delok(call: CallbackQuery, callback_data: GroupCb, db: DB):
    await db.delete_group(callback_data.id)
    await call.answer("Группа убрана")
    await render(call, *await groups_view(db, callback_data.p))


# ================= добавление =================
@router.callback_query(GroupCb.filter(F.a == "add"))
async def cb_add(call: CallbackQuery, callback_data: GroupCb, state: FSMContext, mgr: AccountManager):
    """id = слот, в который вернуться после добавления (0, если пришли из раздела Группы)."""
    if not mgr.active():
        return await call.answer("Сначала добавь аккаунт в разделе Аккаунты", show_alert=True)
    await state.set_state(St.group_add)
    await state.update_data(return_slot=callback_data.id, wizard=callback_data.w)
    back = (SlotGroupCb(a="page", s=callback_data.id, w=callback_data.w) if callback_data.id
            else Nav(to="groups"))
    await render(call,
                 "➕ <b>Добавить группы</b>\n\nПришли ссылки на группы. Можно сразу много, каждую с новой строки:\n"
                 "<code>https://t.me/+AbCd123</code>\n<code>https://t.me/groupname</code>\n<code>@groupname</code>\n\n"
                 "Аккаунт вступит в каждую группу с паузой, чтобы Telegram не ругался.",
                 kb([btn("⬅️ Назад", back)]))


@router.message(St.group_add, TEXT_INPUT)
async def on_add(message: Message, state: FSMContext, db: DB, mgr: AccountManager, sender: Sender):
    data = await state.get_data()
    await state.clear()
    raw = [x.strip() for x in message.text.replace(",", "\n").split() if x.strip()]
    if not raw:
        return
    progress = await message.answer(f"⏳ Вступаю в группы: 0 из {len(raw)}")
    results = []
    for i, item in enumerate(raw):
        try:
            _, title, status = await mgr.add_group(item)
            results.append(f"✅ {esc(title)}" if status == "joined" else f"⏳ {esc(title)}: заявка отправлена")
        except NoAccount:
            results.append(f"❌ {esc(item)}: нет рабочего аккаунта")
            break
        except JoinError as e:
            results.append(f"❌ {esc(item)}: {e.reason}")
        except Exception as e:
            v = classify(e)
            if v.kind == Kind.FLOOD:
                results.append(f"⏳ Telegram попросил подождать {v.seconds // 60 + 1} мин. Эти группы не добавлены, "
                               "пришли их позже:\n" + "\n".join(esc(x) for x in raw[i:]))
                break
            if v.account_lost:
                await mgr.report_lost(mgr.active_id, v)
                results.append(f"❌ Аккаунт выбыл: {v.reason}")
                break
            results.append(f"❌ {esc(item)}: {esc(v.reason)}")
        if i < len(raw) - 1:
            try:
                await progress.edit_text(f"⏳ Вступаю в группы: {i + 1} из {len(raw)}")
            except Exception:
                pass
            await asyncio.sleep(random.uniform(8, 15))
    sender.poke()
    sid, w = data.get("return_slot", 0), data.get("wizard", 0)
    if sid:
        markup = kb([btn("➡️ Выбрать группы для слота", SlotGroupCb(a="page", s=sid, w=w))])
    else:
        markup = kb([btn("👥 К группам", Nav(to="groups")), HOME])
    await progress.edit_text(("<b>Готово</b>\n\n" + "\n".join(results))[:4000], reply_markup=markup)


@router.callback_query(GroupCb.filter(F.a == "import"))
async def cb_import(call: CallbackQuery, db: DB, mgr: AccountManager):
    act = mgr.active()
    if not act:
        return await call.answer("Сначала добавь аккаунт", show_alert=True)
    acc = await db.account(act[0])
    await render(call, f"📥 Добавить все группы, где уже состоит {esc(acc_label(acc))}?",
                 kb([btn("✅ Да", GroupCb(a="importok")), btn("✖️ Нет", Nav(to="groups"))]))


@router.callback_query(GroupCb.filter(F.a == "importok"))
async def cb_importok(call: CallbackQuery, db: DB, mgr: AccountManager):
    await call.answer("Добавляю")
    try:
        added, no_link = await mgr.import_dialog_groups()
    except NoAccount:
        return await render(call, "Нет рабочего аккаунта.", kb([HOME]))
    text = f"✅ Добавлено групп: {added}"
    if no_link:
        text += (f"\n\nУ {no_link} из них нет ссылки. Если запасные аккаунты уже состоят в этих группах, "
                 "все в порядке, бот сам это видит. Если нет, добавь их туда вручную или пришли ссылку "
                 "в карточке группы.")
    text += "\n\nТеперь отметь группы в нужном слоте."
    await render(call, text, kb([btn("📢 К слотам", Nav(to="slots")), btn("👥 К группам", Nav(to="groups"))]))
