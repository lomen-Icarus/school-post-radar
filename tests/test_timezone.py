from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from radar.bot import services
from radar.db import repo
from radar.utils.timeutil import from_iso


async def test_align_timezones_moves_everyone_to_bot_zone(db):
    await repo.upsert_subscriber(db, 1, None, None, "13:00", "Europe/Moscow", "digest")
    await repo.upsert_subscriber(db, 2, None, None, "13:00", "Asia/Yekaterinburg", "digest")
    assert await services.align_timezones(db, "Europe/Moscow") == 1
    sub = await repo.get_subscriber(db, 2)
    assert sub is not None and sub.timezone == "Europe/Moscow"
    nxt = from_iso(sub.next_digest_at).astimezone(ZoneInfo("Europe/Moscow"))
    assert (nxt.hour, nxt.minute) == (13, 0) and nxt > datetime.now(ZoneInfo("UTC"))
    assert await services.align_timezones(db, "Europe/Moscow") == 0  # повторный запуск ничего не трогает
