"""Настройки «Вотермарки» в базе: базовое размещение и режим «сразу ставить базовое»."""

from __future__ import annotations

from dataclasses import dataclass, field

from radar.db.connection import Database
from radar.utils.timeutil import now_utc, to_iso
from radar.watermark.engine import WmOptions, base_from_json, base_to_json


@dataclass
class WmPrefs:
    base: WmOptions = field(default_factory=WmOptions)
    auto: bool = False


async def load(db: Database, chat_id: int) -> WmPrefs:
    row = await db.fetchone("SELECT base, auto FROM watermark_settings WHERE chat_id = ?", (chat_id,))
    if not row:
        return WmPrefs()
    return WmPrefs(base=base_from_json(row["base"]), auto=bool(row["auto"]))


async def save(db: Database, chat_id: int, prefs: WmPrefs) -> None:
    await db.execute(
        "INSERT INTO watermark_settings (chat_id, base, auto, updated_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(chat_id) DO UPDATE SET base = excluded.base, auto = excluded.auto, "
        "updated_at = excluded.updated_at",
        (chat_id, base_to_json(prefs.base), int(prefs.auto), to_iso(now_utc())),
    )
    await db.commit()
