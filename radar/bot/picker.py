"""Подборка постов по параметрам: накопленное (ещё не отправленное) и уже отправленное.

Параметры подборки целиком хранятся в callback_data кнопок (PickCb), поэтому экран не зависит от
состояния в памяти и одинаково работает в Telegram и MAX.
"""

from __future__ import annotations

from datetime import timedelta
from html import escape

from radar.bot.callbacks import PickCb
from radar.bot.formatting import municipality_label
from radar.bot.texts import FORMAT_LABELS, KIND_LABELS
from radar.classify import grades
from radar.config import Settings
from radar.db import repo
from radar.db.connection import Database
from radar.registry.municipalities import MUNICIPALITIES
from radar.utils.timeutil import now_utc

KINDS: list[str] = list(KIND_LABELS)  # порядок битов маски типов
ALL_KINDS = (1 << len(KINDS)) - 1
REGION_IDS: list[str] = [m.municipality_id for m in MUNICIPALITIES]  # порядок битов маски территорий
ALL_REGIONS = (1 << len(REGION_IDS)) - 1

PERIODS: list[tuple[int, str]] = [
    (1, "за сутки"),
    (3, "за 3 дня"),
    (7, "за неделю"),
    (30, "за месяц"),
    (0, "за всё время"),
]
FORMATS = {"c": "cards", "l": "list", "k": "links"}
FORMAT_CODES = {v: k for k, v in FORMATS.items()}
SORTS: list[tuple[str, str]] = [
    ("n", "сначала новые"),
    ("o", "сначала старые"),
    ("r", "по территориям"),
    ("t", "по типу"),
]
SIZES: list[tuple[int, str]] = [(0, "Все"), (5, "По 5"), (10, "По 10")]
FLOW_TITLES = {"n": "📤 Накопленное", "h": "🗂 Уже отправленное"}
CARDS_LIMIT = 30  # карточек за раз: больше — уже спам, для крупных подборок есть список
LIST_LIMIT = 300
FETCH_LIMIT = 2000


# -------------------------------------------------------------- маски
def kinds_mask(kinds: set[str] | frozenset[str]) -> int:
    return sum(1 << i for i, k in enumerate(KINDS) if k in kinds)


def mask_kinds(mask: int) -> set[str]:
    return {k for i, k in enumerate(KINDS) if mask >> i & 1}


def regions_mask(ids: set[str]) -> int:
    return sum(1 << i for i, m in enumerate(REGION_IDS) if m in ids)


def mask_regions(mask: int) -> set[str]:
    return {m for i, m in enumerate(REGION_IDS) if mask >> i & 1}


def candidate_kind(c: repo.Candidate) -> str:
    return c.kind if c.kind in KIND_LABELS else "other"


def candidate_text(c: repo.Candidate) -> str:
    """Всё, где может быть указан класс: заголовок, пересказ, ученики и сам текст поста."""
    return "\n".join(x for x in (c.headline, c.summary, *c.students, c.text) if x)


def grades_ok(c: repo.Candidate, excluded: frozenset[int] | set[int]) -> bool:
    """Фильтр «Классы»: пост без класса проходит; с классами — если хоть один из них включён."""
    return grades.passes(candidate_text(c), excluded)


# ------------------------------------------------------------ подборка
async def default_pick(db: Database, sub: repo.Subscriber, flow: str) -> PickCb:
    """Стартовые параметры — как на главном экране: типы, территории и формат подписчика."""
    enabled = await repo.enabled_region_ids(db, sub.profile_id)
    return PickCb(
        f=flow,
        k=kinds_mask(set(KINDS) - sub.excluded_kinds),
        p=7,
        o=FORMAT_CODES.get(sub.feed_format, "c"),
        r=regions_mask(enabled),
        s="n" if flow == "h" else "o",
    )


def with_(pick: PickCb, **changes: object) -> PickCb:
    data = pick.model_dump()
    data.update(changes)
    return PickCb(**data)


def matches(c: repo.Candidate, kinds: set[str], regions: set[str], all_regions: bool) -> bool:
    if candidate_kind(c) not in kinds:
        return False
    if not c.municipality_ids:
        return all_regions  # пост без территории — только если выбраны все территории
    return any(m in regions for m in c.municipality_ids)


def _sort_key_date(c: repo.Candidate) -> str:
    return c.published_at or c.created_at or ""


def sort_items(items: list[repo.Candidate], mode: str) -> list[repo.Candidate]:
    newest = sorted(items, key=_sort_key_date, reverse=True)
    if mode == "o":
        return list(reversed(newest))
    if mode == "r":
        return sorted(newest, key=municipality_label)  # sorted стабилен: внутри группы — новые сверху
    if mode == "t":
        return sorted(newest, key=lambda c: KINDS.index(candidate_kind(c)))
    return newest


async def fetch(db: Database, settings: Settings, sub: repo.Subscriber, pick: PickCb) -> list[repo.Candidate]:
    since = now_utc() - timedelta(days=pick.p) if pick.p > 0 else None
    if pick.f == "h":
        raw = await repo.list_delivered_for_chat(db, sub.chat_id, since, settings.min_confidence, FETCH_LIMIT)
    else:
        raw = await repo.list_pending_for_chat(
            db,
            sub.chat_id,
            since or now_utc() - timedelta(days=3650),
            settings.min_confidence,
            FETCH_LIMIT,
        )
    kinds, regions = mask_kinds(pick.k), mask_regions(pick.r)
    items = [c for c in raw if matches(c, kinds, regions, pick.r == ALL_REGIONS)]
    if sub.excluded_grades:  # классы — из настроек подписчика (в кнопке подборки для них нет места)
        items = [c for c in items if grades_ok(c, sub.excluded_grades)]
    return sort_items(items, pick.s)


# --------------------------------------------------------------- тексты
def _names(selected: list[str], total: int, all_word: str) -> str:
    if len(selected) == total:
        return all_word
    if not selected:
        return "ничего не выбрано"
    if len(selected) <= 3:
        return ", ".join(selected)
    return f"{len(selected)} из {total}"


def kinds_label(mask: int) -> str:
    names = [KIND_LABELS[k] for k in KINDS if mask >> KINDS.index(k) & 1]
    return _names(names, len(KINDS), "все")


def regions_label(mask: int) -> str:
    names = [m.short_name for i, m in enumerate(MUNICIPALITIES) if mask >> i & 1]
    return _names(names, len(MUNICIPALITIES), "все")


def period_label(days: int) -> str:
    return dict(PERIODS).get(days, f"за {days} дн.")


def sort_label(code: str) -> str:
    return dict(SORTS).get(code, code)


def size_label(n: int) -> str:
    return "все сразу" if n <= 0 else f"по {n}"


def describe(pick: PickCb) -> str:
    return (
        f"Типы: {escape(kinds_label(pick.k))}\n"
        f"Период: {period_label(pick.p)}\n"
        f"Формат: {FORMAT_LABELS.get(FORMATS.get(pick.o, 'cards'), '')}\n"
        f"Территории: {escape(regions_label(pick.r))}\n"
        f"Порядок: {sort_label(pick.s)}\n"
        f"Сколько: {size_label(pick.n)}"
    )


def screen_text(pick: PickCb, count: int) -> str:
    title = FLOW_TITLES.get(pick.f, "🎛 Подборка")
    hint = (
        "Отправленное отсюда отмечается доставленным и в дайджест уже не попадёт."
        if pick.f == "n"
        else "Повторная отправка ничего не меняет в дайджестах."
    )
    return f"<b>{title} · подборка</b>\n\n{describe(pick)}\n\nПодходит: <b>{count}</b>\n<i>{hint}</i>"


def param_text(pick: PickCb) -> str:
    titles = {
        "k": "🏷 Какие типы постов?",
        "p": "📅 За какое время?",
        "o": "📇 В каком формате прислать?",
        "r": "🗺 Какие территории?",
        "s": "↕️ В каком порядке?",
        "n": "🔢 Сколько присылать за раз?",
    }
    return f"<b>{titles.get(pick.v, '🎛 Подборка')}</b>\n\n{describe(pick)}"
