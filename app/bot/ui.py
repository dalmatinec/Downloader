"""Общие кусочки админки: кнопки, состояния, форматирование."""
from __future__ import annotations

import html
import re
from contextlib import suppress
from datetime import datetime
from zoneinfo import ZoneInfo

from aiogram.exceptions import TelegramBadRequest
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message


# ---------- callback data ----------
class Nav(CallbackData, prefix="nav"):
    to: str


class SlotCb(CallbackData, prefix="sl"):
    a: str
    id: int = 0
    v: int = 0      # значение (интервал в минутах)
    w: int = 0      # 1 = идём по мастеру создания слота


class SlotGroupCb(CallbackData, prefix="sg"):
    a: str          # t (переключить), all, none, page
    s: int
    g: int = 0
    p: int = 0
    w: int = 0


class PostCb(CallbackData, prefix="po"):
    a: str
    id: int = 0
    w: int = 0


class GroupCb(CallbackData, prefix="gr"):
    a: str
    id: int = 0
    p: int = 0
    w: int = 0


class AccCb(CallbackData, prefix="ac"):
    a: str
    id: int = 0


class SetCb(CallbackData, prefix="se"):
    k: str


class AdmCb(CallbackData, prefix="ad"):
    a: str
    id: int = 0


# ---------- состояния ввода ----------
class St(StatesGroup):
    slot_name = State()
    slot_rename = State()
    slot_interval = State()
    post_add = State()
    post_replace = State()
    group_add = State()
    group_link = State()
    acc_phone = State()
    acc_code = State()
    acc_password = State()
    acc_session = State()
    setting = State()
    admin_add = State()


LOGIN_STATES = {St.acc_phone.state, St.acc_code.state, St.acc_password.state}


# ---------- кнопки ----------
def btn(text: str, cb: CallbackData | str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=cb.pack() if isinstance(cb, CallbackData) else cb)


def kb(*rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[list(r) for r in rows if r])


HOME = btn("🏠 Меню", Nav(to="home"))


def grid(buttons: list[InlineKeyboardButton], cols: int = 2) -> list[list[InlineKeyboardButton]]:
    """Раскладывает кнопки по cols в ряд."""
    buttons = [b for b in buttons if b]
    return [buttons[i:i + cols] for i in range(0, len(buttons), cols)]


def pager(total: int, page: int, size: int, make) -> list[InlineKeyboardButton]:
    pages = max(1, (total + size - 1) // size)
    if pages == 1:
        return []
    row = []
    row.append(btn("◀️", make(page - 1)) if page > 0 else btn(" ", Nav(to="noop")))
    row.append(btn(f"{page + 1}/{pages}", Nav(to="noop")))
    row.append(btn("▶️", make(page + 1)) if page < pages - 1 else btn(" ", Nav(to="noop")))
    return row


async def render(event: Message | CallbackQuery, text: str, markup: InlineKeyboardMarkup | None = None,
                 new: bool = False) -> None:
    """Для кнопок — редактируем сообщение с меню, для текста — шлём новое."""
    if isinstance(event, CallbackQuery):
        if not new:
            try:
                await event.message.edit_text(text, reply_markup=markup)
            except TelegramBadRequest as e:
                if "not modified" not in str(e):
                    await event.message.answer(text, reply_markup=markup)
        else:
            await event.message.answer(text, reply_markup=markup)
        with suppress(Exception):
            await event.answer()
    else:
        await event.answer(text, reply_markup=markup)


# ---------- форматирование ----------
def esc(s) -> str:
    return html.escape(str(s or ""), quote=False)


def short(s: str, n: int) -> str:
    s = " ".join((s or "").split())
    return s if len(s) <= n else s[: n - 1] + "…"


def fmt_ts(ts: int | None, tz: ZoneInfo) -> str:
    if not ts:
        return "нет"
    d = datetime.fromtimestamp(ts, tz)
    today = datetime.now(tz).date()
    if d.date() == today:
        return f"сегодня {d:%H:%M}"
    return f"{d:%d.%m %H:%M}"


def fmt_next(ts: int | None, tz: ZoneInfo) -> str:
    if ts is None:
        return "нет"
    if ts <= int(datetime.now(tz).timestamp()):
        return "сейчас"
    return fmt_ts(ts, tz)


def fmt_interval(minutes: int) -> str:
    d, rest = divmod(minutes, 1440)
    h, m = divmod(rest, 60)
    parts = []
    if d:
        parts.append(f"{d} д")
    if h:
        parts.append(f"{h} ч")
    if m:
        parts.append(f"{m} мин")
    return " ".join(parts) or "0 мин"


_UNIT = {"д": 1440, "d": 1440, "ч": 60, "h": 60, "м": 1, "m": 1}


def parse_interval(text: str) -> int | None:
    """30 → 30 мин; 2ч; 1ч 30м; 1д; 1.5ч"""
    s = text.lower().replace(",", ".").strip()
    if re.fullmatch(r"\d+", s):
        return int(s)
    total = 0.0
    found = False
    for num, unit in re.findall(r"(\d+(?:\.\d+)?)\s*([a-zа-я]*)", s):
        mult = _UNIT.get(unit[:1]) if unit else 1
        if mult is None:
            return None
        total += float(num) * mult
        found = True
    return int(round(total)) if found and total >= 1 else None


def parse_range(text: str) -> tuple[int, int] | None:
    nums = [int(x) for x in re.findall(r"\d+", text)]
    if len(nums) == 1:
        return nums[0], nums[0]
    if len(nums) == 2:
        return min(nums), max(nums)
    return None
