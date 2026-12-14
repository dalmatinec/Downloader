"""SQLite: аккаунты, группы, слоты, посты, расписание, настройки, журнал."""
from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import aiosqlite

SCHEMA = """
CREATE TABLE IF NOT EXISTS admins (
    user_id   INTEGER PRIMARY KEY,
    name      TEXT,
    added_at  INTEGER
);

CREATE TABLE IF NOT EXISTS accounts (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    tg_id         INTEGER UNIQUE,
    phone         TEXT,
    username      TEXT,
    name          TEXT,
    session       TEXT NOT NULL,
    priority      INTEGER NOT NULL DEFAULT 0,
    -- active | reserve | dead | frozen | limited | disabled
    status        TEXT NOT NULL DEFAULT 'reserve',
    status_reason TEXT,
    status_at     INTEGER,
    added_at      INTEGER
);

CREATE TABLE IF NOT EXISTS groups (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id       INTEGER UNIQUE,          -- NULL, пока заявка на вступление не одобрена
    title         TEXT NOT NULL DEFAULT '',
    link          TEXT NOT NULL DEFAULT '',
    enabled       INTEGER NOT NULL DEFAULT 1,
    -- ok | error | pending
    status        TEXT NOT NULL DEFAULT 'ok',
    last_error    TEXT,
    pause_until   INTEGER NOT NULL DEFAULT 0,
    last_sent_at  INTEGER NOT NULL DEFAULT 0,
    added_at      INTEGER
);

CREATE TABLE IF NOT EXISTS memberships (
    account_id  INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    group_id    INTEGER NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
    -- joined | pending | failed | kicked | left
    status      TEXT NOT NULL,
    note        TEXT,
    updated_at  INTEGER,
    PRIMARY KEY (account_id, group_id)
);

CREATE TABLE IF NOT EXISTS joins_log (
    account_id INTEGER NOT NULL,
    ts         INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS slots (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT NOT NULL,
    interval_min  INTEGER NOT NULL DEFAULT 60,
    enabled       INTEGER NOT NULL DEFAULT 0,
    created_at    INTEGER
);

CREATE TABLE IF NOT EXISTS posts (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    slot_id      INTEGER NOT NULL REFERENCES slots(id) ON DELETE CASCADE,
    storage_ids  TEXT NOT NULL,            -- JSON-список id сообщений в канале-хранилище
    kind         TEXT NOT NULL DEFAULT '',
    preview      TEXT NOT NULL DEFAULT '',
    source       TEXT NOT NULL DEFAULT '',
    position     INTEGER NOT NULL DEFAULT 0,
    created_at   INTEGER
);

CREATE TABLE IF NOT EXISTS slot_groups (
    slot_id     INTEGER NOT NULL REFERENCES slots(id) ON DELETE CASCADE,
    group_id    INTEGER NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
    next_run    INTEGER NOT NULL DEFAULT 0,
    post_idx    INTEGER NOT NULL DEFAULT 0,
    last_sent   INTEGER NOT NULL DEFAULT 0,
    sent_count  INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (slot_id, group_id)
);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS stats (
    day     TEXT PRIMARY KEY,
    sent    INTEGER NOT NULL DEFAULT 0,
    failed  INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS events (
    id    INTEGER PRIMARY KEY AUTOINCREMENT,
    ts    INTEGER NOT NULL,
    text  TEXT NOT NULL
);
"""

DEFAULT_SETTINGS: dict[str, str] = {
    "paused": "0",               # общая пауза рассылки
    "send_delay_min": "20",      # пауза между любыми двумя отправками, сек
    "send_delay_max": "45",
    "group_gap": "90",           # не чаще одного поста в одну группу раз в N сек (если она в нескольких слотах)
    "join_delay_min": "120",     # пауза между вступлениями в группы, сек
    "join_delay_max": "300",
    "joins_per_day": "15",       # лимит вступлений на аккаунт в сутки
    "prejoin_reserves": "1",     # резервы заранее вступают в группы
    "notify_errors": "1",        # слать уведомления об ошибках групп
    "error_pause_hours": "6",    # на сколько выключать группу после ошибки
}


def now() -> int:
    return int(time.time())


class DB:
    def __init__(self, path: Path, tz: ZoneInfo):
        self.path = path
        self.tz = tz
        self.conn: aiosqlite.Connection | None = None

    # ---------- служебное ----------
    async def connect(self) -> None:
        self.conn = await aiosqlite.connect(self.path)
        self.conn.row_factory = aiosqlite.Row
        await self.conn.execute("PRAGMA journal_mode=WAL")
        await self.conn.execute("PRAGMA foreign_keys=ON")
        await self.conn.executescript(SCHEMA)
        await self._migrate()
        for k, v in DEFAULT_SETTINGS.items():
            await self.conn.execute("INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)", (k, v))
        await self.conn.commit()

    async def _migrate(self) -> None:
        cols = {r[1] for r in await self.all("PRAGMA table_info(slot_groups)")}
        for name, ddl in (("last_status", "TEXT"), ("last_error", "TEXT"), ("last_try", "INTEGER NOT NULL DEFAULT 0")):
            if name not in cols:
                await self.conn.execute(f"ALTER TABLE slot_groups ADD COLUMN {name} {ddl}")

    async def close(self) -> None:
        if self.conn:
            await self.conn.close()

    async def one(self, sql: str, *args) -> aiosqlite.Row | None:
        async with self.conn.execute(sql, args) as cur:
            return await cur.fetchone()

    async def all(self, sql: str, *args) -> list[aiosqlite.Row]:
        async with self.conn.execute(sql, args) as cur:
            return list(await cur.fetchall())

    async def run(self, sql: str, *args) -> int:
        cur = await self.conn.execute(sql, args)
        await self.conn.commit()
        return cur.lastrowid

    async def scalar(self, sql: str, *args):
        row = await self.one(sql, *args)
        return row[0] if row else None

    def today(self) -> str:
        return datetime.now(self.tz).strftime("%Y-%m-%d")

    def day_start(self) -> int:
        d = datetime.now(self.tz).replace(hour=0, minute=0, second=0, microsecond=0)
        return int(d.timestamp())

    # ---------- настройки ----------
    async def settings(self) -> dict[str, str]:
        return {r["key"]: r["value"] for r in await self.all("SELECT key, value FROM settings")}

    async def setting(self, key: str) -> str:
        v = await self.scalar("SELECT value FROM settings WHERE key=?", key)
        return v if v is not None else DEFAULT_SETTINGS.get(key, "")

    async def setting_int(self, key: str) -> int:
        try:
            return int(await self.setting(key))
        except ValueError:
            return int(DEFAULT_SETTINGS[key])

    async def set_setting(self, key: str, value) -> None:
        await self.run("INSERT INTO settings(key, value) VALUES (?, ?) "
                       "ON CONFLICT(key) DO UPDATE SET value=excluded.value", key, str(value))

    # ---------- админы ----------
    async def admins(self) -> list[aiosqlite.Row]:
        return await self.all("SELECT * FROM admins ORDER BY added_at")

    async def admin_ids(self) -> set[int]:
        return {r["user_id"] for r in await self.admins()}

    async def is_admin(self, user_id: int) -> bool:
        return await self.one("SELECT 1 FROM admins WHERE user_id=?", user_id) is not None

    async def add_admin(self, user_id: int, name: str = "") -> None:
        await self.run("INSERT OR REPLACE INTO admins(user_id, name, added_at) VALUES (?, ?, ?)",
                       user_id, name, now())

    async def remove_admin(self, user_id: int) -> None:
        await self.run("DELETE FROM admins WHERE user_id=?", user_id)

    # ---------- журнал и статистика ----------
    async def add_event(self, text: str) -> None:
        await self.run("INSERT INTO events(ts, text) VALUES (?, ?)", now(), text)
        await self.run("DELETE FROM events WHERE id <= (SELECT MAX(id) FROM events) - 500")

    async def events(self, limit: int = 20) -> list[aiosqlite.Row]:
        return await self.all("SELECT * FROM events ORDER BY id DESC LIMIT ?", limit)

    async def inc_stat(self, field: str) -> None:
        assert field in ("sent", "failed")
        await self.run(f"INSERT INTO stats(day, {field}) VALUES (?, 1) "
                       f"ON CONFLICT(day) DO UPDATE SET {field}={field}+1", self.today())

    async def stats_today(self) -> tuple[int, int]:
        row = await self.one("SELECT sent, failed FROM stats WHERE day=?", self.today())
        return (row["sent"], row["failed"]) if row else (0, 0)

    # ---------- аккаунты ----------
    async def accounts(self) -> list[aiosqlite.Row]:
        return await self.all("SELECT * FROM accounts ORDER BY priority, id")

    async def account(self, acc_id: int) -> aiosqlite.Row | None:
        return await self.one("SELECT * FROM accounts WHERE id=?", acc_id)

    async def account_by_tg(self, tg_id: int) -> aiosqlite.Row | None:
        return await self.one("SELECT * FROM accounts WHERE tg_id=?", tg_id)

    async def save_account(self, tg_id: int, phone: str, username: str, name: str, session: str) -> int:
        """Новый аккаунт встаёт в конец очереди резервов. Повторный вход обновляет сессию."""
        existing = await self.account_by_tg(tg_id)
        if existing:
            await self.run("UPDATE accounts SET phone=?, username=?, name=?, session=?, status='reserve', "
                           "status_reason=NULL, status_at=? WHERE id=?",
                           phone or existing["phone"], username, name, session, now(), existing["id"])
            return existing["id"]
        prio = (await self.scalar("SELECT COALESCE(MAX(priority), 0) FROM accounts")) + 1
        return await self.run(
            "INSERT INTO accounts(tg_id, phone, username, name, session, priority, status, added_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 'reserve', ?)", tg_id, phone, username, name, session, prio, now())

    async def update_account_profile(self, acc_id: int, username: str, name: str) -> None:
        await self.run("UPDATE accounts SET username=?, name=? WHERE id=?", username, name, acc_id)

    async def set_account_status(self, acc_id: int, status: str, reason: str | None = None) -> None:
        await self.run("UPDATE accounts SET status=?, status_reason=?, status_at=? WHERE id=?",
                       status, reason, now(), acc_id)

    async def make_active(self, acc_id: int) -> None:
        await self.conn.execute("UPDATE accounts SET status='reserve' WHERE status='active' AND id<>?", (acc_id,))
        await self.conn.execute("UPDATE accounts SET status='active', status_reason=NULL, status_at=? WHERE id=?",
                                (now(), acc_id))
        await self.conn.commit()

    async def move_account(self, acc_id: int, direction: int) -> None:
        accs = await self.accounts()
        ids = [a["id"] for a in accs]
        if acc_id not in ids:
            return
        i = ids.index(acc_id)
        j = i + direction
        if not 0 <= j < len(ids):
            return
        ids[i], ids[j] = ids[j], ids[i]
        for prio, aid in enumerate(ids, 1):
            await self.conn.execute("UPDATE accounts SET priority=? WHERE id=?", (prio, aid))
        await self.conn.commit()

    async def delete_account(self, acc_id: int) -> None:
        await self.run("DELETE FROM accounts WHERE id=?", acc_id)

    # ---------- группы ----------
    async def groups(self) -> list[aiosqlite.Row]:
        return await self.all("SELECT * FROM groups ORDER BY title COLLATE NOCASE, id")

    async def group(self, gid: int) -> aiosqlite.Row | None:
        return await self.one("SELECT * FROM groups WHERE id=?", gid)

    async def group_by_chat(self, chat_id: int) -> aiosqlite.Row | None:
        return await self.one("SELECT * FROM groups WHERE chat_id=?", chat_id)

    async def group_by_link(self, link: str) -> aiosqlite.Row | None:
        if not link:
            return None
        return await self.one("SELECT * FROM groups WHERE link=? COLLATE NOCASE", link)

    async def upsert_group(self, chat_id: int | None, title: str, link: str, status: str = "ok") -> int:
        """Возвращает id группы. Ищет по chat_id, потом по ссылке."""
        row = (await self.group_by_chat(chat_id)) if chat_id else None
        row = row or await self.group_by_link(link)
        if row:
            await self.run("UPDATE groups SET chat_id=COALESCE(?, chat_id), title=?, "
                           "link=CASE WHEN ?<>'' THEN ? ELSE link END, "
                           "status=CASE WHEN status='pending' THEN ? ELSE status END WHERE id=?",
                           chat_id, title or row["title"], link, link, status, row["id"])
            return row["id"]
        return await self.run("INSERT INTO groups(chat_id, title, link, status, added_at) VALUES (?, ?, ?, ?, ?)",
                              chat_id, title, link, status, now())

    async def set_group_link(self, gid: int, link: str) -> None:
        await self.run("UPDATE groups SET link=? WHERE id=?", link, gid)

    async def set_group_enabled(self, gid: int, enabled: bool) -> None:
        await self.run("UPDATE groups SET enabled=? WHERE id=?", int(enabled), gid)

    async def set_group_error(self, gid: int, error: str, pause_sec: int) -> None:
        await self.run("UPDATE groups SET status='error', last_error=?, pause_until=? WHERE id=?",
                       error, now() + pause_sec, gid)

    async def clear_group_error(self, gid: int) -> None:
        await self.run("UPDATE groups SET status='ok', last_error=NULL, pause_until=0 "
                       "WHERE id=? AND status<>'pending'", gid)

    async def pause_group(self, gid: int, until: int) -> None:
        await self.run("UPDATE groups SET pause_until=MAX(pause_until, ?) WHERE id=?", until, gid)

    async def delete_group(self, gid: int) -> None:
        await self.run("DELETE FROM groups WHERE id=?", gid)

    async def pending_groups(self) -> list[aiosqlite.Row]:
        return await self.all("SELECT * FROM groups WHERE status='pending'")

    # ---------- участие аккаунтов в группах ----------
    async def set_membership(self, acc_id: int, gid: int, status: str, note: str | None = None) -> None:
        await self.run("INSERT INTO memberships(account_id, group_id, status, note, updated_at) VALUES (?, ?, ?, ?, ?) "
                       "ON CONFLICT(account_id, group_id) DO UPDATE SET status=excluded.status, "
                       "note=excluded.note, updated_at=excluded.updated_at", acc_id, gid, status, note, now())

    async def membership(self, acc_id: int, gid: int) -> aiosqlite.Row | None:
        return await self.one("SELECT * FROM memberships WHERE account_id=? AND group_id=?", acc_id, gid)

    async def group_memberships(self, gid: int) -> list[aiosqlite.Row]:
        return await self.all("SELECT m.*, a.username, a.name, a.phone, a.status AS acc_status "
                              "FROM memberships m JOIN accounts a ON a.id=m.account_id "
                              "WHERE m.group_id=? ORDER BY a.priority", gid)

    async def joined_count(self, acc_id: int) -> int:
        return await self.scalar("SELECT COUNT(*) FROM memberships WHERE account_id=? AND status='joined'", acc_id)

    async def join_candidates(self, acc_id: int, limit: int = 50) -> list[aiosqlite.Row]:
        """Группы, куда аккаунту стоит вступить: включены, есть ссылка, ещё не вступал
        (неудачные попытки повторяем через сутки)."""
        return await self.all(
            "SELECT g.* FROM groups g LEFT JOIN memberships m ON m.group_id=g.id AND m.account_id=? "
            "WHERE g.enabled=1 AND g.chat_id IS NOT NULL AND g.link<>'' "
            "AND (m.status IS NULL OR m.status='left' OR (m.status='failed' AND m.updated_at < ?)) "
            "ORDER BY g.id LIMIT ?", acc_id, now() - 86400, limit)

    async def log_join(self, acc_id: int) -> None:
        await self.run("INSERT INTO joins_log(account_id, ts) VALUES (?, ?)", acc_id, now())
        await self.run("DELETE FROM joins_log WHERE ts < ?", now() - 3 * 86400)

    async def joins_last_day(self, acc_id: int) -> int:
        return await self.scalar("SELECT COUNT(*) FROM joins_log WHERE account_id=? AND ts > ?",
                                 acc_id, now() - 86400)

    # ---------- слоты ----------
    async def slots(self) -> list[aiosqlite.Row]:
        return await self.all(
            "SELECT s.*, "
            "(SELECT COUNT(*) FROM posts p WHERE p.slot_id=s.id) AS posts_count, "
            "(SELECT COUNT(*) FROM slot_groups sg WHERE sg.slot_id=s.id) AS groups_count "
            "FROM slots s ORDER BY s.id")

    async def slot(self, sid: int) -> aiosqlite.Row | None:
        return await self.one(
            "SELECT s.*, "
            "(SELECT COUNT(*) FROM posts p WHERE p.slot_id=s.id) AS posts_count, "
            "(SELECT COUNT(*) FROM slot_groups sg WHERE sg.slot_id=s.id) AS groups_count, "
            "(SELECT COALESCE(SUM(sent_count), 0) FROM slot_groups sg WHERE sg.slot_id=s.id) AS sent_total, "
            "(SELECT MIN(MAX(sg.next_run, g.pause_until)) FROM slot_groups sg JOIN groups g ON g.id=sg.group_id "
            "  WHERE sg.slot_id=s.id AND g.enabled=1 AND g.status<>'pending' AND g.chat_id IS NOT NULL) AS next_run "
            "FROM slots s WHERE s.id=?", sid)

    async def create_slot(self, name: str, interval_min: int = 60) -> int:
        return await self.run("INSERT INTO slots(name, interval_min, created_at) VALUES (?, ?, ?)",
                              name, interval_min, now())

    async def rename_slot(self, sid: int, name: str) -> None:
        await self.run("UPDATE slots SET name=? WHERE id=?", name, sid)

    async def set_slot_interval(self, sid: int, minutes: int) -> None:
        await self.run("UPDATE slots SET interval_min=? WHERE id=?", minutes, sid)
        # пересчитываем расписание от последней отправки
        await self.run("UPDATE slot_groups SET next_run=CASE WHEN last_sent>0 THEN last_sent+? ELSE next_run END "
                       "WHERE slot_id=?", minutes * 60, sid)

    async def set_slot_enabled(self, sid: int, enabled: bool) -> None:
        await self.run("UPDATE slots SET enabled=? WHERE id=?", int(enabled), sid)

    async def slot_send_now(self, sid: int) -> None:
        await self.run("UPDATE slot_groups SET next_run=0 WHERE slot_id=?", sid)

    async def delete_slot(self, sid: int) -> None:
        await self.run("DELETE FROM slots WHERE id=?", sid)

    async def slot_group_ids(self, sid: int) -> set[int]:
        return {r["group_id"] for r in await self.all("SELECT group_id FROM slot_groups WHERE slot_id=?", sid)}

    async def set_slot_group(self, sid: int, gid: int, on: bool) -> None:
        if on:
            await self.run("INSERT OR IGNORE INTO slot_groups(slot_id, group_id, next_run) VALUES (?, ?, 0)", sid, gid)
        else:
            await self.run("DELETE FROM slot_groups WHERE slot_id=? AND group_id=?", sid, gid)

    async def slots_of_group(self, gid: int) -> list[aiosqlite.Row]:
        return await self.all("SELECT s.* FROM slots s JOIN slot_groups sg ON sg.slot_id=s.id "
                              "WHERE sg.group_id=? ORDER BY s.id", gid)

    # ---------- посты ----------
    async def posts(self, sid: int) -> list[aiosqlite.Row]:
        return await self.all("SELECT * FROM posts WHERE slot_id=? ORDER BY position, id", sid)

    async def post(self, pid: int) -> aiosqlite.Row | None:
        return await self.one("SELECT * FROM posts WHERE id=?", pid)

    async def add_post(self, sid: int, storage_ids: list[int], kind: str, preview: str, source: str) -> int:
        pos = (await self.scalar("SELECT COALESCE(MAX(position), 0) FROM posts WHERE slot_id=?", sid)) + 1
        return await self.run("INSERT INTO posts(slot_id, storage_ids, kind, preview, source, position, created_at) "
                              "VALUES (?, ?, ?, ?, ?, ?, ?)",
                              sid, json.dumps(storage_ids), kind, preview, source, pos, now())

    async def replace_post(self, pid: int, storage_ids: list[int], kind: str, preview: str, source: str) -> None:
        await self.run("UPDATE posts SET storage_ids=?, kind=?, preview=?, source=?, created_at=? WHERE id=?",
                       json.dumps(storage_ids), kind, preview, source, now(), pid)

    async def delete_post(self, pid: int) -> None:
        await self.run("DELETE FROM posts WHERE id=?", pid)

    async def move_post(self, pid: int, direction: int) -> None:
        p = await self.post(pid)
        if not p:
            return
        ids = [r["id"] for r in await self.posts(p["slot_id"])]
        i = ids.index(pid)
        j = i + direction
        if not 0 <= j < len(ids):
            return
        ids[i], ids[j] = ids[j], ids[i]
        for pos, x in enumerate(ids, 1):
            await self.conn.execute("UPDATE posts SET position=? WHERE id=?", (pos, x))
        await self.conn.commit()

    # ---------- расписание ----------
    _DUE_WHERE = (
        "s.enabled=1 AND g.enabled=1 AND g.chat_id IS NOT NULL AND g.status<>'pending' "
        "AND g.pause_until<=:now AND g.last_sent_at<=:now-:gap "
        "AND EXISTS (SELECT 1 FROM posts p WHERE p.slot_id=s.id)"
    )

    async def due_job(self, gap: int) -> aiosqlite.Row | None:
        t = now()
        async with self.conn.execute(
            "SELECT sg.slot_id, sg.group_id, sg.post_idx, s.name AS slot_name, s.interval_min, "
            "g.chat_id, g.title, g.link, g.status AS group_status "
            "FROM slot_groups sg JOIN slots s ON s.id=sg.slot_id JOIN groups g ON g.id=sg.group_id "
            f"WHERE sg.next_run<=:now AND {self._DUE_WHERE} ORDER BY sg.next_run LIMIT 1",
            {"now": t, "gap": gap},
        ) as cur:
            return await cur.fetchone()

    async def next_due_at(self) -> int | None:
        """Когда наступит ближайшая отправка (с учётом пауз групп)."""
        return await self.scalar(
            "SELECT MIN(MAX(sg.next_run, g.pause_until)) FROM slot_groups sg "
            "JOIN slots s ON s.id=sg.slot_id JOIN groups g ON g.id=sg.group_id "
            "WHERE s.enabled=1 AND g.enabled=1 AND g.chat_id IS NOT NULL AND g.status<>'pending' "
            "AND EXISTS (SELECT 1 FROM posts p WHERE p.slot_id=s.id)")

    async def mark_sent(self, sid: int, gid: int, interval_min: int) -> None:
        t = now()
        await self.conn.execute(
            "UPDATE slot_groups SET next_run=?, post_idx=post_idx+1, last_sent=?, sent_count=sent_count+1, "
            "last_status='sent', last_error=NULL, last_try=? "
            "WHERE slot_id=? AND group_id=?", (t + interval_min * 60, t, t, sid, gid))
        await self.conn.execute("UPDATE groups SET last_sent_at=? WHERE id=?", (t, gid))
        await self.conn.commit()

    async def set_sg_status(self, sid: int, gid: int, status: str, error: str | None = None) -> None:
        """Итог последней попытки для пары слот+группа: sent | deleted | wait | error."""
        await self.run("UPDATE slot_groups SET last_status=?, last_error=?, last_try=? WHERE slot_id=? AND group_id=?",
                       status, error, now(), sid, gid)

    async def slot_report(self, sid: int) -> list[aiosqlite.Row]:
        return await self.all(
            "SELECT sg.*, g.title, g.link, g.enabled, g.chat_id, g.status AS gstatus, g.last_error AS gerror, "
            "g.pause_until FROM slot_groups sg JOIN groups g ON g.id=sg.group_id "
            "WHERE sg.slot_id=? ORDER BY g.title COLLATE NOCASE", sid)

    async def retry_slot_problems(self, sid: int) -> int:
        """Сбросить ошибки групп слота и отправить в них заново. Возвращает число групп."""
        rows = await self.all(
            "SELECT g.id FROM slot_groups sg JOIN groups g ON g.id=sg.group_id WHERE sg.slot_id=? "
            "AND (g.status='error' OR g.pause_until>? OR sg.last_status IN ('error','deleted','wait'))", sid, now())
        for r in rows:
            await self.conn.execute("UPDATE groups SET status='ok', last_error=NULL, pause_until=0 "
                                    "WHERE id=? AND status<>'pending'", (r["id"],))
            await self.conn.execute("UPDATE memberships SET status='left' WHERE group_id=? "
                                    "AND status IN ('failed','kicked')", (r["id"],))
            await self.conn.execute("UPDATE slot_groups SET next_run=0 WHERE slot_id=? AND group_id=?", (sid, r["id"]))
        await self.conn.commit()
        return len(rows)

    async def postpone(self, sid: int, gid: int, seconds: int, skip_post: bool = False) -> None:
        await self.run("UPDATE slot_groups SET next_run=?, post_idx=post_idx+? WHERE slot_id=? AND group_id=?",
                       now() + seconds, int(skip_post), sid, gid)

    async def group_last_sent(self, gid: int) -> int:
        return await self.scalar("SELECT COALESCE(MAX(last_sent), 0) FROM slot_groups WHERE group_id=?", gid)
