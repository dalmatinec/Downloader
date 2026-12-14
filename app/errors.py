"""Разбор ошибок Telegram: что случилось и что с этим делать."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from enum import Enum

from telethon import errors as te


class Kind(Enum):
    DEAD = "dead"              # аккаунт удалён/забанен/сессия слетела → сменить аккаунт
    FROZEN = "frozen"          # аккаунт заморожен → сменить аккаунт
    LIMITED = "limited"        # спамблок → сменить аккаунт
    FLOOD = "flood"            # FloodWait → подождать
    SLOWMODE = "slowmode"      # медленный режим в группе → подождать для этой группы
    FORBIDDEN = "forbidden"    # в эту группу писать нельзя → пауза группе
    NOT_MEMBER = "not_member"  # аккаунта нет в группе → вступить
    POST_MISSING = "post"      # пост пропал из хранилища → заменить пост
    NETWORK = "network"        # нет связи → повторить позже
    OTHER = "other"


@dataclass
class Verdict:
    kind: Kind
    reason: str
    seconds: int = 0

    @property
    def account_lost(self) -> bool:
        return self.kind in (Kind.DEAD, Kind.FROZEN, Kind.LIMITED)


_DEAD = {
    te.AuthKeyUnregisteredError: "сессия недействительна (вышли из аккаунта)",
    te.SessionRevokedError: "сессию завершили с другого устройства",
    te.SessionExpiredError: "сессия истекла",
    te.AuthKeyDuplicatedError: "сессию запустили одновременно в двух местах",
    te.UserDeactivatedBanError: "аккаунт забанен Telegram",
    te.UserDeactivatedError: "аккаунт удалён",
    te.PhoneNumberBannedError: "номер забанен Telegram",
}

_FORBIDDEN = {
    te.ChatWriteForbiddenError: "нет прав писать в группу",
    te.ChatAdminRequiredError: "нужны права админа",
    te.ChatRestrictedError: "группа ограничила отправку",
    te.ChatSendMediaForbiddenError: "в группе запрещены медиа",
    te.ChatSendPhotosForbiddenError: "в группе запрещены фото",
    te.ChatSendVideosForbiddenError: "в группе запрещены видео",
    te.ChatSendPlainForbiddenError: "в группе запрещён текст",
    te.ChannelPublicGroupNaError: "группа недоступна",
}


def classify(e: BaseException) -> Verdict:
    msg = str(e)

    for cls, reason in _DEAD.items():
        if isinstance(e, cls):
            return Verdict(Kind.DEAD, reason)

    if isinstance(e, (te.FrozenMethodInvalidError, te.FrozenParticipantMissingError)) or "FROZEN" in msg:
        return Verdict(Kind.FROZEN, "аккаунт заморожен Telegram")

    if isinstance(e, te.PeerFloodError):
        return Verdict(Kind.LIMITED, "спамблок (PEER_FLOOD), проверь в @SpamBot")
    if isinstance(e, te.UserBannedInChannelError):
        return Verdict(Kind.LIMITED, "спамблок: запрет писать в группы, проверь в @SpamBot")

    if isinstance(e, te.SlowModeWaitError):
        return Verdict(Kind.SLOWMODE, "медленный режим", int(e.seconds))
    if isinstance(e, (te.FloodWaitError, te.FloodPremiumWaitError)):
        return Verdict(Kind.FLOOD, "FloodWait", int(getattr(e, "seconds", 60)))

    for cls, reason in _FORBIDDEN.items():
        if isinstance(e, cls):
            return Verdict(Kind.FORBIDDEN, reason)
    if "TOPIC_CLOSED" in msg or "TOPIC_DELETED" in msg:
        return Verdict(Kind.FORBIDDEN, "в группе закрыта тема для сообщений")
    if "ALLOW_PAYMENT_REQUIRED" in msg or "PAYMENT_REQUIRED" in msg:
        return Verdict(Kind.FORBIDDEN, "в группе платные сообщения")
    if "SEND_" in msg and "FORBIDDEN" in msg:
        return Verdict(Kind.FORBIDDEN, "в группе запрещен такой тип сообщений")

    if isinstance(e, te.ChannelPrivateError):
        return Verdict(Kind.NOT_MEMBER, "аккаунт не в группе или его выгнали")
    if isinstance(e, (te.ChatGuestSendForbiddenError, te.PeerIdInvalidError,
                      te.ChannelInvalidError, te.ChatIdInvalidError)):
        return Verdict(Kind.NOT_MEMBER, "аккаунт не в группе")
    if isinstance(e, ValueError) and ("entity" in msg.lower() or "peer" in msg.lower()):
        return Verdict(Kind.NOT_MEMBER, "аккаунт не видит группу")

    if isinstance(e, (te.MessageIdInvalidError, te.MessageIdsEmptyError)):
        return Verdict(Kind.POST_MISSING, "пост удалён из канала-хранилища")
    if isinstance(e, te.ChatForwardsRestrictedError):
        return Verdict(Kind.POST_MISSING, "в канале-хранилище включён запрет пересылки")

    if isinstance(e, (ConnectionError, OSError, asyncio.TimeoutError, te.ServerError)):
        return Verdict(Kind.NETWORK, "нет связи с Telegram")

    return Verdict(Kind.OTHER, f"{type(e).__name__}: {msg[:200]}")
