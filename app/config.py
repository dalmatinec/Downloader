"""Настройки из .env. Всё, что меняется на лету, хранится в БД и правится в админке."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv


@dataclass(frozen=True)
class Config:
    bot_token: str
    api_id: int
    api_hash: str
    owner_ids: frozenset[int]
    storage_chat_id: int  # 0, пока канал-хранилище не настроен
    data_dir: Path
    tz: ZoneInfo

    @property
    def db_path(self) -> Path:
        return self.data_dir / "bot.db"


def _ids(raw: str) -> frozenset[int]:
    out = set()
    for part in raw.replace(";", ",").split(","):
        part = part.strip()
        if part.lstrip("-").isdigit():
            out.add(int(part))
    return frozenset(out)


def load() -> Config:
    load_dotenv()
    missing = [k for k in ("BOT_TOKEN", "API_ID", "API_HASH", "OWNER_IDS") if not os.getenv(k)]
    if missing:
        raise SystemExit(f"Заполни в .env: {', '.join(missing)}")
    data_dir = Path(os.getenv("DATA_DIR", "data"))
    data_dir.mkdir(parents=True, exist_ok=True)
    storage = os.getenv("STORAGE_CHAT_ID", "").strip()
    return Config(
        bot_token=os.environ["BOT_TOKEN"].strip(),
        api_id=int(os.environ["API_ID"]),
        api_hash=os.environ["API_HASH"].strip(),
        owner_ids=_ids(os.environ["OWNER_IDS"]),
        storage_chat_id=int(storage) if storage.lstrip("-").isdigit() else 0,
        data_dir=data_dir,
        tz=ZoneInfo(os.getenv("TZ_NAME", "Asia/Almaty")),
    )
