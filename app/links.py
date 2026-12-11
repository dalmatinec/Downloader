"""Разбор ссылок на группы: t.me/+hash, t.me/joinchat/hash, t.me/name, @name, -100id."""
from __future__ import annotations

import re
from dataclasses import dataclass

_HOST = r"(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)/"
_INVITE = re.compile(_HOST + r"(?:\+|joinchat/)([\w-]{8,})/?$", re.I)
_TG_INVITE = re.compile(r"tg://join\?invite=([\w-]{8,})$", re.I)
_PUBLIC = re.compile(_HOST + r"([A-Za-z][\w]{3,31})(?:/\d+)?/?(?:\?.*)?$", re.I)
_TG_PUBLIC = re.compile(r"tg://resolve\?domain=([A-Za-z][\w]{3,31})", re.I)
_AT = re.compile(r"@?([A-Za-z][\w]{3,31})$")
_ID = re.compile(r"-?\d{5,}$")

_RESERVED = {"joinchat", "addstickers", "share", "proxy", "socks", "c", "s", "iv", "login", "addemoji"}


@dataclass(frozen=True)
class Link:
    kind: str   # invite | public | id
    value: str  # hash | username | id

    @property
    def normalized(self) -> str:
        if self.kind == "invite":
            return f"https://t.me/+{self.value}"
        if self.kind == "public":
            return f"@{self.value}"
        return ""


def parse(raw: str) -> Link | None:
    s = raw.strip().strip("<>").strip()
    if not s:
        return None
    for rx in (_INVITE, _TG_INVITE):
        m = rx.match(s)
        if m:
            return Link("invite", m.group(1))
    for rx in (_PUBLIC, _TG_PUBLIC, _AT):
        m = rx.match(s)
        if m and m.group(1).lower() not in _RESERVED:
            return Link("public", m.group(1))
    if _ID.match(s):
        return Link("id", s)
    return None
