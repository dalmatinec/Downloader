"""Рекламные слоты: мастер создания (пост, интервал, группы), карточка слота, посты."""
from __future__ import annotations

import asyncio
import json
from contextlib import suppress

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import (CallbackQuery, Message, MessageOriginChannel, MessageOriginChat,
                           MessageOriginHiddenUser, MessageOriginUser)

from ..config import Config
from ..db import DB, now
from ..sender import Sender
from .ui import (HOME, GroupCb, Nav, PostCb, SlotCb, SlotGroupCb, St, btn, esc, fmt_interval, fmt_next, fmt_ts,
                 grid, kb, pager, parse_interval, render, short)

router = Router()
router.message.filter(F.chat.type == "private")

TEXT_INPUT = F.text & ~F.text.startswith("/")
PAGE = 10

PRESETS = [(15, "15 мин"), (30, "30 мин"), (60, "1 час"), (120, "2 часа"),
           (180, "3 часа"), (360, "6 часов"), (720, "12 часов"), (1440, "24 часа")]

KINDS = {
    "album": ("🗂", "Альбом"), "photo": ("🖼", "Фото"), "video": ("🎬", "Видео"), "gif": ("🎞", "GIF"),
    "document": ("📎", "Файл"), "audio": ("🎵", "Аудио"), "voice": ("🎤", "Голосовое"),
    "video_note": ("⭕", "Кружок"), "sticker": ("🩷", "Стикер"), "poll": ("📊", "Опрос"),
    "text": ("📝", "Текст"), "other": ("📦", "Сообщение"),
}


def later_btn(sid: int):
    return btn("⏹ Закончить потом", SlotCb(a="view", id=sid))


# ================= список слотов =================
async def slots_view(db: DB):
    slots = await db.slots()
    lines = ["📢 <b>Рекламные слоты</b>", "",
             "Слот это пост, группы, куда он уходит, и как часто.",
             "🟢 включен    ⏸ выключен"]
    if not slots:
        lines += ["", "Слотов пока нет. Нажми Новый слот."]
    items = [btn(f"{'🟢' if s['enabled'] else '⏸'} {short(s['name'], 18)}", SlotCb(a="view", id=s["id"]))
             for s in slots]
    rows = grid(items) + [[btn("➕ Новый слот", SlotCb(a="new")), HOME]]
    return "\n".join(lines), kb(*rows)


@router.callback_query(Nav.filter(F.to == "slots"))
async def cb_slots(call: CallbackQuery, db: DB):
    await render(call, *await slots_view(db))


# ================= мастер: шаг 1, название =================
@router.callback_query(SlotCb.filter(F.a == "new"))
async def cb_new(call: CallbackQuery, state: FSMContext):
    await state.set_state(St.slot_name)
    await render(call, "➕ <b>Новый слот. Шаг 1 из 4</b>\n\nНапиши название слота.\nНапример: Реклама магазина",
                 kb([btn("✖️ Отмена", Nav(to="slots"))]))


@router.message(St.slot_name, TEXT_INPUT)
async def on_slot_name(message: Message, state: FSMContext, db: DB, cfg: Config):
    sid = await db.create_slot(message.text.strip()[:60], 60)
    if not cfg.storage_chat_id:
        await state.clear()
        await message.answer("⚠️ Посты пока некуда сохранять: не настроен канал хранилище (STORAGE_CHAT_ID).")
        return await render(message, *await slot_view(db, cfg, sid))
    await _ask_posts(message, state, sid, wizard=True)


# ================= мастер: шаг 2, посты =================
async def _ask_posts(event, state: FSMContext, sid: int, wizard: bool) -> None:
    await state.set_state(St.post_add)
    await state.update_data(slot_id=sid, wizard=wizard)
    if wizard:
        text = ("📝 <b>Шаг 2 из 4. Пост</b>\n\n"
                "Перешли сюда пост, который будем рассылать. Можно альбом.\n"
                "Можно переслать несколько постов, они будут уходить по очереди.")
        markup = kb([btn("➡️ Дальше", SlotCb(a="wiz_iv", id=sid)), later_btn(sid)])
    else:
        text = "📝 Перешли сюда пост. Можно альбом. Можно несколько постов подряд."
        markup = kb([btn("✅ Готово", SlotCb(a="posts", id=sid))])
    await render(event, text, markup)


@router.callback_query(PostCb.filter(F.a == "add"))
async def cb_post_add(call: CallbackQuery, callback_data: PostCb, state: FSMContext, cfg: Config):
    if not cfg.storage_chat_id:
        return await call.answer("Сначала настрой канал хранилище (STORAGE_CHAT_ID)", show_alert=True)
    await _ask_posts(call, state, callback_data.id, wizard=False)


_albums: dict[str, list[Message]] = {}


async def _collect(message: Message) -> list[Message] | None:
    """Альбом приходит пачкой отдельных сообщений, собираем их вместе."""
    if not message.media_group_id:
        return [message]
    key = f"{message.chat.id}:{message.media_group_id}"
    bucket = _albums.setdefault(key, [])
    bucket.append(message)
    if len(bucket) > 1:
        return None
    await asyncio.sleep(1.5)
    return sorted(_albums.pop(key), key=lambda m: m.message_id)


def describe(msgs: list[Message]) -> tuple[str, str, str]:
    m = msgs[0]
    if len(msgs) > 1:
        kind = "album"
    elif m.photo:
        kind = "photo"
    elif m.video:
        kind = "video"
    elif m.animation:
        kind = "gif"
    elif m.audio:
        kind = "audio"
    elif m.voice:
        kind = "voice"
    elif m.video_note:
        kind = "video_note"
    elif m.sticker:
        kind = "sticker"
    elif m.poll:
        kind = "poll"
    elif m.document:
        kind = "document"
    elif m.text:
        kind = "text"
    else:
        kind = "other"
    text = next((x.text or x.caption for x in msgs if (x.text or x.caption)), "")
    if not text and m.poll:
        text = m.poll.question
    o = m.forward_origin
    source = ""
    if isinstance(o, MessageOriginChannel):
        source = o.chat.title + (f" (@{o.chat.username})" if o.chat.username else "")
    elif isinstance(o, MessageOriginChat):
        source = o.sender_chat.title
    elif isinstance(o, MessageOriginUser):
        source = o.sender_user.full_name + (f" (@{o.sender_user.username})" if o.sender_user.username else "")
    elif isinstance(o, MessageOriginHiddenUser):
        source = o.sender_user_name
    return kind, short(text, 300), source


async def _store(bot: Bot, cfg: Config, msgs: list[Message]) -> list[int]:
    res = await bot.forward_messages(cfg.storage_chat_id, msgs[0].chat.id, [m.message_id for m in msgs])
    return [r.message_id for r in res]


async def _drop_storage(bot: Bot, cfg: Config, ids: list[int]) -> None:
    with suppress(Exception):
        await bot.delete_messages(cfg.storage_chat_id, ids)


def _source_line(source: str) -> str:
    if source:
        return f"↪️ В группах будет плашка: Переслано от {esc(source)}"
    return "⚠️ Это не пересланный пост. В группах будет плашка с твоим именем."


@router.message(St.post_add)
async def on_post_add(message: Message, state: FSMContext, db: DB, cfg: Config, bot: Bot, sender: Sender):
    msgs = await _collect(message)
    if msgs is None:
        return
    data = await state.get_data()
    sid, wizard = data.get("slot_id"), data.get("wizard")
    try:
        ids = await _store(bot, cfg, msgs)
    except Exception as e:
        return await message.answer(f"❌ Не получилось сохранить пост.\n<code>{esc(e)}</code>\n\n"
                                    "Если пост из канала с запретом пересылки, его нельзя рассылать.")
    kind, preview, source = describe(msgs)
    await db.add_post(sid, ids, kind, preview, source)
    sender.poke()
    count = len(await db.posts(sid))
    if wizard:
        markup = kb([btn("➡️ Дальше", SlotCb(a="wiz_iv", id=sid)), later_btn(sid)])
    else:
        markup = kb([btn("✅ Готово", SlotCb(a="posts", id=sid))])
    await message.answer(f"✅ Пост {count} сохранен.\n{_source_line(source)}\n\n"
                         f"Перешли еще пост или нажми {'Дальше' if wizard else 'Готово'}.", reply_markup=markup)


# ================= мастер: шаг 3, интервал =================
async def interval_view(db: DB, sid: int, wizard: bool):
    s = await db.slot(sid)
    if wizard:
        text = ("⏱ <b>Шаг 3 из 4. Как часто отправлять?</b>\n\n"
                "Выбери, как часто пост будет уходить в каждую группу.")
        last = later_btn(sid)
    else:
        text = f"⏱ <b>Интервал</b>\n\nСейчас: каждые {fmt_interval(s['interval_min'])}\nВыбери новый:"
        last = btn("⬅️ Назад", SlotCb(a="view", id=sid))
    w = int(wizard)
    items = [btn(("✅ " if s["interval_min"] == m and not wizard else "") + label, SlotCb(a="iv", id=sid, v=m, w=w))
             for m, label in PRESETS]
    rows = grid(items) + [[btn("✍️ Свой интервал", SlotCb(a="ivc", id=sid, w=w)), last]]
    return text, kb(*rows)


@router.callback_query(SlotCb.filter(F.a == "wiz_iv"))
async def cb_wiz_iv(call: CallbackQuery, callback_data: SlotCb, db: DB):
    if not await db.posts(callback_data.id):
        return await call.answer("Сначала перешли пост", show_alert=True)
    await render(call, *await interval_view(db, callback_data.id, True), new=True)


@router.callback_query(SlotCb.filter(F.a == "interval"))
async def cb_interval(call: CallbackQuery, callback_data: SlotCb, db: DB):
    await render(call, *await interval_view(db, callback_data.id, False))


async def _after_interval(event, db: DB, cfg: Config, sid: int, minutes: int, wizard: bool, sender: Sender):
    await db.set_slot_interval(sid, minutes)
    sender.poke()
    if wizard:
        await render(event, *await slot_groups_view(db, sid, 0, True))
    else:
        if isinstance(event, CallbackQuery):
            await event.answer(f"⏱ Теперь каждые {fmt_interval(minutes)}")
        await render(event, *await slot_view(db, cfg, sid))


@router.callback_query(SlotCb.filter(F.a == "iv"))
async def cb_iv(call: CallbackQuery, callback_data: SlotCb, db: DB, cfg: Config, sender: Sender):
    await _after_interval(call, db, cfg, callback_data.id, callback_data.v, bool(callback_data.w), sender)


@router.callback_query(SlotCb.filter(F.a == "ivc"))
async def cb_ivc(call: CallbackQuery, callback_data: SlotCb, state: FSMContext):
    await state.set_state(St.slot_interval)
    await state.update_data(slot_id=callback_data.id, wizard=bool(callback_data.w))
    back = (SlotCb(a="wiz_iv", id=callback_data.id) if callback_data.w
            else SlotCb(a="interval", id=callback_data.id))
    await render(call, "✍️ Напиши интервал. Примеры:\n<code>45</code> это 45 минут\n<code>2ч</code>\n"
                       "<code>1ч 30м</code>\n<code>1д</code>", kb([btn("⬅️ Назад", back)]))


@router.message(St.slot_interval, TEXT_INPUT)
async def on_interval(message: Message, state: FSMContext, db: DB, cfg: Config, sender: Sender):
    data = await state.get_data()
    minutes = parse_interval(message.text)
    if not minutes:
        return await message.answer("Не понял. Напиши, например, <code>45</code> или <code>2ч</code>.")
    await state.clear()
    await _after_interval(message, db, cfg, data["slot_id"], minutes, data.get("wizard", False), sender)


# ================= мастер: шаг 4, группы =================
async def slot_groups_view(db: DB, sid: int, page: int, wizard: bool):
    s = await db.slot(sid)
    groups = await db.groups()
    chosen = await db.slot_group_ids(sid)
    w = int(wizard)
    head = "👥 <b>Шаг 4 из 4. Группы</b>" if wizard else f"👥 <b>Группы слота: {esc(s['name'])}</b>"
    nxt = (btn("➡️ Дальше", SlotCb(a="wiz_done", id=sid)) if wizard
           else btn("⬅️ Назад", SlotCb(a="view", id=sid)))
    add = btn("➕ Добавить группы", GroupCb(a="add", id=sid, w=w))
    if not groups:
        return (f"{head}\n\nГрупп пока нет. Добавь первые, и сразу вернешься сюда.",
                kb([add, later_btn(sid) if wizard else nxt]))
    pages = max(1, (len(groups) + PAGE - 1) // PAGE)
    page = max(0, min(page, pages - 1))
    text = (f"{head}\n\nОтметь группы, куда отправлять пост.\n"
            f"✅ выбрана    ▫️ не выбрана\n\nВыбрано: <b>{len(chosen)}</b> из {len(groups)}")
    items = []
    for g in groups[page * PAGE:(page + 1) * PAGE]:
        mark = "✅" if g["id"] in chosen else "▫️"
        items.append(btn(f"{mark} {short(g['title'] or g['link'], 16)}", SlotGroupCb(a="t", s=sid, g=g["id"], p=page, w=w)))
    rows = grid(items)
    rows.append([btn("✅ Выбрать все", SlotGroupCb(a="all", s=sid, p=page, w=w)),
                 btn("▫️ Снять все", SlotGroupCb(a="none", s=sid, p=page, w=w))])
    rows.append(pager(len(groups), page, PAGE, lambda p: SlotGroupCb(a="page", s=sid, p=p, w=w)))
    rows.append([add, nxt])
    return text, kb(*rows)


@router.callback_query(SlotGroupCb.filter())
async def cb_slot_groups(call: CallbackQuery, callback_data: SlotGroupCb, db: DB, sender: Sender):
    c = callback_data
    if c.a == "t":
        on = c.g not in await db.slot_group_ids(c.s)
        await db.set_slot_group(c.s, c.g, on)
    elif c.a in ("all", "none"):
        for g in await db.groups():
            await db.set_slot_group(c.s, g["id"], c.a == "all")
    sender.poke()
    await render(call, *await slot_groups_view(db, c.s, c.p, bool(c.w)))


# ================= мастер: готово =================
@router.callback_query(SlotCb.filter(F.a == "wiz_done"))
async def cb_wiz_done(call: CallbackQuery, callback_data: SlotCb, db: DB):
    s = await db.slot(callback_data.id)
    if not s["groups_count"]:
        return await call.answer("Отметь хотя бы одну группу", show_alert=True)
    text = ("✅ <b>Слот готов</b>\n\n"
            f"📢 {esc(s['name'])}\n"
            f"📝 Постов: {s['posts_count']}\n"
            f"⏱ Каждые {fmt_interval(s['interval_min'])}\n"
            f"👥 Групп: {s['groups_count']}\n\n"
            "Запустить рассылку?")
    await render(call, text, kb([btn("🚀 Запустить", SlotCb(a="start", id=s["id"])),
                                 btn("⏸ Не сейчас", SlotCb(a="view", id=s["id"]))]))


@router.callback_query(SlotCb.filter(F.a == "start"))
async def cb_start(call: CallbackQuery, callback_data: SlotCb, db: DB, cfg: Config, sender: Sender):
    await db.set_slot_enabled(callback_data.id, True)
    sender.poke()
    await call.answer("🚀 Слот запущен. Пост пойдет в выбранные группы по очереди, с паузами.", show_alert=True)
    await render(call, *await slot_view(db, cfg, callback_data.id))


# ================= карточка слота =================
async def slot_view(db: DB, cfg: Config, sid: int):
    s = await db.slot(sid)
    if not s:
        return "Слот не найден.", kb([btn("⬅️ Назад", Nav(to="slots"))])
    lines = [f"📢 <b>Слот: {esc(s['name'])}</b>",
             "Статус: " + ("🟢 включен" if s["enabled"] else "⏸ выключен"), ""]
    lines.append(f"📝 Постов: {s['posts_count']}" + (", уходят по очереди" if s["posts_count"] > 1 else ""))
    lines.append(f"👥 Групп выбрано: {s['groups_count']}")
    lines.append(f"⏱ Интервал: каждые {fmt_interval(s['interval_min'])}")
    lines.append(f"📨 Отправлено всего: {s['sent_total']}")
    if s["enabled"] and s["posts_count"] and s["groups_count"]:
        lines.append(f"⏭ Следующая отправка: {fmt_next(s['next_run'], cfg.tz)}")
    if not s["posts_count"]:
        lines += ["", "⚠️ Нет постов. Нажми Посты и добавь."]
    elif not s["groups_count"]:
        lines += ["", "⚠️ Не выбраны группы. Нажми Группы и отметь."]
    markup = kb(
        [btn("⏸ Выключить" if s["enabled"] else "▶️ Включить", SlotCb(a="toggle", id=sid)),
         btn("🚀 Отправить сейчас", SlotCb(a="now", id=sid))],
        [btn(f"📝 Посты: {s['posts_count']}", SlotCb(a="posts", id=sid)),
         btn(f"👥 Группы: {s['groups_count']}", SlotGroupCb(a="page", s=sid))],
        [btn("⏱ Интервал", SlotCb(a="interval", id=sid)), btn("✏️ Название", SlotCb(a="rename", id=sid))],
        [btn("📊 Куда дошло", SlotCb(a="report", id=sid)), btn("🗑 Удалить", SlotCb(a="del", id=sid))],
        [btn("⬅️ Назад", Nav(to="slots"))],
    )
    return "\n".join(lines), markup


# ================= отчет: куда дошло, куда нет =================
async def report_view(db: DB, cfg: Config, sid: int):
    s = await db.slot(sid)
    if not s:
        return "Слот не найден.", kb([btn("⬅️ Назад", Nav(to="slots"))])
    t = now()
    items = []
    for r in await db.slot_report(sid):
        name = esc(short(r["title"] or r["link"], 28))
        if not r["enabled"]:
            items.append((3, f"⏸ {name}: группа выключена"))
        elif r["gstatus"] == "pending" or not r["chat_id"]:
            items.append((2, f"⏳ {name}: ждет одобрения заявки"))
        elif r["gstatus"] == "error":
            items.append((0, f"⚠️ {name}: {esc(r['gerror'])}. Повтор {fmt_next(r['pause_until'], cfg.tz)}"))
        elif r["last_status"] == "deleted":
            items.append((0, f"🗑 {name}: пост удалили в группе"))
        elif r["last_status"] == "error":
            items.append((0, f"⚠️ {name}: {esc(r['last_error'])}"))
        elif r["pause_until"] > t:
            items.append((1, f"🐢 {name}: медленный режим до {fmt_ts(r['pause_until'], cfg.tz)}"))
        elif r["last_status"] == "wait":
            items.append((1, f"⏳ {name}: {esc(r['last_error'])}"))
        elif r["last_status"] == "sent":
            items.append((4, f"✅ {name}: {fmt_ts(r['last_sent'], cfg.tz)}"))
        else:
            items.append((2, f"⏳ {name}: еще не отправлял, в очереди"))
    ok = sum(k == 4 for k, _ in items)
    bad = sum(k == 0 for k, _ in items)
    wait = len(items) - ok - bad
    lines = [f"📊 <b>Куда дошло: {esc(s['name'])}</b>", "",
             f"✅ Дошло: {ok}    ⚠️ Проблемы: {bad}    ⏳ Ждут: {wait}", ""]
    if not s["enabled"]:
        lines += ["⏸ Слот выключен, рассылка по нему не идет.", ""]
    if not items:
        lines.append("В слоте нет групп.")
    body = [line for _, line in sorted(items, key=lambda x: x[0])]
    text = "\n".join(lines)
    for i, line in enumerate(body):
        if len(text) + len(line) > 3700:
            text += f"\n...и еще {len(body) - i}"
            break
        text += "\n" + line
    if bad:
        text += "\n\nЧто значит ⚠️ и что делать, написано прямо в строке. Когда исправишь, нажми Повторить ошибки."
    rows = [[btn("🔄 Обновить", SlotCb(a="report", id=sid)), btn("🔁 Повторить ошибки", SlotCb(a="retry", id=sid))],
            [btn("⬅️ Назад", SlotCb(a="view", id=sid))]]
    return text, kb(*rows)


@router.callback_query(SlotCb.filter(F.a == "report"))
async def cb_report(call: CallbackQuery, callback_data: SlotCb, db: DB, cfg: Config):
    await render(call, *await report_view(db, cfg, callback_data.id))


@router.callback_query(SlotCb.filter(F.a == "retry"))
async def cb_retry(call: CallbackQuery, callback_data: SlotCb, db: DB, cfg: Config, sender: Sender):
    n = await db.retry_slot_problems(callback_data.id)
    sender.poke()
    await call.answer(f"🔁 Пробую снова: {n} групп" if n else "Проблемных групп нет", show_alert=bool(n))
    await render(call, *await report_view(db, cfg, callback_data.id))


@router.callback_query(SlotCb.filter(F.a == "view"))
async def cb_view(call: CallbackQuery, callback_data: SlotCb, db: DB, cfg: Config):
    await render(call, *await slot_view(db, cfg, callback_data.id))


@router.callback_query(SlotCb.filter(F.a == "toggle"))
async def cb_toggle(call: CallbackQuery, callback_data: SlotCb, db: DB, cfg: Config, sender: Sender):
    s = await db.slot(callback_data.id)
    if not s:
        return await call.answer("Слот не найден")
    if not s["enabled"] and (not s["posts_count"] or not s["groups_count"]):
        return await call.answer("Сначала добавь пост и выбери группы", show_alert=True)
    await db.set_slot_enabled(s["id"], not s["enabled"])
    sender.poke()
    await call.answer("⏸ Слот выключен" if s["enabled"] else "🟢 Слот включен")
    await render(call, *await slot_view(db, cfg, s["id"]))


@router.callback_query(SlotCb.filter(F.a == "now"))
async def cb_now(call: CallbackQuery, callback_data: SlotCb, db: DB, cfg: Config, sender: Sender):
    s = await db.slot(callback_data.id)
    if not s:
        return await call.answer("Слот не найден")
    if not s["posts_count"] or not s["groups_count"]:
        return await call.answer("Сначала добавь пост и выбери группы", show_alert=True)
    if not s["enabled"]:
        await db.set_slot_enabled(s["id"], True)
    await db.slot_send_now(s["id"])
    sender.poke()
    await call.answer("🚀 Отправляю во все выбранные группы слота по очереди, с паузами.", show_alert=True)
    await render(call, *await slot_view(db, cfg, s["id"]))


@router.callback_query(SlotCb.filter(F.a == "rename"))
async def cb_rename(call: CallbackQuery, callback_data: SlotCb, state: FSMContext):
    await state.set_state(St.slot_rename)
    await state.update_data(slot_id=callback_data.id)
    await render(call, "✏️ Напиши новое название слота.", kb([btn("⬅️ Назад", SlotCb(a="view", id=callback_data.id))]))


@router.message(St.slot_rename, TEXT_INPUT)
async def on_rename(message: Message, state: FSMContext, db: DB, cfg: Config):
    sid = (await state.get_data())["slot_id"]
    await state.clear()
    await db.rename_slot(sid, message.text.strip()[:60])
    await render(message, *await slot_view(db, cfg, sid))


@router.callback_query(SlotCb.filter(F.a == "del"))
async def cb_del(call: CallbackQuery, callback_data: SlotCb, db: DB):
    s = await db.slot(callback_data.id)
    if not s:
        return await call.answer("Слот не найден")
    await render(call, f"🗑 Удалить слот {esc(s['name'])} и все его посты?",
                 kb([btn("✅ Да, удалить", SlotCb(a="delok", id=s["id"])),
                     btn("✖️ Нет", SlotCb(a="view", id=s["id"]))]))


@router.callback_query(SlotCb.filter(F.a == "delok"))
async def cb_delok(call: CallbackQuery, callback_data: SlotCb, db: DB, cfg: Config, bot: Bot):
    for p in await db.posts(callback_data.id):
        await _drop_storage(bot, cfg, json.loads(p["storage_ids"]))
    await db.delete_slot(callback_data.id)
    await call.answer("Слот удален")
    await render(call, *await slots_view(db))


# ================= посты слота =================
async def posts_view(db: DB, sid: int):
    s = await db.slot(sid)
    if not s:
        return "Слот не найден.", kb([btn("⬅️ Назад", Nav(to="slots"))])
    posts = await db.posts(sid)
    lines = [f"📝 <b>Посты слота: {esc(s['name'])}</b>", ""]
    if len(posts) > 1:
        lines.append("Уходят по очереди: " + ", ".join(str(i) for i in range(1, len(posts) + 1)) + ", потом снова 1.")
    elif not posts:
        lines.append("Постов нет. Нажми Добавить пост.")
    lines.append("Нажми на пост, чтобы посмотреть, заменить или удалить.")
    items = []
    for i, p in enumerate(posts, 1):
        emoji, name = KINDS.get(p["kind"], KINDS["other"])
        items.append(btn(f"{i}. {emoji} {short(p['preview'] or name, 14)}", PostCb(a="view", id=p["id"])))
    rows = grid(items) + [[btn("➕ Добавить пост", PostCb(a="add", id=sid)), btn("⬅️ Назад", SlotCb(a="view", id=sid))]]
    return "\n".join(lines), kb(*rows)


@router.callback_query(SlotCb.filter(F.a == "posts"))
async def cb_posts(call: CallbackQuery, callback_data: SlotCb, db: DB):
    await render(call, *await posts_view(db, callback_data.id))


async def post_view(db: DB, cfg: Config, pid: int):
    p = await db.post(pid)
    if not p:
        return "Пост не найден.", kb([btn("⬅️ Назад", Nav(to="slots"))])
    s = await db.slot(p["slot_id"])
    posts = await db.posts(p["slot_id"])
    num = [x["id"] for x in posts].index(pid) + 1
    emoji, name = KINDS.get(p["kind"], KINDS["other"])
    n = len(json.loads(p["storage_ids"]))
    lines = [f"📝 <b>Пост {num}</b>", f"Слот: {esc(s['name'])}", "",
             f"{emoji} {name}" + (f", {n} шт." if n > 1 else "")]
    if p["preview"]:
        lines.append(f"💬 {esc(short(p['preview'], 300))}")
    lines.append(_source_line(p["source"]))
    lines.append(f"🕓 Добавлен: {fmt_ts(p['created_at'], cfg.tz)}")
    markup = kb(
        [btn("👁 Показать", PostCb(a="show", id=pid)), btn("🔁 Заменить", PostCb(a="replace", id=pid))],
        [btn("⬆️ Выше", PostCb(a="up", id=pid)), btn("⬇️ Ниже", PostCb(a="down", id=pid))],
        [btn("🗑 Удалить", PostCb(a="del", id=pid)), btn("⬅️ Назад", SlotCb(a="posts", id=p["slot_id"]))],
    )
    return "\n".join(lines), markup


@router.callback_query(PostCb.filter(F.a == "view"))
async def cb_post(call: CallbackQuery, callback_data: PostCb, db: DB, cfg: Config):
    await render(call, *await post_view(db, cfg, callback_data.id))


@router.callback_query(PostCb.filter(F.a.in_({"up", "down"})))
async def cb_post_move(call: CallbackQuery, callback_data: PostCb, db: DB, cfg: Config):
    await db.move_post(callback_data.id, -1 if callback_data.a == "up" else 1)
    await render(call, *await post_view(db, cfg, callback_data.id))


@router.callback_query(PostCb.filter(F.a == "show"))
async def cb_post_show(call: CallbackQuery, callback_data: PostCb, db: DB, cfg: Config, bot: Bot):
    p = await db.post(callback_data.id)
    if not p:
        return await call.answer("Пост не найден")
    try:
        await bot.forward_messages(call.from_user.id, cfg.storage_chat_id, json.loads(p["storage_ids"]))
    except Exception as e:
        return await call.answer(f"Не получилось показать: {e}"[:200], show_alert=True)
    await render(call, *await post_view(db, cfg, p["id"]), new=True)


@router.callback_query(PostCb.filter(F.a == "del"))
async def cb_post_del(call: CallbackQuery, callback_data: PostCb, db: DB):
    p = await db.post(callback_data.id)
    if not p:
        return await call.answer("Пост не найден")
    await render(call, "🗑 Удалить этот пост из слота?",
                 kb([btn("✅ Да, удалить", PostCb(a="delok", id=p["id"])), btn("✖️ Нет", PostCb(a="view", id=p["id"]))]))


@router.callback_query(PostCb.filter(F.a == "delok"))
async def cb_post_delok(call: CallbackQuery, callback_data: PostCb, db: DB, cfg: Config, bot: Bot):
    p = await db.post(callback_data.id)
    if not p:
        return await call.answer("Пост не найден")
    await _drop_storage(bot, cfg, json.loads(p["storage_ids"]))
    await db.delete_post(p["id"])
    await call.answer("Пост удален")
    await render(call, *await posts_view(db, p["slot_id"]))


@router.callback_query(PostCb.filter(F.a == "replace"))
async def cb_post_replace(call: CallbackQuery, callback_data: PostCb, state: FSMContext):
    await state.set_state(St.post_replace)
    await state.update_data(post_id=callback_data.id)
    await render(call, "🔁 Перешли новый пост. Он встанет на место старого.",
                 kb([btn("⬅️ Назад", PostCb(a="view", id=callback_data.id))]))


@router.message(St.post_replace)
async def on_post_replace(message: Message, state: FSMContext, db: DB, cfg: Config, bot: Bot):
    msgs = await _collect(message)
    if msgs is None:
        return
    pid = (await state.get_data()).get("post_id")
    old = await db.post(pid)
    if not old:
        await state.clear()
        return await message.answer("Пост не найден.")
    try:
        ids = await _store(bot, cfg, msgs)
    except Exception as e:
        return await message.answer(f"❌ Не получилось сохранить пост.\n<code>{esc(e)}</code>")
    await state.clear()
    await _drop_storage(bot, cfg, json.loads(old["storage_ids"]))
    kind, preview, source = describe(msgs)
    await db.replace_post(pid, ids, kind, preview, source)
    await message.answer("✅ Пост заменен.")
    await render(message, *await post_view(db, cfg, pid))
