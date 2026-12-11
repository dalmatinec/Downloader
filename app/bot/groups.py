"""Группы: добавление по ссылкам, импорт, карточка, ошибки."""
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
from .ui import HOME, GroupCb, Nav, St, btn, esc, fmt_ts, kb, pager, render, short

router = Router()
router.message.filter(F.chat.type == "private")

TEXT_INPUT = F.text & ~F.text.startswith("/")
PAGE = 10

# id групп, добавленных последними, — чтобы одной кнопкой закинуть их в слот
_recent: dict[int, list[int]] = {}

MEMBER = {
    "joined": "✅ в группе", "pending": "⏳ заявка", "failed": "❌", "kicked": "🚫 выгнали", "left": "↩️ не в группе",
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
    lines = [f"<b>👥 Группы</b> — {len(groups)}",
             "🟢 работает · ⚠️ ошибка · ⏸ выключена · ⏳ ждёт одобрения"]
    if not groups:
        lines += ["", "Групп нет. Добавь по ссылкам или импортируй те, где уже состоит аккаунт."]
    rows = [[btn(f"{group_icon(g)} {short(g['title'] or g['link'], 36)}", GroupCb(a="view", id=g["id"], p=page))]
            for g in groups[page * PAGE:(page + 1) * PAGE]]
    rows.append(pager(len(groups), page, PAGE, lambda p: GroupCb(a="list", p=p)))
    rows.append([btn("➕ Добавить", GroupCb(a="add")), btn("📥 Импорт из аккаунта", GroupCb(a="import"))])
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
        return "Группа не найдена.", kb([btn("« Группы", Nav(to="groups"))])
    lines = [f"👥 <b>{esc(g['title'] or g['link'])}</b>", ""]
    if g["chat_id"]:
        lines.append(f"🆔 <code>{g['chat_id']}</code>")
    lines.append(f"🔗 {esc(g['link'])}" if g["link"] else "🔗 нет ссылки — резервные аккаунты не смогут вступить сами")
    if not g["enabled"]:
        lines.append("Статус: ⏸ выключена")
    elif g["status"] == "pending":
        lines.append("Статус: ⏳ ждём одобрения заявки")
    elif g["status"] == "error":
        lines.append(f"Статус: ⚠️ {esc(g['last_error'])}")
        if g["pause_until"] > now():
            lines.append(f"Пауза до {fmt_ts(g['pause_until'], cfg.tz)}, потом попробую снова")
    else:
        lines.append("Статус: 🟢 ок")
        if g["pause_until"] > now():
            lines.append(f"🐢 Медленный режим до {fmt_ts(g['pause_until'], cfg.tz)}")
    slots = await db.slots_of_group(gid)
    lines.append("🧩 Слоты: " + (", ".join(esc(s["name"]) for s in slots) if slots else "— (не добавлена ни в один)"))
    lines.append(f"📨 Последняя отправка: {fmt_ts(g['last_sent_at'], cfg.tz)}")

    members = {m["account_id"]: m for m in await db.group_memberships(gid)}
    accs = [a for a in await db.accounts() if a["status"] in ("active", "reserve")]
    if accs:
        lines += ["", "👤 Аккаунты:"]
        for a in accs:
            m = members.get(a["id"])
            st = MEMBER.get(m["status"], m["status"]) if m else "▫️ ещё не вступал"
            if m and m["status"] == "failed" and m["note"]:
                st += f" {esc(m['note'])}"
            lines.append(f"{STATUS_TEXT[a['status']][:1]} {esc(acc_label(a))} — {st}")

    rows = [[btn("⏸ Выключить" if g["enabled"] else "▶️ Включить", GroupCb(a="toggle", id=gid, p=page))]]
    if g["status"] == "error" or g["pause_until"] > now():
        rows[0].append(btn("🔄 Сбросить ошибку", GroupCb(a="reset", id=gid, p=page)))
    rows.append([btn("🧩 Слоты", GroupCb(a="slots", id=gid, p=page)),
                 btn("🔗 Ссылка", GroupCb(a="link", id=gid, p=page))])
    rows.append([btn("🗑 Удалить", GroupCb(a="del", id=gid, p=page))])
    rows.append([btn("« Группы", GroupCb(a="list", p=page))])
    return "\n".join(lines), kb(*rows)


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
    await db.run("UPDATE memberships SET status='left' WHERE group_id=? AND status IN ('failed','kicked')",
                 callback_data.id)
    sender.poke()
    await call.answer("Ошибка сброшена, попробую снова")
    await render(call, *await group_view(db, mgr, cfg, callback_data.id, callback_data.p))


@router.callback_query(GroupCb.filter(F.a == "slots"))
async def cb_group_slots(call: CallbackQuery, callback_data: GroupCb, db: DB):
    gid = callback_data.id
    g = await db.group(gid)
    in_slots = {s["id"] for s in await db.slots_of_group(gid)}
    slots = await db.slots()
    rows = [[btn(f"{'✅' if s['id'] in in_slots else '▫️'} {short(s['name'], 36)}",
                 GroupCb(a="st", id=gid, p=s["id"]))] for s in slots]
    if not slots:
        rows.append([btn("🧩 Создать слот", Nav(to="slots"))])
    rows.append([btn("« Группа", GroupCb(a="view", id=gid))])
    await render(call, f"🧩 В каких слотах рассылать в <b>{esc(g['title'])}</b>?", kb(*rows))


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
    await render(call, "🔗 Пришли ссылку на группу: приглашение <code>https://t.me/+…</code> "
                       "или публичную <code>@username</code>. По ней будут вступать резервные аккаунты.",
                 kb([btn("✖️ Отмена", GroupCb(a="view", id=callback_data.id))]))


@router.message(St.group_link, TEXT_INPUT)
async def on_link(message: Message, state: FSMContext, db: DB, mgr: AccountManager, cfg: Config):
    gid = (await state.get_data())["group_id"]
    link = links.parse(message.text)
    if not link or link.kind == "id":
        return await message.answer("Не похоже на ссылку. Пример: <code>https://t.me/+AbCdEf123</code>",
                                    reply_markup=kb([btn("✖️ Отмена", GroupCb(a="view", id=gid))]))
    await state.clear()
    await db.set_group_link(gid, link.normalized)
    await db.run("UPDATE memberships SET status='left' WHERE group_id=? AND status='failed'", gid)
    await render(message, *await group_view(db, mgr, cfg, gid))


@router.callback_query(GroupCb.filter(F.a == "del"))
async def cb_del(call: CallbackQuery, callback_data: GroupCb, db: DB):
    g = await db.group(callback_data.id)
    if not g:
        return await call.answer("Группа не найдена")
    await render(call, f"🗑 Убрать <b>{esc(g['title'])}</b> из рассылки?\nАккаунты из самой группы не выйдут.",
                 kb([btn("✅ Да", GroupCb(a="delok", id=g["id"], p=callback_data.p)),
                     btn("✖️ Нет", GroupCb(a="view", id=g["id"], p=callback_data.p))]))


@router.callback_query(GroupCb.filter(F.a == "delok"))
async def cb_delok(call: CallbackQuery, callback_data: GroupCb, db: DB):
    await db.delete_group(callback_data.id)
    await call.answer("Группа удалена")
    await render(call, *await groups_view(db, callback_data.p))


# ================= добавление =================
@router.callback_query(GroupCb.filter(F.a == "add"))
async def cb_add(call: CallbackQuery, state: FSMContext, mgr: AccountManager):
    if not mgr.active():
        return await call.answer("Сначала добавь аккаунт в разделе «Аккаунты»", show_alert=True)
    await state.set_state(St.group_add)
    await render(call,
                 "➕ <b>Пришли ссылки на группы</b> — можно сразу пачкой, каждую с новой строки:\n"
                 "<code>https://t.me/+AbCdEf123</code>\n<code>https://t.me/groupname</code>\n<code>@groupname</code>\n\n"
                 "Основной аккаунт вступит в каждую с паузой, чтобы не словить флуд.",
                 kb([btn("✖️ Отмена", Nav(to="groups"))]))


def _to_slot_rows(slots, uid: int):
    rows = [[btn(f"➕ В слот «{short(s['name'], 28)}»", GroupCb(a="toslot", id=s["id"]))] for s in slots[:6]]
    rows.append([btn("👥 К группам", Nav(to="groups")), HOME])
    return rows


@router.message(St.group_add, TEXT_INPUT)
async def on_add(message: Message, state: FSMContext, db: DB, mgr: AccountManager, sender: Sender):
    await state.clear()
    raw = [x.strip() for x in message.text.replace(",", "\n").split() if x.strip()]
    if not raw:
        return
    progress = await message.answer(f"⏳ Вступаю в группы: 0 из {len(raw)}…")
    results, added = [], []
    for i, item in enumerate(raw):
        try:
            gid, title, status = await mgr.add_group(item)
            added.append(gid)
            results.append(("✅ " if status == "joined" else "⏳ заявка отправлена: ") + esc(title))
        except NoAccount:
            results.append(f"❌ {esc(item)} — нет активного аккаунта")
            break
        except JoinError as e:
            results.append(f"❌ {esc(item)} — {e.reason}")
        except Exception as e:
            v = classify(e)
            if v.kind == Kind.FLOOD:
                rest = raw[i:]
                results.append(f"⏳ Telegram попросил подождать {v.seconds // 60 + 1} мин. Не добавлены:\n"
                               + "\n".join(esc(x) for x in rest))
                break
            if v.account_lost:
                await mgr.report_lost(mgr.active_id, v)
                results.append(f"❌ аккаунт выбыл: {v.reason}")
                break
            results.append(f"❌ {esc(item)} — {esc(v.reason)}")
        if i < len(raw) - 1:
            try:
                await progress.edit_text(f"⏳ Вступаю в группы: {i + 1} из {len(raw)}…")
            except Exception:
                pass
            await asyncio.sleep(random.uniform(8, 15))
    sender.poke()
    _recent[message.from_user.id] = added
    text = "<b>Готово</b>\n\n" + "\n".join(results)
    if added:
        text += "\n\nДобавить новые группы в слот?"
    await progress.edit_text(text[:4000], reply_markup=kb(*_to_slot_rows(await db.slots() if added else [],
                                                                          message.from_user.id)))


@router.callback_query(GroupCb.filter(F.a == "import"))
async def cb_import(call: CallbackQuery, db: DB, mgr: AccountManager):
    act = mgr.active()
    if not act:
        return await call.answer("Сначала добавь аккаунт", show_alert=True)
    acc = await db.account(act[0])
    await render(call, f"📥 Добавлю все группы, где уже состоит {esc(acc_label(acc))}. Продолжить?",
                 kb([btn("✅ Да", GroupCb(a="importok")), btn("✖️ Нет", Nav(to="groups"))]))


@router.callback_query(GroupCb.filter(F.a == "importok"))
async def cb_importok(call: CallbackQuery, db: DB, mgr: AccountManager):
    await call.answer("Импортирую…")
    before = {g["id"] for g in await db.groups()}
    try:
        added, no_link = await mgr.import_dialog_groups()
    except NoAccount:
        return await render(call, "Нет активного аккаунта.", kb([HOME]))
    new_ids = [g["id"] for g in await db.groups() if g["id"] not in before]
    _recent[call.from_user.id] = new_ids
    text = f"✅ Добавлено групп: {added}"
    if no_link:
        text += (f"\n⚠️ Без публичной ссылки: {no_link}. Резервы не смогут вступить в них сами — "
                 "укажи ссылку-приглашение в карточке группы.")
    if added:
        text += "\n\nДобавить их в слот?"
    await render(call, text, kb(*_to_slot_rows(await db.slots() if added else [], call.from_user.id)))


@router.callback_query(GroupCb.filter(F.a == "toslot"))
async def cb_toslot(call: CallbackQuery, callback_data: GroupCb, db: DB, sender: Sender):
    gids = _recent.get(call.from_user.id, [])
    for gid in gids:
        await db.set_slot_group(callback_data.id, gid, True)
    sender.poke()
    s = await db.slot(callback_data.id)
    await call.answer(f"Добавлено в «{s['name']}»: {len(gids)}", show_alert=True)
