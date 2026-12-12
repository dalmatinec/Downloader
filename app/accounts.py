"""Аккаунты-юзерботы: вход, подключение, вступление в группы, проверка здоровья и автозамена."""
from __future__ import annotations

import asyncio
import logging
import random
import time
from dataclasses import dataclass

from aiogram import Bot
from telethon import TelegramClient, functions, types, utils
from telethon import errors as te
from telethon.sessions import StringSession

from . import links
from .config import Config
from .db import DB
from .errors import Kind, Verdict, classify
from .notify import Notifier

log = logging.getLogger(__name__)

HEALTH_EVERY = 300        # проверка аккаунтов, сек
DIALOGS_TTL = 600         # как часто сверять, в каких группах состоит аккаунт, сек
PENDING_EVERY = 900       # проверка заявок на вступление, сек
STATUS_TEXT = {
    "active": "🟢 основной, рассылает",
    "reserve": "🟡 запасной",
    "dead": "🔴 потерян, бан или удален",
    "frozen": "🧊 заморожен",
    "limited": "🟠 спамблок",
    "disabled": "⚪ отключён",
}


def acc_label(acc) -> str:
    if acc is None:
        return "нет"
    if acc["username"]:
        return f"@{acc['username']}"
    return acc["name"] or acc["phone"] or f"#{acc['id']}"


def _full_name(u: types.User) -> str:
    return " ".join(x for x in (u.first_name, u.last_name) if x) or str(u.id)


def _json(v):
    if isinstance(v, types.JsonObject):
        return {kv.key: _json(kv.value) for kv in v.value}
    if isinstance(v, types.JsonArray):
        return [_json(x) for x in v.value]
    if isinstance(v, (types.JsonString, types.JsonNumber, types.JsonBool)):
        return v.value
    return None


class NoAccount(Exception):
    pass


class JoinError(Exception):
    def __init__(self, reason: str, group_level: bool = True):
        super().__init__(reason)
        self.reason = reason
        self.group_level = group_level  # True: проблема в группе/ссылке, а не в аккаунте


@dataclass
class JoinResult:
    status: str               # joined | pending
    chat_id: int | None
    title: str


@dataclass
class PendingLogin:
    client: TelegramClient
    phone: str
    code_hash: str


class AccountManager:
    def __init__(self, cfg: Config, db: DB, bot: Bot, notifier: Notifier):
        self.cfg = cfg
        self.db = db
        self.bot = bot
        self.notifier = notifier
        self.clients: dict[int, TelegramClient] = {}
        self.dialogs: dict[int, set[int]] = {}
        self._dialogs_at: dict[int, float] = {}
        self.offline: dict[int, str] = {}
        self.flood_until: dict[int, float] = {}
        self.next_join_at: dict[int, float] = {}
        self.active_id: int | None = None
        self.storage_error: str | None = None
        self._lock = asyncio.Lock()
        self._logins: dict[int, PendingLogin] = {}

    # ================= клиенты =================
    def new_client(self, session: str = "") -> TelegramClient:
        return TelegramClient(
            StringSession(session), self.cfg.api_id, self.cfg.api_hash,
            device_model="Desktop", system_version="Windows 10", app_version="5.8.3 x64",
            lang_code="ru", system_lang_code="ru-RU",
            connection_retries=10, retry_delay=3, auto_reconnect=True,
            flood_sleep_threshold=30, request_retries=3,
        )

    def active(self) -> tuple[int, TelegramClient] | None:
        if self.active_id is not None and self.active_id in self.clients:
            return self.active_id, self.clients[self.active_id]
        return None

    async def start(self) -> None:
        for acc in await self.db.accounts():
            if acc["status"] not in ("active", "reserve"):
                continue
            _, verdict = await self._connect(acc)
            if verdict and verdict.account_lost:
                await self._mark_lost(acc["id"], verdict)
                await self.notifier.send(f"❌ Аккаунт {acc_label(acc)} при запуске: {verdict.reason}")
        async with self._lock:
            await self._ensure_active(notify=True)

    async def stop(self) -> None:
        for p in self._logins.values():
            await _disconnect(p.client)
        for c in self.clients.values():
            await _disconnect(c)

    async def _connect(self, acc) -> tuple[TelegramClient | None, Verdict | None]:
        acc_id = acc["id"]
        if acc_id in self.clients:
            return self.clients[acc_id], None
        client = self.new_client(acc["session"])
        try:
            await client.connect()
            if not await client.is_user_authorized():
                await _disconnect(client)
                return None, Verdict(Kind.DEAD, "сессия недействительна (вышли из аккаунта)")
            me = await client.get_me()
            if await _is_frozen(client):
                await _disconnect(client)
                return None, Verdict(Kind.FROZEN, "аккаунт заморожен Telegram")
            await self.db.update_account_profile(acc_id, me.username or "", _full_name(me))
            await self._warm(acc_id, client)
        except Exception as e:
            await _disconnect(client)
            v = classify(e)
            if not v.account_lost:
                self.offline[acc_id] = v.reason
                log.warning("Аккаунт %s не подключился: %s", acc_id, v.reason)
            return None, v
        self.clients[acc_id] = client
        self.offline.pop(acc_id, None)
        await self._ensure_storage(acc_id, client)
        log.info("Аккаунт %s подключён (%s)", acc_id, me.username or me.id)
        return client, None

    async def _warm(self, acc_id: int, client: TelegramClient) -> None:
        """Загружаем диалоги: так Telethon узнаёт все группы аккаунта, а мы сверяем участие."""
        ids: set[int] = set()
        async for d in client.iter_dialogs():
            ids.add(d.id)
        self.dialogs[acc_id] = ids
        self._dialogs_at[acc_id] = time.time()
        for g in await self.db.groups():
            if not g["chat_id"]:
                continue
            m = await self.db.membership(acc_id, g["id"])
            if g["chat_id"] in ids:
                if not m or m["status"] != "joined":
                    await self.db.set_membership(acc_id, g["id"], "joined")
            elif m and m["status"] == "joined":
                await self.db.set_membership(acc_id, g["id"], "left", "аккаунт больше не в группе")

    async def refresh_dialogs(self, acc_id: int, client: TelegramClient, max_age: float = 60) -> set[int]:
        """Пересчитать группы аккаунта, если последняя сверка была давно.
        Нужно, если аккаунт добавили в группу вручную, уже после запуска бота."""
        if time.time() - self._dialogs_at.get(acc_id, 0) > max_age:
            await self._warm(acc_id, client)
        return self.dialogs.get(acc_id, set())

    async def sync_all(self, max_age: float = DIALOGS_TTL) -> None:
        for acc_id, client in list(self.clients.items()):
            try:
                await self.refresh_dialogs(acc_id, client, max_age)
            except Exception as e:
                v = classify(e)
                if v.account_lost:
                    await self.report_lost(acc_id, v)
                else:
                    log.warning("Сверка групп аккаунта %s: %s", acc_id, v.reason)

    # ================= канал-хранилище =================
    async def _storage_link(self) -> str:
        link = await self.db.setting("storage_invite")
        if not link:
            inv = await self.bot.create_chat_invite_link(self.cfg.storage_chat_id, name="userbots")
            link = inv.invite_link
            await self.db.set_setting("storage_invite", link)
        return link

    async def _ensure_storage(self, acc_id: int, client: TelegramClient) -> bool:
        sid = self.cfg.storage_chat_id
        if not sid:
            self.storage_error = "не задан STORAGE_CHAT_ID"
            return False
        if sid in self.dialogs.get(acc_id, set()):
            return True
        try:
            parsed = links.parse(await self._storage_link())
            try:
                await client(functions.messages.ImportChatInviteRequest(parsed.value))
            except te.UserAlreadyParticipantError:
                await client(functions.messages.CheckChatInviteRequest(parsed.value))
            except (te.InviteHashExpiredError, te.InviteHashInvalidError):
                await self.db.set_setting("storage_invite", "")
                parsed = links.parse(await self._storage_link())
                await client(functions.messages.ImportChatInviteRequest(parsed.value))
            self.dialogs.setdefault(acc_id, set()).add(sid)
            self.storage_error = None
            return True
        except Exception as e:
            self.storage_error = f"аккаунт не смог войти в канал-хранилище: {e}"
            log.warning("Хранилище: %s", self.storage_error)
            await self.notifier.send(
                "⚠️ Аккаунт не смог вступить в канал-хранилище. Проверь, что бот там админ "
                f"с правом приглашать.\n<code>{e}</code>", key="storage_join", cooldown=3600)
            return False

    async def storage_peer(self, acc_id: int, client: TelegramClient):
        try:
            return await client.get_input_entity(self.cfg.storage_chat_id)
        except ValueError:
            self.dialogs.get(acc_id, set()).discard(self.cfg.storage_chat_id)
            await self._ensure_storage(acc_id, client)
            return await client.get_input_entity(self.cfg.storage_chat_id)

    # ================= потеря аккаунта и автозамена =================
    async def _mark_lost(self, acc_id: int, v: Verdict) -> None:
        status = {Kind.DEAD: "dead", Kind.FROZEN: "frozen", Kind.LIMITED: "limited"}[v.kind]
        await self.db.set_account_status(acc_id, status, v.reason)
        client = self.clients.pop(acc_id, None)
        if client:
            await _disconnect(client)
        if self.active_id == acc_id:
            self.active_id = None

    async def report_lost(self, acc_id: int, v: Verdict) -> None:
        """Аккаунт умер/заморожен/в спамблоке: убираем его и, если он был основным, ставим следующий."""
        async with self._lock:
            acc = await self.db.account(acc_id)
            if not acc or acc["status"] not in ("active", "reserve"):
                return
            was_active = acc["status"] == "active" or self.active_id == acc_id
            await self._mark_lost(acc_id, v)
            log.warning("Аккаунт %s выбыл: %s", acc_id, v.reason)
            if not was_active:
                await self.notifier.send(f"⚠️ Запасной аккаунт {acc_label(acc)} выбыл: {v.reason}")
                await self._warn_reserves()
                return
            new = await self._activate_next()
            if new:
                await self.notifier.send(
                    "🔁 <b>Аккаунт заменен</b>\n"
                    f"❌ {acc_label(acc)}: {v.reason}\n"
                    f"✅ Теперь рассылает {acc_label(new)}\n\nРассылка продолжается. Добавь новый запасной аккаунт, чтобы запас был всегда.")
                await self._warn_reserves()
            else:
                await self.notifier.send(
                    "‼️ <b>Рассылка остановлена</b>\n"
                    f"❌ {acc_label(acc)}: {v.reason}\n"
                    "Запасных аккаунтов больше нет. Добавь аккаунт: Меню, Аккаунты, Добавить аккаунт.")

    async def _warn_reserves(self) -> None:
        reserves = [a for a in await self.db.accounts() if a["status"] == "reserve"]
        if not reserves:
            await self.notifier.send("⚠️ Запасных аккаунтов не осталось. Если основной аккаунт выбьет, рассылка остановится. Добавь запасной.",
                                     key="no_reserves", cooldown=6 * 3600)

    async def _activate_next(self, exclude: set[int] | None = None):
        """Под self._lock. Ставит основным первый живой резерв по очереди."""
        exclude = exclude or set()
        for acc in await self.db.accounts():
            if acc["status"] != "reserve" or acc["id"] in exclude:
                continue
            client, v = await self._connect(acc)
            if v and v.account_lost:
                await self._mark_lost(acc["id"], v)
                await self.notifier.send(f"❌ Запасной {acc_label(acc)} тоже не работает: {v.reason}")
                continue
            if client is None:
                continue  # нет связи, попробуем следующий
            await self.db.make_active(acc["id"])
            self.active_id = acc["id"]
            return await self.db.account(acc["id"])
        return None

    async def _ensure_active(self, notify: bool = False) -> None:
        """Под self._lock. Гарантирует, что основной аккаунт есть и подключён."""
        if self.active():
            return
        for acc in await self.db.accounts():
            if acc["status"] == "active":
                client, v = await self._connect(acc)
                if client:
                    self.active_id = acc["id"]
                    return
                if v and v.account_lost:
                    await self._mark_lost(acc["id"], v)
                    await self.notifier.send(f"❌ Основной аккаунт {acc_label(acc)}: {v.reason}")
                else:
                    # просто нет связи: временно отдаём рассылку резерву, но статус не трогаем
                    pass
        new = await self._activate_next()
        if new and notify:
            await self.notifier.send(f"✅ Рассылает {acc_label(new)}", key="active_set", cooldown=60)

    # ================= ручное управление из админки =================
    async def set_active(self, acc_id: int) -> str | None:
        async with self._lock:
            acc = await self.db.account(acc_id)
            if not acc:
                return "аккаунт не найден"
            client, v = await self._connect(acc)
            if not client:
                if v and v.account_lost:
                    await self._mark_lost(acc_id, v)
                return v.reason if v else "не подключился"
            await self.db.make_active(acc_id)
            self.active_id = acc_id
            return None

    async def disable(self, acc_id: int) -> None:
        async with self._lock:
            await self.db.set_account_status(acc_id, "disabled", "отключён вручную")
            client = self.clients.pop(acc_id, None)
            if client:
                await _disconnect(client)
            if self.active_id == acc_id:
                self.active_id = None
                new = await self._activate_next()
                await self.notifier.send(f"🔁 Теперь рассылает {acc_label(new)}" if new
                                         else "‼️ Активных аккаунтов нет, рассылка стоит")

    async def restore(self, acc_id: int) -> str | None:
        """Вернуть в резерв (после спамблока, заморозки, ручного отключения)."""
        acc = await self.db.account(acc_id)
        if not acc:
            return "аккаунт не найден"
        client, v = await self._connect(acc)
        if not client:
            return v.reason if v else "не подключился"
        await self.db.set_account_status(acc_id, "reserve")
        async with self._lock:
            await self._ensure_active()
        return None

    async def remove(self, acc_id: int) -> None:
        async with self._lock:
            client = self.clients.pop(acc_id, None)
            if client:
                try:
                    await client.log_out()   # завершаем сессию бота, сам аккаунт не трогаем
                except Exception:
                    await _disconnect(client)
            was_active = self.active_id == acc_id
            await self.db.delete_account(acc_id)
            self.dialogs.pop(acc_id, None)
            if was_active:
                self.active_id = None
                new = await self._activate_next()
                await self.notifier.send(f"🔁 Теперь рассылает {acc_label(new)}" if new
                                         else "‼️ Аккаунтов не осталось, рассылка стоит")

    async def check(self, acc_id: int) -> str:
        acc = await self.db.account(acc_id)
        if not acc:
            return "аккаунт не найден"
        client = self.clients.get(acc_id)
        if not client:
            client, v = await self._connect(acc)
            if not client:
                if v and v.account_lost and acc["status"] in ("active", "reserve"):
                    await self.report_lost(acc_id, v)
                return f"❌ {v.reason if v else 'не подключился'}"
        if acc["status"] not in ("active", "reserve"):
            # проверяем выбывший аккаунт, но в работу не берём, пока его не вернут в резерв
            v = await _probe(client)
            self.clients.pop(acc_id, None)
            await _disconnect(client)
            return "✅ Аккаунт работает. Можно вернуть в запас." if v is None else f"❌ {v.reason}"
        v = await _probe(client)
        if v is None:
            return "✅ Аккаунт в порядке"
        if v.account_lost:
            await self.report_lost(acc_id, v)
        return f"❌ {v.reason}"

    # ================= вход в аккаунт =================
    async def login_start(self, admin_id: int, phone: str) -> None:
        await self.login_cancel(admin_id)
        client = self.new_client()
        await client.connect()
        try:
            sent = await client.send_code_request(phone)
        except Exception:
            await _disconnect(client)
            raise
        self._logins[admin_id] = PendingLogin(client, phone, sent.phone_code_hash)

    async def login_code(self, admin_id: int, code: str):
        """Возвращает строку 'password', если нужен облачный пароль, иначе запись аккаунта."""
        p = self._logins[admin_id]
        try:
            await p.client.sign_in(phone=p.phone, code=code, phone_code_hash=p.code_hash)
        except te.SessionPasswordNeededError:
            return "password"
        return await self._login_finish(admin_id)

    async def login_password(self, admin_id: int, password: str):
        p = self._logins[admin_id]
        await p.client.sign_in(password=password)
        return await self._login_finish(admin_id)

    async def login_cancel(self, admin_id: int) -> None:
        p = self._logins.pop(admin_id, None)
        if p:
            await _disconnect(p.client)

    def login_pending(self, admin_id: int) -> bool:
        return admin_id in self._logins

    async def _login_finish(self, admin_id: int):
        p = self._logins.pop(admin_id)
        return await self._register(p.client, p.phone)

    async def add_session(self, session: str):
        client = self.new_client(session.strip())
        await client.connect()
        if not await client.is_user_authorized():
            await _disconnect(client)
            raise ValueError("сессия недействительна")
        return await self._register(client, "")

    async def _register(self, client: TelegramClient, phone: str):
        me = await client.get_me()
        session = client.session.save()
        acc_id = await self.db.save_account(me.id, phone or (me.phone and f"+{me.phone}") or "",
                                            me.username or "", _full_name(me), session)
        old = self.clients.pop(acc_id, None)
        if old and old is not client:
            await _disconnect(old)
        self.clients[acc_id] = client
        await self._warm(acc_id, client)
        await self._ensure_storage(acc_id, client)
        async with self._lock:
            await self._ensure_active()
        return await self.db.account(acc_id)

    # ================= группы =================
    async def _join(self, client: TelegramClient, link: links.Link) -> JoinResult:
        try:
            if link.kind == "invite":
                try:
                    upd = await client(functions.messages.ImportChatInviteRequest(link.value))
                    chat = upd.chats[0]
                    return JoinResult("joined", utils.get_peer_id(chat), chat.title)
                except te.UserAlreadyParticipantError:
                    inv = await client(functions.messages.CheckChatInviteRequest(link.value))
                    chat = inv.chat
                    return JoinResult("joined", utils.get_peer_id(chat), chat.title)
                except te.InviteRequestSentError:
                    inv = await client(functions.messages.CheckChatInviteRequest(link.value))
                    chat = getattr(inv, "chat", None)
                    return JoinResult("pending", utils.get_peer_id(chat) if chat else None,
                                      getattr(inv, "title", None) or (chat.title if chat else ""))
            ent = await client.get_entity(int(link.value) if link.kind == "id" else link.value)
            if isinstance(ent, types.User):
                raise JoinError("это пользователь, а не группа")
            if isinstance(ent, types.Channel) and ent.left:
                if link.kind == "id":
                    raise JoinError("аккаунт не состоит в группе, нужна ссылка")
                try:
                    await client(functions.channels.JoinChannelRequest(ent))
                except te.InviteRequestSentError:
                    return JoinResult("pending", utils.get_peer_id(ent), ent.title)
            return JoinResult("joined", utils.get_peer_id(ent), ent.title)
        except (te.InviteHashExpiredError, te.InviteHashInvalidError, te.InviteHashEmptyError):
            raise JoinError("ссылка-приглашение недействительна")
        except (te.UsernameNotOccupiedError, te.UsernameInvalidError):
            raise JoinError("такого юзернейма нет")
        except te.ChannelsTooMuchError:
            raise JoinError("аккаунт уже в максимуме групп (500)", group_level=False)
        except (te.ChannelPrivateError, te.UserBannedInChannelError):
            raise JoinError("аккаунт забанен в группе или группа закрыта")
        except te.ChatInvalidError:
            raise JoinError("группа не найдена")

    async def add_group(self, raw: str) -> tuple[int, str, str]:
        """Основной аккаунт вступает и группа добавляется. Возвращает (id, название, статус)."""
        act = self.active()
        if not act:
            raise NoAccount()
        acc_id, client = act
        link = links.parse(raw)
        if not link:
            raise JoinError("не похоже на ссылку или @юзернейм")
        res = await self._join(client, link)
        status = "pending" if (res.status == "pending" and res.chat_id is None) else "ok"
        gid = await self.db.upsert_group(res.chat_id, res.title, link.normalized, status)
        await self.db.set_membership(acc_id, gid, res.status)
        if res.status == "joined":
            await self.db.log_join(acc_id)
            if res.chat_id:
                self.dialogs.setdefault(acc_id, set()).add(res.chat_id)
        return gid, res.title, res.status

    async def import_dialog_groups(self) -> tuple[int, int]:
        """Добавляет все группы, где уже состоит основной аккаунт. Возвращает (новых, без ссылки)."""
        act = self.active()
        if not act:
            raise NoAccount()
        acc_id, client = act
        added = no_link = 0
        async for d in client.iter_dialogs():
            if not d.is_group or d.id == self.cfg.storage_chat_id:
                continue
            if await self.db.group_by_chat(d.id):
                continue
            ent = d.entity
            link = f"@{ent.username}" if getattr(ent, "username", None) else ""
            if not link:
                link = await _invite_link(client, ent)
            gid = await self.db.upsert_group(d.id, d.name or "", link)
            await self.db.set_membership(acc_id, gid, "joined")
            self.dialogs.setdefault(acc_id, set()).add(d.id)
            added += 1
            no_link += not link
        await self.sync_all(max_age=0)   # отметить, в каких из этих групп уже есть запасные
        return added, no_link

    async def ensure_member(self, acc_id: int, client: TelegramClient, g) -> str:
        """Для рассыльщика: joined | pending | nolink | failed:<причина>."""
        if g["chat_id"] in self.dialogs.get(acc_id, set()):
            return "joined"
        # аккаунт могли добавить в группу вручную: сверяем заново, прежде чем просить ссылку
        if g["chat_id"] in await self.refresh_dialogs(acc_id, client):
            return "joined"
        m = await self.db.membership(acc_id, g["id"])
        if m and m["status"] == "pending":
            return "pending"
        link = links.parse(g["link"] or "")
        if not link:
            return "nolink"
        try:
            res = await self._join(client, link)
        except JoinError as e:
            await self.db.set_membership(acc_id, g["id"], "failed", e.reason)
            return f"failed:{e.reason}"
        await self.db.log_join(acc_id)
        await self.db.set_membership(acc_id, g["id"], res.status)
        if res.status == "joined":
            self.dialogs.setdefault(acc_id, set()).add(g["chat_id"])
        return res.status

    def forget_member(self, acc_id: int, chat_id: int) -> None:
        self.dialogs.get(acc_id, set()).discard(chat_id)

    # ================= фоновые циклы =================
    async def health_loop(self) -> None:
        while True:
            await asyncio.sleep(HEALTH_EVERY)
            await self.health_check()

    async def health_check(self) -> None:
        for acc in await self.db.accounts():
            if acc["status"] not in ("active", "reserve"):
                continue
            client = self.clients.get(acc["id"])
            if client is None:
                client, v = await self._connect(acc)
                if v and v.account_lost:
                    await self.report_lost(acc["id"], v)
                if client is None:
                    continue
            v = await _probe(client)
            if v and v.account_lost:
                await self.report_lost(acc["id"], v)
            elif v and v.kind == Kind.NETWORK:
                self.offline[acc["id"]] = v.reason
                try:
                    await client.disconnect()
                    await client.connect()
                    self.offline.pop(acc["id"], None)
                except Exception:
                    pass
        await self.sync_all()
        async with self._lock:
            had = self.active_id
            await self._ensure_active()
            if had is None and self.active_id is not None:
                await self.notifier.send(f"✅ Рассылка снова идёт с {acc_label(await self.db.account(self.active_id))}")

    async def join_loop(self) -> None:
        """Аккаунты потихоньку вступают в группы заранее, чтобы резерв был готов подхватить рассылку."""
        last_pending = 0.0
        while True:
            await asyncio.sleep(20)
            if time.time() - last_pending > PENDING_EVERY:
                last_pending = time.time()
                await self._check_pending()
            if await self.db.setting("prejoin_reserves") != "1":
                continue
            limit = await self.db.setting_int("joins_per_day")
            jmin = await self.db.setting_int("join_delay_min")
            jmax = max(jmin, await self.db.setting_int("join_delay_max"))
            for acc_id, client in list(self.clients.items()):
                if time.time() < self.next_join_at.get(acc_id, 0):
                    continue
                if await self.db.joins_last_day(acc_id) >= limit:
                    continue
                target = None
                for g in await self.db.join_candidates(acc_id):
                    if g["chat_id"] in self.dialogs.get(acc_id, set()):
                        await self.db.set_membership(acc_id, g["id"], "joined")
                        continue
                    target = g
                    break
                if not target:
                    continue
                self.next_join_at[acc_id] = time.time() + random.uniform(jmin, jmax)
                try:
                    res = await self.ensure_member(acc_id, client, target)
                    log.info("Аккаунт %s → %s: %s", acc_id, target["title"], res)
                    if res.startswith("failed") and "максимуме" in res:
                        self.next_join_at[acc_id] = time.time() + 86400
                        await self.notifier.send(f"⚠️ Аккаунт #{acc_id} упёрся в лимит 500 групп",
                                                 key=f"toomuch:{acc_id}", cooldown=86400)
                except Exception as e:
                    v = classify(e)
                    if v.account_lost:
                        await self.report_lost(acc_id, v)
                    elif v.kind == Kind.FLOOD:
                        self.next_join_at[acc_id] = time.time() + v.seconds + 60
                        log.warning("Аккаунт %s: FloodWait на вступление %s с", acc_id, v.seconds)
                    else:
                        await self.db.set_membership(acc_id, target["id"], "failed", v.reason)

    async def _check_pending(self) -> None:
        """Проверяем, не одобрили ли заявки на вступление."""
        for acc_id, client in list(self.clients.items()):
            rows = await self.db.all("SELECT g.* FROM memberships m JOIN groups g ON g.id=m.group_id "
                                     "WHERE m.account_id=? AND m.status='pending'", acc_id)
            for g in rows:
                try:
                    joined_chat = await _pending_approved(client, g)
                except Exception as e:
                    log.info("Проверка заявки %s: %s", g["title"], e)
                    continue
                if joined_chat is None:
                    continue
                chat_id = utils.get_peer_id(joined_chat)
                if g["chat_id"] is None:
                    other = await self.db.group_by_chat(chat_id)
                    if other and other["id"] != g["id"]:
                        await self.db.delete_group(g["id"])  # дубль: группа уже есть
                        await self.db.set_membership(acc_id, other["id"], "joined")
                        continue
                    await self.db.run("UPDATE groups SET chat_id=?, title=?, status='ok' WHERE id=?",
                                      chat_id, joined_chat.title, g["id"])
                await self.db.set_membership(acc_id, g["id"], "joined")
                self.dialogs.setdefault(acc_id, set()).add(chat_id)
                await self.notifier.send(f"✅ Заявку одобрили: {joined_chat.title}", important=False)


async def _pending_approved(client: TelegramClient, g):
    link = links.parse(g["link"] or "")
    if link and link.kind == "invite":
        inv = await client(functions.messages.CheckChatInviteRequest(link.value))
        return inv.chat if isinstance(inv, types.ChatInviteAlready) else None
    if g["chat_id"]:
        ent = await client.get_entity(link.value if link and link.kind == "public" else g["chat_id"])
        if isinstance(ent, types.Channel):
            try:
                await client(functions.channels.GetParticipantRequest(ent, types.InputPeerSelf()))
                return ent
            except te.UserNotParticipantError:
                return None
    return None


async def _invite_link(client: TelegramClient, ent) -> str:
    """Если аккаунт админ с правом приглашать, берем ссылку-приглашение сами."""
    rights = getattr(ent, "admin_rights", None)
    if not (getattr(ent, "creator", False) or (rights and rights.invite_users)):
        return ""
    try:
        inv = await client(functions.messages.ExportChatInviteRequest(peer=ent, title="userbot"))
        parsed = links.parse(inv.link)
        return parsed.normalized if parsed else ""
    except Exception:
        return ""


async def _is_frozen(client: TelegramClient) -> bool:
    try:
        res = await client(functions.help.GetAppConfigRequest(hash=0))
    except Exception:
        return False
    data = _json(getattr(res, "config", None))
    return isinstance(data, dict) and bool(data.get("freeze_since_date"))


async def _probe(client: TelegramClient) -> Verdict | None:
    try:
        if not client.is_connected():
            await client.connect()
        if not await client.is_user_authorized():
            return Verdict(Kind.DEAD, "сессия недействительна (вышли из аккаунта)")
        await client.get_me()
        if await _is_frozen(client):
            return Verdict(Kind.FROZEN, "аккаунт заморожен Telegram")
        return None
    except Exception as e:
        return classify(e)


async def _disconnect(client: TelegramClient) -> None:
    try:
        await client.disconnect()
    except Exception:
        pass
