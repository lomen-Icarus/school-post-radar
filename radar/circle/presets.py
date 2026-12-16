"""Пресеты «Кружочка» в базе: слот 0 — основные настройки, 1–3 — сохранённые варианты."""

from __future__ import annotations

from radar.circle.options import CircleOptions
from radar.db.connection import Database
from radar.utils.timeutil import now_utc, to_iso

DEFAULT_SLOT = 0
SLOTS = (1, 2, 3)


async def load(db: Database, chat_id: int, slot: int) -> CircleOptions | None:
    raw = await db.scalar("SELECT data FROM circle_presets WHERE chat_id = ? AND slot = ?", (chat_id, slot))
    return CircleOptions.from_preset_json(raw) if raw else None


async def load_all(db: Database, chat_id: int) -> dict[int, CircleOptions]:
    rows = await db.fetchall("SELECT slot, data FROM circle_presets WHERE chat_id = ?", (chat_id,))
    return {int(r["slot"]): CircleOptions.from_preset_json(r["data"]) for r in rows}


async def save(db: Database, chat_id: int, slot: int, opts: CircleOptions) -> None:
    await db.execute(
        "INSERT INTO circle_presets (chat_id, slot, data, updated_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(chat_id, slot) DO UPDATE SET data = excluded.data, updated_at = excluded.updated_at",
        (chat_id, slot, opts.to_preset_json(), to_iso(now_utc())),
    )
    await db.commit()


async def delete(db: Database, chat_id: int, slot: int) -> None:
    await db.execute("DELETE FROM circle_presets WHERE chat_id = ? AND slot = ?", (chat_id, slot))
    await db.commit()
