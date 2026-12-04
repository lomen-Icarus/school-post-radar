"""Счётчик расхода лимита VK API в главном меню и статусе."""

from __future__ import annotations

from datetime import UTC, datetime

import httpx

from radar.bot import services
from radar.config import Settings
from radar.vk import usage
from radar.vk.client import VkClient
from tests.conftest import make_post
from tests.test_feed import _sub


async def test_every_vk_response_is_counted(db, settings, fake_vk):
    fake_vk.error_6_once = True  # повтор после «слишком часто» — тоже запрос
    fake_vk.walls[-1] = [make_post(-1, 1, "a")]
    fake_vk.walls[-2] = [make_post(-2, 2, "b")]
    fake_vk.walls[-3] = {"error_code": 29, "error_msg": "Rate limit reached"}
    client = VkClient("t", rps=1000, http=httpx.AsyncClient(transport=fake_vk.transport()), use_execute=True)
    client.on_request = usage.recorder(db, settings)
    await client.wall_get(-1)  # 2 запроса: ошибка 6 и повтор
    await client.wall_get_many([-1, -2], batch_size=25)  # 1 execute с 2 вложенными wall.get
    no_retry = VkClient("t", rps=1000, max_retries=0, http=httpx.AsyncClient(transport=fake_vk.transport()))
    no_retry.on_request = client.on_request
    await no_retry.wall_get(-3)  # ошибка 29
    await no_retry.close()
    u = await usage.current(db, settings)
    assert (u.requests, u.methods, u.rate_limited) == (4, 5, 1)
    line = usage.usage_line(u)
    assert line.startswith("⛔️ VK API: использовано 4 из 10 000") and "методов внутри запросов: 5" in line
    await client.close()


async def test_network_failures_are_not_counted(db, settings):
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    client = VkClient(
        "t", rps=1000, max_retries=0, http=httpx.AsyncClient(transport=httpx.MockTransport(boom))
    )
    client.on_request = usage.recorder(db, settings)
    res = await client.wall_get(-1)
    assert res.error is not None
    assert (await usage.current(db, settings)).requests == 0
    await client.close()


def test_period_is_local_month_or_day(tmp_path):
    month = Settings(DB_PATH=str(tmp_path / "a.sqlite"), TIMEZONE="Europe/Moscow")
    # 30 ноября 22:30 UTC — в Москве уже 1 декабря
    assert usage.period_key(month, datetime(2026, 11, 30, 22, 30, tzinfo=UTC)) == ("2026-12", "декабрь")
    day = Settings(DB_PATH=str(tmp_path / "b.sqlite"), TIMEZONE="Europe/Moscow", VK_API_LIMIT_PERIOD="day")
    assert usage.period_key(day, datetime(2026, 11, 30, 22, 30, tzinfo=UTC)) == ("2026-12-01", "сегодня")


async def test_usage_on_main_screen_with_warning(db, settings):
    sub = await _sub(db)
    period, _ = usage.period_key(settings)
    screen = await services.main_screen(db, sub, settings=settings)
    assert "VK API: использовано 0 из 10 000" in screen.text
    for _ in range(8_100):
        await db.execute(
            "INSERT INTO vk_usage (period, requests, methods, rate_limited, updated_at) VALUES (?, 1, 1, 0, '') "
            "ON CONFLICT(period) DO UPDATE SET requests = requests + 1, methods = methods + 1",
            (period,),
        )
    await db.commit()
    screen = await services.main_screen(db, sub, settings=settings)
    assert "⚠️ VK API: использовано 8 100 из 10 000" in screen.text
