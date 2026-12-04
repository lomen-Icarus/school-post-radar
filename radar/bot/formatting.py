"""Форматирование карточек и дайджестов."""

from __future__ import annotations

from html import escape

from radar.bot.texts import KIND_LABELS
from radar.db.repo import Candidate
from radar.registry.municipalities import BY_ID
from radar.utils.timeutil import from_iso, humanize_local

TG_LIMIT = 4000  # с запасом от 4096


def municipality_label(c: Candidate) -> str:
    names = [BY_ID[m].short_name for m in c.municipality_ids if m in BY_ID]
    return ", ".join(names) if names else "Чувашия"


def _school_label(c: Candidate) -> str:
    if not c.school_names:
        return "Школа"
    label = c.school_names[0]
    if len(c.school_names) > 1:
        label += f" (+{len(c.school_names) - 1})"
    return label


def format_card(c: Candidate, tz_name: str) -> str:
    kind = KIND_LABELS.get(c.kind or "other", KIND_LABELS["other"])
    when = humanize_local(from_iso(c.published_at), tz_name)
    lines = [
        f"{kind} · <b>{escape(municipality_label(c))}</b>",
        f"🏫 {escape(_school_label(c))}",
        "",
        f"<b>{escape(c.headline or 'Достижение учеников')}</b>",
    ]
    if c.summary:
        lines.append(escape(c.summary))
    if c.students:
        lines.append(f"👤 {escape(', '.join(c.students[:8]))}")
    lines.append("")
    conf = f" · уверенность {round(c.confidence * 100)}%" if c.confidence else ""
    repost = " · репост" if c.is_repost else ""
    lines.append(f"📅 {when}{conf}{repost}")
    return "\n".join(lines)


def _kind_label(c: Candidate) -> str:
    return KIND_LABELS.get(c.kind or "other", KIND_LABELS["other"])


def _list_line(c: Candidate, tz_name: str, with_date: bool = False) -> str:
    kind_emoji = KIND_LABELS.get(c.kind or "other", "✨")[:1]
    title = escape(c.headline or "Достижение")
    school = escape(_school_label(c))
    when = humanize_local(from_iso(c.published_at), tz_name, with_date=with_date)
    return f'{kind_emoji} <a href="{escape(c.url)}">{title}</a> — {school} · {when}'


def _link_line(c: Candidate, tz_name: str, with_date: bool = False) -> str:
    """«Школа: ссылка» — одна строка на пост."""
    shown = c.url.removeprefix("https://").removeprefix("http://")
    return f'🏫 {escape(_school_label(c))}: <a href="{escape(c.url)}">{escape(shown)}</a>'


def format_digest_list(
    items: list[Candidate],
    tz_name: str,
    header: str,
    *,
    style: str = "titles",
    group_by: str | None = "region",
    with_date: bool = False,
) -> list[tuple[str, list[Candidate]]]:
    """Компактный дайджест, разбитый на сообщения до 4000 символов.

    style: «titles» — заголовок-ссылка, школа и время; «links» — «Школа: ссылка».
    group_by: «region» — по территориям (по алфавиту), «kind» — по типу (в порядке KIND_LABELS),
    None — без групп, в порядке items.
    Возвращает пары (текст сообщения, элементы в нём), чтобы доставки учитывались по факту отправки.
    """

    def make_line(c: Candidate) -> str:
        return (_link_line if style == "links" else _list_line)(c, tz_name, with_date)

    groups: dict[str, list[Candidate]] = {}
    for c in items:
        key = municipality_label(c) if group_by == "region" else _kind_label(c) if group_by == "kind" else ""
        groups.setdefault(key, []).append(c)
    if group_by == "region":
        order = sorted(groups)
    elif group_by == "kind":
        kind_order = list(KIND_LABELS.values())
        order = sorted(groups, key=lambda g: kind_order.index(g) if g in kind_order else len(kind_order))
    else:
        order = list(groups)

    messages: list[tuple[str, list[Candidate]]] = []
    lines: list[str] = [header] if header else []
    current_items: list[Candidate] = []
    current_label: str | None = None

    def flush() -> None:
        nonlocal lines, current_items, current_label
        if current_items:
            messages.append(("\n".join(lines), current_items))
        lines, current_items, current_label = [], [], None

    for label in order:
        if group_by == "region":
            group_header: list[str] = [f"<b>📍 {escape(label)}</b>"]
        elif group_by == "kind":
            group_header = [f"<b>{escape(label)}</b>"]
        else:
            group_header = []
        for c in groups[label]:
            line = make_line(c)
            if current_label == label:
                prefix: list[str] = []
            elif group_header:
                prefix = ([""] if lines else []) + group_header
            else:
                prefix = [""] if lines and not current_items else []  # отступ после заголовка сообщения
            projected = "\n".join([*lines, *prefix, line])
            if len(projected) > TG_LIMIT and current_items:
                flush()
                prefix = list(group_header)
            lines.extend(prefix)
            lines.append(line)
            current_items.append(c)
            current_label = label
    flush()
    return messages


def digest_header(count: int, tz_name: str, when: str | None = None) -> str:
    word = (
        "достижение"
        if count % 10 == 1 and count % 100 != 11
        else "достижения"
        if 2 <= count % 10 <= 4 and not 12 <= count % 100 <= 14
        else "достижений"
    )
    return f"<b>🏆 Дайджест: {count} {word}</b>" + (f" · {escape(when)}" if when else "")


def batch_footer(sent: int, rest: int) -> str:
    if not sent and not rest:
        return "🏆 Новых достижений пока нет — всё найденное уже у вас."
    if rest:
        return f"Ещё не показано: <b>{rest}</b>."
    return "Это всё найденное на сейчас."


def region_page(items: list[Candidate], tz_name: str, header: str) -> str:
    """Страница достижений одной территории: «Школа: ссылка» и под ней суть поста."""
    lines = [header]
    for c in items:
        kind = KIND_LABELS.get(c.kind or "other", KIND_LABELS["other"])
        when = humanize_local(from_iso(c.published_at), tz_name)
        lines.append("")
        lines.append(_link_line(c, tz_name))
        lines.append(f"{kind} · {escape(c.headline or 'Достижение')} · {when}")
    return "\n".join(lines)[:TG_LIMIT]
