"""Учёт расхода лимита VK API: сколько запросов бот сделал за текущий период лимита.

VK с 07.09.2026 ограничивает число вызовов API для аккаунта в Кабинете для бизнеса VK ID
(10 000 в месяц без верификации бизнес-профиля). Остаток VK через API не сообщает, поэтому бот
считает свои запросы сам. Период — календарный месяц (или сутки, VK_API_LIMIT_PERIOD=day)
в часовом поясе TIMEZONE; когда именно VK обнуляет лимит, в документации не указано.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from radar.config import Settings
from radar.db.connection import Database
from radar.utils.timeutil import now_utc, to_iso
from radar.vk.client import RequestHook

RATE_LIMIT_ERROR = 29  # «Достигнут количественный лимит на вызов метода»
MONTHS = [
    "январь", "февраль", "март", "апрель", "май", "июнь",
    "июль", "август", "сентябрь", "октябрь", "ноябрь", "декабрь",
]  # fmt: skip


@dataclass
class VkUsage:
    period: str
    label: str  # «декабрь» / «сегодня»
    requests: int
    methods: int
    rate_limited: int
    limit: int

    @property
    def percent(self) -> int:
        return min(100, round(self.requests * 100 / self.limit)) if self.limit else 0


def period_key(settings: Settings, when: datetime | None = None) -> tuple[str, str]:
    local = (when or now_utc()).astimezone(ZoneInfo(settings.timezone))
    if settings.vk_api_limit_period == "day":
        return f"{local:%Y-%m-%d}", "сегодня"
    return f"{local:%Y-%m}", MONTHS[local.month - 1]


async def record(db: Database, period: str, methods: int, error: int | None) -> None:
    await db.execute(
        "INSERT INTO vk_usage (period, requests, methods, rate_limited, updated_at) VALUES (?, 1, ?, ?, ?) "
        "ON CONFLICT(period) DO UPDATE SET requests = requests + 1, methods = methods + excluded.methods, "
        "rate_limited = rate_limited + excluded.rate_limited, updated_at = excluded.updated_at",
        (period, methods, 1 if error == RATE_LIMIT_ERROR else 0, to_iso(now_utc())),
    )
    await db.commit()


def recorder(db: Database, settings: Settings) -> RequestHook:
    """Хук для VkClient.on_request: каждый ответ VK API — +1 к счётчику текущего периода."""

    async def on_request(method: str, methods: int, error: int | None) -> None:
        await record(db, period_key(settings)[0], methods, error)

    return on_request


async def current(db: Database, settings: Settings) -> VkUsage:
    period, label = period_key(settings)
    row = await db.fetchone("SELECT * FROM vk_usage WHERE period = ?", (period,))
    row = row or {}
    return VkUsage(
        period=period,
        label=label,
        requests=int(row.get("requests", 0)),
        methods=int(row.get("methods", 0)),
        rate_limited=int(row.get("rate_limited", 0)),
        limit=settings.vk_api_limit,
    )


def usage_line(u: VkUsage) -> str:
    """«VK API: использовано 1 234 из 10 000 (декабрь)» и предупреждения."""
    line = f"VK API: использовано {_num(u.requests)} из {_num(u.limit)} ({u.label})"
    if u.methods > u.requests:
        line += f", методов внутри запросов: {_num(u.methods)}"
    if u.rate_limited:
        line = "⛔️ " + line + " · VK ответил «лимит исчерпан»"
    elif u.percent >= 80:
        line = "⚠️ " + line
    return line


def _num(n: int) -> str:
    return f"{n:,}".replace(",", " ")
