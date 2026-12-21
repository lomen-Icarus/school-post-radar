"""Классы учеников в тексте поста: «9 класс», «5–9 классов», «девятиклассник», «старшеклассники»…

Фильтр «Классы» в «Типах постов» пропускает пост, если в нём не указан ни один класс или если хотя бы
один из указанных классов включён у подписчика. Слова-группы раскрываются в диапазоны:
старшеклассники и выпускники — 9–11, средняя школа и среднее звено — 5–9, младшие классы — 1–4.
Поэтому при включённом только 9-м классе пост про старшеклассников пройдёт: 9 входит в 9–11.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

GRADES: tuple[int, ...] = tuple(range(1, 12))
ALL_GRADES = frozenset(GRADES)

SENIOR = frozenset({9, 10, 11})
MIDDLE = frozenset({5, 6, 7, 8, 9})
JUNIOR = frozenset({1, 2, 3, 4})

# «класс» во всех падежах и «кл.»; не «классный», «классика», «мастер-класс» (перед ним нет числа).
_CLASS_WORD = re.compile(r"(?:класс(?:а|у|ом|е|ы|ов|ам|ами|ах)?|кл\.?)(?![а-яё])", re.IGNORECASE)
# Хвост перед словом «класс»: числа, порядковые окончания, литеры и разделители перечислений.
_TAIL = re.compile(
    r"(?:\d{1,2}|-?\s*(?:х|й|го|ых|ый|ой|ий|ом|м|е)(?![а-яё])|[«»\"“”„'()]|[а-я](?![а-яё])|"
    r"по|до|от|с|и|или|[-–—,/+]|\s)+$",
    re.IGNORECASE,
)
_TAIL_TOKEN = re.compile(r"(?<![\d№])\d{1,2}(?!\d)|(?:^|(?<=\s))(?:по|до)(?=\s)|[-–—]", re.IGNORECASE)
_NUMERO_BEFORE = re.compile(r"№\s*$")
_ORDINAL_SUFFIX = re.compile(r"(\d)\s*-\s*(?:х|й|го|ых|ый|ой|ий|ом|м|е)(?![а-яё])", re.IGNORECASE)

_ORDINAL_STEMS = {
    "перв": 1,
    "втор": 2,
    "трет": 3,
    "четв[её]рт": 4,
    "пят": 5,
    "шест": 6,
    "седьм": 7,
    "восьм": 8,
    "девят": 9,
    "десят": 10,
    "одиннадцат": 11,
}
_ORDINAL_CLASS = [
    (
        re.compile(
            rf"(?<![а-яё]){stem}(?:ый|ой|ий|ого|его|ому|ых|их|ым|ыми|ом|ые|ая|ья|ье|ьего|ьих|ьем|ьи)\s+"
            r"класс",
            re.IGNORECASE,
        ),
        grade,
    )
    for stem, grade in _ORDINAL_STEMS.items()
]
# «первоклассник», «девятиклассница», «одиннадцатиклассники»; «первоклассный» (отличный) — не класс.
_CLASSNIK_STEMS = {
    "перво": 1,
    "второ": 2,
    "третье": 3,
    "четвероо?": 4,
    "пяти": 5,
    "шести": 6,
    "семи": 7,
    "восьми": 8,
    "девяти": 9,
    "десяти": 10,
    "одиннадцати": 11,
}
_CLASSNIK = [
    (re.compile(rf"(?<![а-яё]){stem}классни[кц]", re.IGNORECASE), grade)
    for stem, grade in _CLASSNIK_STEMS.items()
]
_DIGIT_CLASSNIK = re.compile(r"(?<![\d№])(\d{1,2})\s*-?\s*классни[кц]", re.IGNORECASE)

# Название школы («Средняя школа № 5», «Начальная школа – детский сад») — не про возраст учеников.
_NOT_SCHOOL_NAME = r"(?!\s*(?:[№#\d«\"]|им\.|имени|г\.|с\.|п\.|д\.|-|–|—))"
_GROUPS: list[tuple[re.Pattern[str], frozenset[int]]] = [
    (re.compile(r"старшеклассни[кц]", re.IGNORECASE), SENIOR),
    (re.compile(r"(?<![а-яё])выпускни[кц]", re.IGNORECASE), SENIOR),
    (re.compile(r"(?<![а-яё])старш(?:ий|его|ему|им|ем|ие|их|ими)\s+(?:класс|школьн)", re.IGNORECASE), SENIOR),
    (re.compile(r"(?<![а-яё])старш(?:ее|его|ему|им|ем)\s+звен", re.IGNORECASE), SENIOR),
    (
        re.compile(
            r"(?<![а-яё])старш(?:ая|ей|ую|ою)\s+школ[аыеуой]*(?![а-яё])" + _NOT_SCHOOL_NAME, re.IGNORECASE
        ),
        SENIOR,
    ),
    (re.compile(r"(?<![а-яё])средн(?:ее|его|ему|им|ем)\s+звен", re.IGNORECASE), MIDDLE),
    (re.compile(r"(?<![а-яё])средн(?:ий|его|ему|им|ем|ие|их|ими)\s+класс", re.IGNORECASE), MIDDLE),
    (
        re.compile(
            r"(?<![а-яё])средн(?:яя|ей|юю|ею)\s+школ[аыеуой]*(?![а-яё])" + _NOT_SCHOOL_NAME, re.IGNORECASE
        ),
        MIDDLE,
    ),
    (re.compile(r"младшеклассни[кц]", re.IGNORECASE), JUNIOR),
    (re.compile(r"(?<![а-яё])младш(?:ий|его|ему|им|ем|ие|их|ими)\s+(?:класс|школьн)", re.IGNORECASE), JUNIOR),
    (re.compile(r"(?<![а-яё])младш(?:ее|его|ему|им|ем)\s+звен", re.IGNORECASE), JUNIOR),
    (re.compile(r"(?<![а-яё])начальн(?:ый|ого|ому|ым|ом|ые|ых|ыми)\s+класс", re.IGNORECASE), JUNIOR),
    (re.compile(r"(?<![а-яё])начальн(?:ое|ого|ому|ым|ом)\s+звен", re.IGNORECASE), JUNIOR),
    (
        re.compile(
            r"(?<![а-яё])начальн(?:ая|ой|ую|ою)\s+школ[аыеуой]*(?![а-яё])" + _NOT_SCHOOL_NAME, re.IGNORECASE
        ),
        JUNIOR,
    ),
]


def _numbers_before(text: str, end: int) -> set[int]:
    """Классы из хвоста перед словом «класс»: «9», «10-11», «5–9», «7, 8 и 9», «с 5 по 9», «9 «А»»."""
    window = text[max(0, end - 60) : end]
    tail = _TAIL.search(window)
    if not tail or not re.search(r"\d", tail.group(0)):
        return set()
    chunk = tail.group(0)
    start = tail.start()
    if _NUMERO_BEFORE.search(window[:start]):  # «№ 5 9 класс» — 5 это номер школы, не класс
        chunk = re.sub(r"^\s*\d{1,2}", "", chunk)
    chunk = _ORDINAL_SUFFIX.sub(r"\1", chunk)  # «9-х, 10-х» → «9, 10»: дефис окончания — не диапазон
    found: set[int] = set()
    prev: int | None = None
    range_mark = False
    for tok in _TAIL_TOKEN.findall(chunk):
        if tok.isdigit():
            n = int(tok)
            if not 1 <= n <= 11:
                prev, range_mark = None, False
                continue
            if range_mark and prev is not None and prev < n:
                found.update(range(prev, n + 1))
            else:
                found.add(n)
            prev, range_mark = n, False
        else:
            range_mark = prev is not None
    return found


def grades_in(text: str) -> frozenset[int]:
    """Все классы, о которых говорится в тексте (пустое множество — классы не указаны)."""
    if not text:
        return frozenset()
    found: set[int] = set()
    for m in _CLASS_WORD.finditer(text):
        found |= _numbers_before(text, m.start())
    for m in _DIGIT_CLASSNIK.finditer(text):
        n = int(m.group(1))
        if 1 <= n <= 11:
            found.add(n)
    for pattern, grade in (*_ORDINAL_CLASS, *_CLASSNIK):
        if pattern.search(text):
            found.add(grade)
    for pattern, group in _GROUPS:
        if pattern.search(text):
            found |= group
    return frozenset(found)


def passes(text: str, excluded: Iterable[int]) -> bool:
    """Пропустить ли пост: классы не указаны или среди них есть хотя бы один включённый."""
    off = frozenset(excluded) & ALL_GRADES
    if not off:
        return True
    mentioned = grades_in(text)
    return not mentioned or bool(mentioned - off)


def parse_excluded(raw: str | None) -> frozenset[int]:
    if not raw:
        return frozenset()
    return frozenset(int(x) for x in str(raw).split(",") if x.strip().isdigit() and int(x) in ALL_GRADES)


def format_excluded(grades: Iterable[int]) -> str:
    return ",".join(str(g) for g in sorted(set(grades) & ALL_GRADES))


def summary(excluded: Iterable[int]) -> str:
    """«все» | «9, 10, 11» | «1–4, 9» | «ни одного» — какие классы включены."""
    on = [g for g in GRADES if g not in set(excluded)]
    if len(on) == len(GRADES):
        return "все"
    if not on:
        return "ни одного (посты с классом не придут)"
    parts: list[str] = []
    start = prev = on[0]
    for g in [*on[1:], None]:
        if g is not None and g == prev + 1:
            prev = g
            continue
        parts.append(
            str(start) if start == prev else f"{start}–{prev}" if prev - start > 1 else f"{start}, {prev}"
        )
        if g is not None:
            start = prev = g
    return ", ".join(parts)
