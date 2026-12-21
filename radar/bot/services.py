"""Логика экранов и команд, общая для Telegram и MAX.

Обработчики мессенджеров только разбирают входящее событие и показывают результат; всё, что меняет
настройки или собирает текст, живёт здесь, чтобы оба бота вели себя одинаково.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import timedelta
from html import escape
from typing import Any

from aiogram.types import InlineKeyboardMarkup

from radar.bot import formatting, keyboards, picker, texts
from radar.bot.callbacks import PickCb
from radar.classify import grades, hints
from radar.classify.service import Classifier
from radar.config import Settings
from radar.db import repo
from radar.db.connection import Database
from radar.pipeline import feedback_hints, schedule
from radar.pipeline.notifier import filter_for_subscriber, pending_for, window_hours
from radar.pipeline.scanner import Scanner
from radar.registry.municipalities import BY_ID
from radar.utils.timeutil import from_iso, humanize_local, now_utc, to_iso, tz
from radar.vk.client import VkClient
from radar.vk.models import parse_post

FORMAT_SCREEN = "<b>📇 Формат дайджеста</b>\n\nКак присылать найденные достижения?"
PAGE_SIZE = 5
REGION_DAYS = 7  # глубина просмотра достижений одной территории
# Экран «Статус»: строка про обработчик и предупреждение о связи — постоянные тексты.
# Подробная причина (адрес, HTTP-код) остаётся в логах сервера.
STATUS_PROCESSOR = "Обработчик: ВИШ AI"
STATUS_LINK_BROKEN = (
    "Связь с ВИШ AI повреждена, посты подождут и повторят запрос через 10 минут, исправьте связь"
)


@dataclass
class Screen:
    """Текст (HTML) и клавиатура одного экрана."""

    text: str
    markup: InlineKeyboardMarkup | None = None


# --------------------------------------------------------------- подписчики
async def init_new_subscriber(db: Database, sub: repo.Subscriber, created: bool) -> repo.Subscriber:
    """Новому подписчику — время первого дайджеста по умолчанию."""
    if not created:
        return sub
    nxt = schedule.next_digest_after_settings_change(
        now_utc(), sub.digest_times, sub.interval_days, sub.timezone
    )
    await repo.update_subscriber(db, sub.chat_id, next_digest_at=to_iso(nxt))
    return await repo.get_subscriber(db, sub.chat_id) or sub


async def reschedule(db: Database, chat_id: int, **fields: Any) -> repo.Subscriber:
    """Применить поля расписания и пересчитать next_digest_at от текущего момента."""
    current = await repo.get_subscriber(db, chat_id)
    assert current is not None
    times = fields.get("digest_times", current.digest_times)
    interval = int(fields.get("interval_days", current.interval_days))
    tz_name = fields.get("timezone", current.timezone)
    nxt = schedule.next_digest_after_settings_change(now_utc(), times, interval, tz_name)
    await repo.update_subscriber(db, chat_id, next_digest_at=to_iso(nxt), **fields)
    sub = await repo.get_subscriber(db, chat_id)
    assert sub is not None
    return sub


async def refreshed(db: Database, sub: repo.Subscriber) -> repo.Subscriber:
    return await repo.get_subscriber(db, sub.chat_id) or sub


async def align_timezones(db: Database, tz_name: str) -> int:
    """Перевести всех подписчиков на общий часовой пояс бота (TIMEZONE) и пересчитать дайджесты.

    Часовой пояс больше не настраивается: весь регион работы в одном поясе. Возвращает число исправленных.
    """
    rows = await db.fetchall("SELECT chat_id FROM subscribers WHERE timezone <> ?", (tz_name,))
    for row in rows:
        await reschedule(db, row["chat_id"], timezone=tz_name)
    return len(rows)


# -------------------------------------------------------------------- экраны
def home_screen(intro: str | None = None, *, platform: str = "telegram") -> Screen:
    """Главное меню бота: «Победы Абитуриента» и остальные разделы (в MAX у части из них своя дата запуска)."""
    return Screen(texts.home_text(intro, platform), keyboards.home_menu(platform))


async def main_screen(
    db: Database, sub: repo.Subscriber, intro: str | None = None, settings: Settings | None = None
) -> Screen:
    """Экран «Победы Абитуриента» (настройки и действия). С settings на кнопке «Прислать накопленное» показывается число постов."""
    regions = await repo.list_regions(db, sub.profile_id)
    enabled = sum(1 for r in regions if r.enabled)
    body = texts.settings_overview(sub, enabled, len(regions))
    text = f"{intro}\n\n{body}" if intro else body
    pending = len(await pending_for(db, settings, sub)) if settings is not None else None
    return Screen(text, keyboards.main_menu(sub, enabled, len(regions), pending))


async def pending_screen(db: Database, settings: Settings, sub: repo.Subscriber) -> Screen:
    mine = len(await pending_for(db, settings, sub))
    return Screen(texts.pending_screen(mine, window_label(settings, sub)), keyboards.pending_menu(mine))


def window_label(settings: Settings, sub: repo.Subscriber) -> str:
    hours = window_hours(settings, sub)
    return f"{hours // 24} дн." if hours % 24 == 0 and hours >= 48 else f"{hours} ч"


def kinds_screen(sub: repo.Subscriber) -> Screen:
    return Screen(texts.kinds_screen(sub), keyboards.kinds_menu(sub))


async def toggle_kind(db: Database, sub: repo.Subscriber, value: str) -> tuple[repo.Subscriber, str]:
    if value == "all":
        excluded: set[str] = set()
        toast = "Все типы включены"
    elif value in texts.KIND_LABELS:
        excluded = set(sub.excluded_kinds)
        if value in excluded:
            excluded.discard(value)
            toast = f"Включено: {texts.KIND_LABELS[value]}"
        else:
            excluded.add(value)
            toast = f"Отключено: {texts.KIND_LABELS[value]}"
    else:
        return sub, "Кнопка устарела"
    ordered = ",".join(k for k in texts.KIND_LABELS if k in excluded)
    await repo.update_subscriber(db, sub.chat_id, excluded_kinds=ordered)
    return await refreshed(db, sub), toast


def grades_screen(sub: repo.Subscriber) -> Screen:
    return Screen(texts.grades_screen(sub), keyboards.grades_menu(sub))


async def toggle_grade(db: Database, sub: repo.Subscriber, value: str) -> tuple[repo.Subscriber, str]:
    """Фильтр «Классы»: value — номер класса для переключения, «all» — включить все."""
    if value == "all":
        excluded: set[int] = set()
        toast = "Все классы включены"
    elif value.isdigit() and int(value) in grades.ALL_GRADES:
        grade = int(value)
        excluded = set(sub.excluded_grades)
        if grade in excluded:
            excluded.discard(grade)
            toast = f"Включено: {grade} класс"
        else:
            excluded.add(grade)
            toast = f"Отключено: {grade} класс"
    else:
        return sub, "Кнопка устарела"
    await repo.update_subscriber(db, sub.chat_id, excluded_grades=grades.format_excluded(excluded))
    return await refreshed(db, sub), toast


async def start_pick(db: Database, settings: Settings, sub: repo.Subscriber, flow: str) -> Screen:
    return await pick_screen(db, settings, sub, await picker.default_pick(db, sub, flow))


async def pick_screen(db: Database, settings: Settings, sub: repo.Subscriber, pick: PickCb) -> Screen:
    """Экран подборки (v=«») или выбора одного параметра (v=k|p|o|r|s)."""
    if pick.v in ("k", "p", "o", "r", "s", "n"):
        return Screen(picker.param_text(pick), keyboards.pick_menu_param(pick))
    count = len(await picker.fetch(db, settings, sub, picker.with_(pick, v="")))
    return Screen(picker.screen_text(pick, count), keyboards.pick_menu(pick, count))


async def regions_screen(db: Database, sub: repo.Subscriber) -> Screen:
    regions = await repo.list_regions(db, sub.profile_id)
    enabled = sum(1 for r in regions if r.enabled)
    return Screen(texts.regions_screen(enabled, len(regions)), keyboards.regions_menu(regions))


async def help_screen(db: Database, settings: Settings) -> Screen:
    stats = await repo.community_stats(db, settings.monitor_scope)
    return Screen(texts.help_text(settings, stats["total"]), keyboards.help_menu())


def mode_screen(sub: repo.Subscriber) -> Screen:
    return Screen(texts.mode_screen(sub), keyboards.mode_menu(sub))


def schedule_screen(sub: repo.Subscriber) -> Screen:
    return Screen(texts.schedule_screen(sub), keyboards.schedule_menu(sub))


def format_screen(sub: repo.Subscriber) -> Screen:
    return Screen(FORMAT_SCREEN, keyboards.format_menu(sub))


async def status_screen(db: Database, settings: Settings, scanner: Scanner, sub: repo.Subscriber) -> Screen:
    return Screen(await build_status(db, settings, scanner, sub), keyboards.status_menu())


async def build_status(db: Database, settings: Settings, scanner: Scanner, sub: repo.Subscriber) -> str:
    stats = await repo.community_stats(db, settings.monitor_scope)
    runs = await repo.last_runs(db, 2)
    since = now_utc() - timedelta(hours=settings.lookback_hours)
    found = await repo.count_candidates_since(db, since, settings.min_confidence)
    pending = await repo.list_pending_for_chat(db, sub.chat_id, since, settings.min_confidence, limit=500)
    enabled = await repo.enabled_region_ids(db, sub.profile_id)
    pending_for_me = filter_for_subscriber(
        pending, enabled, excluded_kinds=sub.excluded_kinds, excluded_grades=sub.excluded_grades
    )

    lines = ["<b>📊 Статус</b>", ""]
    active = schedule.active_window(now_utc(), scanner.windows, tz(settings.timezone))
    if active:
        w, _start, _end = active
        lines.append(f"🟢 Идёт сканирование (окно {w.start:%H:%M}–{w.end:%H:%M})")
    else:
        nxt = schedule.next_window_start(now_utc(), scanner.windows, tz(settings.timezone))
        lines.append(f"⚪️ Сканирование ждёт окна · следующее: {humanize_local(nxt, sub.timezone)}")
    if runs:
        r = runs[0]
        state = {"running": "выполняется", "done": "завершён", "aborted": "прерван"}.get(r.status, r.status)
        lines.append(
            f"Последний запуск: {humanize_local(from_iso(r.started_at), sub.timezone)} · {state} · "
            f"{r.next_index}/{r.total} сообществ · новых постов {r.posts_new} · достижений {r.achievements_found}"
            + (f" · ошибок {r.errors}" if r.errors else "")
        )
    lines.append("")
    lines.append(
        f"Сообществ в мониторинге: {stats['total']} · без числового id: {stats['unresolved']}"
        + (f" · дубликатов: {stats['duplicates']}" if stats["duplicates"] else "")
        + (f" · с ошибками: {stats['erroring']}" if stats["erroring"] else "")
    )
    lines.append(
        f"Достижений за {settings.lookback_hours} ч: {found} · ещё не отправлено вам: {len(pending_for_me)}"
    )
    lines.append("")
    if sub.is_box:
        lines.append("Режим: 📦 коробка — без уведомлений, забирайте накопленное кнопкой «Открыть коробку»")
    elif sub.mode == "digest":
        lines.append(f"Ваш следующий дайджест: {humanize_local(from_iso(sub.next_digest_at), sub.timezone)}")
    else:
        lines.append("Режим: ⚡ сразу")
    lines.append(STATUS_PROCESSOR)
    if scanner.classifier.auth_error:
        lines.append(f"⚠️ {STATUS_LINK_BROKEN}")
    if scanner.last_error:
        lines.append(f"⚠️ Последняя ошибка: {escape(scanner.last_error[:200])}")
    return "\n".join(lines)


async def set_feed_format(db: Database, sub: repo.Subscriber, value: str) -> repo.Subscriber:
    """cards / list / links: links — тот же компактный список, но строками «Школа: ссылка»."""
    if value == "cards":
        await repo.update_subscriber(db, sub.chat_id, digest_format="cards")
    elif value in ("list", "links"):
        style = "links" if value == "links" else "titles"
        await repo.update_subscriber(db, sub.chat_id, digest_format="list", list_style=style)
    return await refreshed(db, sub)


async def toggle_sport(db: Database, sub: repo.Subscriber) -> tuple[repo.Subscriber, str]:
    fresh, _ = await toggle_kind(db, sub, "sport")
    return fresh, (
        "Спортивные достижения включены" if fresh.include_sport else "Спортивные достижения отключены"
    )


# --------------------------------------------------------- по территории
def find_municipality(query: str) -> str | None:
    """Территория по началу названия: «канаш» → Канашский округ (город Канаш — если явно «г.» / «город»)."""
    q = query.strip().lower().replace("ё", "е")
    if not q:
        return None
    for m in BY_ID.values():
        if q in (m.municipality_id, m.name.lower().replace("ё", "е"), m.short_name.lower().replace("ё", "е")):
            return m.municipality_id
    matches = [
        m
        for m in BY_ID.values()
        if m.short_name.lower().replace("ё", "е").startswith(q)
        or m.name.lower().replace("ё", "е").startswith(q)
    ]
    return matches[0].municipality_id if len(matches) == 1 else None


async def region_pick(db: Database, sub: repo.Subscriber) -> Screen:
    regions = await repo.list_regions(db, sub.profile_id)
    return Screen(texts.region_pick_screen(), keyboards.region_pick_menu(regions))


async def region_posts_screen(
    db: Database, settings: Settings, sub: repo.Subscriber, municipality_id: str, page: int = 0
) -> Screen:
    """Достижения одной территории за REGION_DAYS дней, по 5 на страницу, одним сообщением.

    Это просмотр: доставкой не отмечается и на дайджест не влияет. Отключённые типы постов скрываются и здесь.
    """
    region = BY_ID.get(municipality_id)
    if region is None:
        return await region_pick(db, sub)
    since = now_utc() - timedelta(days=REGION_DAYS)
    items = await repo.list_recent_for_municipality(db, municipality_id, since, settings.min_confidence)
    if sub.excluded_kinds:
        items = [c for c in items if picker.candidate_kind(c) not in sub.excluded_kinds]
    if sub.excluded_grades:
        items = [c for c in items if picker.grades_ok(c, sub.excluded_grades)]
    page = max(0, page)
    chunk = items[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]
    title = f"<b>📍 {escape(region.name)}</b> · за {REGION_DAYS} дн.: {len(items)}"
    if not chunk:
        text = title + "\n\nЗа это время достижений не найдено."
    else:
        first, last = page * PAGE_SIZE + 1, page * PAGE_SIZE + len(chunk)
        header = f"{title} · показаны {first}–{last}"
        text = formatting.region_page(chunk, sub.timezone, header)
    has_more = (page + 1) * PAGE_SIZE < len(items)
    return Screen(text, keyboards.region_posts_menu(municipality_id, page, has_more))


# ------------------------------------------------------------- обратная связь
async def apply_feedback(
    db: Database, candidate: repo.Candidate, action: str, user_id: int | None
) -> tuple[InlineKeyboardMarkup, str]:
    """Отметка под карточкой: возвращает новую клавиатуру карточки и текст всплывающего уведомления."""
    cid, url = candidate.candidate_id, candidate.url
    if action == "reject":
        await repo.set_candidate_review(db, cid, "rejected", user_id)
        return (
            keyboards.card_keyboard(
                cid, url, rejected=True, reason=candidate.reject_reason, choose_reason=True
            ),
            "Скрыто для всех. Почему не достижение? Причина научит ВИШ AI",
        )
    if action.startswith("why_"):
        reason = hints.BY_CODE.get(action.removeprefix("why_"))
        if reason is None:
            return keyboards.card_keyboard(
                cid, url, rejected=True, reason=candidate.reject_reason
            ), "Неизвестная причина"
        await repo.set_reject_reason(db, cid, reason.code, user_id)
        return (
            keyboards.card_keyboard(cid, url, rejected=True, reason=reason.code),
            f"Причина «{reason.label}» учтена — ВИШ AI получит её в еженедельных поправках",
        )
    if action == "done":
        await repo.set_candidate_review(db, cid, "done", user_id)
        return keyboards.card_keyboard(cid, url, done=True), "Отлично! Отмечено как поздравленное"
    await repo.set_candidate_review(db, cid, "pending", user_id)
    return keyboards.card_keyboard(cid, url), "Возвращено"


async def hints_text(db: Database, classifier: Classifier) -> str:
    """/hints: пересобрать поправки ВИШ AI по причинам «🙈» и показать их."""
    rows = await feedback_hints.load_rejections(db)
    text = await feedback_hints.refresh_hints(db, classifier)
    counts = hints.reason_counts(rows)
    head = (
        f"<b>🧠 Поправки ВИШ AI</b>\nПричины «🙈 Не достижение» за {hints.WINDOW_DAYS} дн.: "
        f"{escape(hints.summary_line(counts))}"
    )
    if not text:
        return (
            head + f"\n\nПоправок пока нет: правило появляется, когда причину выбрали хотя бы "
            f"{hints.MIN_COUNT} раза. Обновляются автоматически по понедельникам и при запуске."
        )
    note = (
        ""
        if classifier.llm_enabled
        else "\n\n⚠️ Модель не подключена — поправки применятся, когда она появится."
    )
    return head + "\n\n" + escape(text) + note


# --------------------------------------------------------- админские команды
async def stats_text(db: Database, settings: Settings) -> str:
    subs = await repo.count_subscribers(db)
    cstats = await repo.community_stats(db, settings.monitor_scope)
    posts = await db.scalar("SELECT COUNT(*) FROM posts")
    classified = await db.scalar("SELECT COUNT(*) FROM posts WHERE classified_at IS NOT NULL")
    llm_calls = await db.scalar("SELECT COUNT(*) FROM posts WHERE classifier_version LIKE 'llm-%'")
    cands = await db.scalar("SELECT COUNT(*) FROM achievement_candidates")
    rejected = await db.scalar("SELECT COUNT(*) FROM achievement_candidates WHERE review_status = 'rejected'")
    done = await db.scalar("SELECT COUNT(*) FROM achievement_candidates WHERE review_status = 'done'")
    deliveries = await db.scalar("SELECT COUNT(*) FROM deliveries")
    errors = await db.fetchall(
        "SELECT c.canonical_url, cur.last_error, cur.consecutive_errors FROM community_cursors cur "
        "JOIN communities c USING(community_key) WHERE cur.last_error IS NOT NULL "
        "ORDER BY cur.consecutive_errors DESC, cur.last_checked_at DESC LIMIT 8"
    )
    lines = [
        "<b>📈 Статистика</b>",
        f"Подписчиков: {subs.get('total', 0)} (активных {subs.get('active', 0)}, режим «сразу» {subs.get('instant', 0)},"
        f" «коробка» {subs.get('box', 0)};"
        f" Telegram {subs.get('telegram', 0)}, MAX {subs.get('max', 0)})",
        f"Сообществ: {cstats['total']} · без id {cstats['unresolved']} · не найдено {cstats['failed']} · дубликатов {cstats['duplicates']}",
        f"Постов сохранено: {posts} · классифицировано {classified} · через модель {llm_calls}",
        f"Кандидатов: {cands} · отклонено {rejected} · поздравлено {done} · доставок {deliveries}",
        f"Причины «🙈» за {hints.WINDOW_DAYS} дн.: "
        + escape(hints.summary_line(hints.reason_counts(await feedback_hints.load_rejections(db)))),
    ]
    if errors:
        lines.append("")
        lines.append("<b>Ошибки опроса</b>")
        for e in errors:
            lines.append(
                f"• {escape(e['canonical_url'])} — {escape((e['last_error'] or '')[:80])} (×{e['consecutive_errors']})"
            )
    return "\n".join(lines)


async def resolve_text(db: Database, settings: Settings, scanner: Scanner) -> str:
    n = await scanner.resolve_pending(limit=500)
    stats = await repo.community_stats(db, settings.monitor_scope)
    return (
        f"🔎 Разрешено адресов: {n}. Осталось без id: {stats['unresolved']}, не найдено: {stats['failed']}, "
        f"дубликатов: {stats['duplicates']}."
    )


CHECK_USAGE = (
    "Использование: <code>/check https://vk.com/wall-123_456</code> или <code>/check текст поста</code>"
)
_WALL_RE = re.compile(r"wall(-?\d+)_(\d+)")


async def check_text(arg: str, classifier: Classifier, scanner: Scanner) -> str:
    """Прогнать классификатор на тексте или ссылке на пост ВК."""
    arg = arg.strip()
    if not arg:
        return CHECK_USAGE
    text = arg
    match = _WALL_RE.search(arg)
    if match:
        vk: VkClient | None = scanner.vk
        if vk is None:
            return "⚠️ VK_ACCESS_TOKEN не задан."
        owner_id, post_id = int(match.group(1)), int(match.group(2))
        try:
            data = await vk.call("wall.getById", posts=f"{owner_id}_{post_id}")
        except Exception as exc:
            return f"❌ VK: {escape(str(exc))}"
        items = data.get("items") if isinstance(data, dict) else data
        if not items:
            return "Пост не найден или недоступен."
        text = parse_post(items[0]).text
    try:
        result = await classifier.classify(text, [], None, force_llm=True)
    except Exception as exc:
        return f"❌ Классификатор: {escape(str(exc))[:500]}"
    verdict = "✅ достижение" if result.is_achievement else "❌ не достижение"
    return (
        f"{verdict} · уверенность {round(result.confidence * 100)}% · {escape(result.kind)}\n"
        f"<b>{escape(result.headline)}</b>\n{escape(result.summary)}\n"
        f"👤 {escape(', '.join(result.students) or '—')}\n"
        f"<i>{escape(result.reason)}</i>\n"
        f"Ключевые слова: {escape(', '.join(result.keyword_hits) or '—')} · {escape(result.classifier_version)}"
    )


def reclassify_progress_text(done: int, total: int, stats: Any) -> str:
    return f"🧠 Проверка постов моделью: {done}/{total} · достижений {stats.achievements}"


def reclassify_done_text(stats: Any, left: int, auth_error: str | None) -> str:
    text = (
        f"✅ Проверено постов: {stats.processed} · классифицировано {stats.classified} · "
        f"новых достижений {stats.achievements}"
    )
    if left:
        text += f"\n⏳ Осталось непроверенными: {left}"
    if auth_error:
        text += f"\n⚠️ {escape(auth_error)}"
    elif stats.achievements:
        text += "\nНайденное придёт по вашему режиму доставки; сразу — командой /digest."
    return text


def scan_progress_text(done: int, total: int, stats: Any) -> str:
    return (
        f"🔄 Обход: {done}/{total} · постов {stats.posts_fetched} · новых {stats.posts_new} · "
        f"достижений {stats.achievements} · ошибок {stats.errors}"
    )


def scan_done_text(stats: Any) -> str:
    return (
        f"✅ Готово: сообществ {stats.processed} · постов {stats.posts_fetched} · новых {stats.posts_new} · "
        f"классифицировано {stats.classified} · достижений {stats.achievements} · ошибок {stats.errors}"
    )
