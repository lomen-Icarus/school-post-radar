"""Настройки кружка и расчёты без ffmpeg: кадрирование, отрезки, нарезка длинного видео.

Всё здесь — чистые функции, чтобы геометрию и нарезку можно было проверить тестами без видео.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import asdict, dataclass, field, replace

# Telegram: кружок — квадратное MPEG4-видео до 1 минуты; клиенты показывают его диаметром до 640 px.
MAX_NOTE_SECONDS = 60.0
MAX_DIAMETER = 640
MIN_SECONDS = 1.0
MAX_PARTS = 10  # больше кружков подряд за раз не делаем: это минуты кодирования на слабом сервере

SPEEDS = (0.5, 0.75, 1.0, 1.25, 1.5, 2.0)
ZOOM_MIN, ZOOM_MAX, ZOOM_STEP = 1.0, 3.0, 0.25
AUDIO_MODES = ("keep", "mute", "replace")


@dataclass(frozen=True)
class VideoInfo:
    """Что известно об исходнике после ffmpeg -i: размер с учётом поворота, длительность, fps, звук."""

    width: int
    height: int
    duration: float
    fps: float = 30.0
    has_audio: bool = True


@dataclass
class CircleOptions:
    # Отрезок исходника в секундах; end=None — до конца видео.
    start: float = 0.0
    end: float | None = None
    # Сдвиг круга от центра: −100 — до упора влево/вверх, +100 — вправо/вниз, 0 — по центру.
    pos_x: int = 0
    pos_y: int = 0
    zoom: float = 1.0
    speed: float = 1.0
    audio: str = "keep"  # keep | mute | replace
    split: bool = True  # длиннее минуты: True — несколько кружков подряд, False — только первая минута
    mirror: bool = False

    # Поля, которые переносятся между видео (пресет). Отрезок и чужой звук привязаны к конкретному видео.
    PRESET_FIELDS = ("pos_x", "pos_y", "zoom", "speed", "audio", "split", "mirror")

    def preset_dict(self) -> dict[str, object]:
        data = {k: v for k, v in asdict(self).items() if k in self.PRESET_FIELDS}
        if data["audio"] == "replace":
            data["audio"] = "keep"
        return data

    def to_preset_json(self) -> str:
        return json.dumps(self.preset_dict(), ensure_ascii=False, sort_keys=True)

    @classmethod
    def from_preset_json(cls, raw: str | None) -> CircleOptions:
        opts = cls()
        if not raw:
            return opts
        try:
            data = json.loads(raw)
        except ValueError:
            return opts
        if not isinstance(data, dict):
            return opts
        clean = {k: data[k] for k in cls.PRESET_FIELDS if k in data}
        try:
            return replace(opts, **clean).normalized()
        except (TypeError, ValueError):
            return cls()

    def normalized(self) -> CircleOptions:
        speed = min(SPEEDS, key=lambda s: abs(s - float(self.speed)))
        zoom = round(min(ZOOM_MAX, max(ZOOM_MIN, float(self.zoom))) / ZOOM_STEP) * ZOOM_STEP
        return replace(
            self,
            pos_x=_clamp_pos(self.pos_x),
            pos_y=_clamp_pos(self.pos_y),
            zoom=zoom,
            speed=speed,
            audio=self.audio if self.audio in AUDIO_MODES else "keep",
            split=bool(self.split),
            mirror=bool(self.mirror),
        )


def _clamp_pos(value: object) -> int:
    try:
        number = int(value)  # type: ignore[call-overload]
    except (TypeError, ValueError):
        return 0
    return max(-100, min(100, number))


# ------------------------------------------------------------------ геометрия
@dataclass(frozen=True)
class Crop:
    side: int  # сторона квадрата в пикселях исходника
    x: int
    y: int
    diameter: int  # размер готового кружка

    @property
    def can_move_x(self) -> bool:
        return self.side < self._w

    @property
    def can_move_y(self) -> bool:
        return self.side < self._h

    _w: int = field(default=0, repr=False)
    _h: int = field(default=0, repr=False)


def _even(value: float) -> int:
    number = int(value)
    return max(2, number - number % 2)


def crop_for(info: VideoInfo, opts: CircleOptions) -> Crop:
    """Квадрат, который станет кружком: сторона — короткая сторона кадра, делённая на зум;
    положение — сдвиг от центра в процентах от доступного хода."""
    side = _even(min(info.width, info.height) / max(ZOOM_MIN, opts.zoom))
    free_x, free_y = info.width - side, info.height - side
    x = round(free_x / 2 * (1 + opts.pos_x / 100))
    y = round(free_y / 2 * (1 + opts.pos_y / 100))
    x, y = max(0, min(free_x, x)), max(0, min(free_y, y))
    return Crop(side=side, x=x, y=y, diameter=min(MAX_DIAMETER, side), _w=info.width, _h=info.height)


def orientation(info: VideoInfo) -> str:
    if info.width > info.height:
        return "horizontal"
    if info.height > info.width:
        return "vertical"
    return "square"


# ------------------------------------------------------------------ время
def trim_range(info: VideoInfo, opts: CircleOptions) -> tuple[float, float]:
    """Отрезок исходника [start, end) в секундах, приведённый к границам видео."""
    duration = max(0.0, info.duration)
    start = max(0.0, min(opts.start, max(0.0, duration - MIN_SECONDS)))
    end = duration if opts.end is None else max(start + MIN_SECONDS, min(opts.end, duration))
    return start, min(end, duration) if duration else end


@dataclass(frozen=True)
class Part:
    """Один кружок: какой кусок исходника взять и сколько он будет длиться после ускорения."""

    src_start: float
    src_length: float
    out_offset: float  # с какой секунды результата начинается кусок (нужно для чужого звука)
    out_length: float


def plan_parts(info: VideoInfo, opts: CircleOptions, *, limit: int = MAX_PARTS) -> list[Part]:
    """Разбить выбранный отрезок на кружки до минуты. Без нарезки — только первая минута результата."""
    start, end = trim_range(info, opts)
    out_total = (end - start) / opts.speed
    if not opts.split:
        out_total = min(out_total, MAX_NOTE_SECONDS)
    count = max(1, math.ceil(out_total / MAX_NOTE_SECONDS - 1e-6))
    # Куски одинаковой длины: последний не выйдет огрызком в пару секунд.
    out_len = out_total / count
    parts = []
    for i in range(min(count, limit)):
        out_offset = i * out_len
        parts.append(
            Part(
                src_start=start + out_offset * opts.speed,
                src_length=out_len * opts.speed,
                out_offset=out_offset,
                out_length=out_len,
            )
        )
    return parts


def total_parts(info: VideoInfo, opts: CircleOptions) -> int:
    return len(plan_parts(info, opts, limit=10_000))


_TIME_RE = re.compile(r"^\s*(?:(\d+):)?(?:(\d+):)?(\d+(?:[.,]\d+)?)\s*$")


def parse_time(raw: str) -> float | None:
    """«47», «0:47», «1:02.5», «1:02:03» → секунды."""
    match = _TIME_RE.match(raw)
    if not match:
        return None
    a, b, c = match.groups()
    seconds = float(c.replace(",", "."))
    if a is not None and b is not None:
        return int(a) * 3600 + int(b) * 60 + seconds
    if a is not None:
        return int(a) * 60 + seconds
    return seconds


def parse_range(raw: str) -> tuple[float | None, float | None] | None:
    """«0:12-0:47», «12 47», «12–», «-0:30» → (начало, конец); None — не понял."""
    text = raw.strip().replace("—", "-").replace("–", "-")
    if "-" in text:
        left, _, right = text.partition("-")
    else:
        pieces = text.split()
        if len(pieces) != 2:
            return None
        left, right = pieces
    left, right = left.strip(), right.strip()
    start = parse_time(left) if left else 0.0
    end = parse_time(right) if right else None
    if (left and start is None) or (right and end is None):
        return None
    if start is not None and end is not None and end <= start:
        return None
    return start, end


def fmt_time(seconds: float) -> str:
    seconds = max(0.0, seconds)
    whole = int(seconds)
    tenths = round((seconds - whole) * 10)
    if tenths == 10:
        whole, tenths = whole + 1, 0
    minutes, sec = divmod(whole, 60)
    base = f"{minutes}:{sec:02d}"
    return f"{base}.{tenths}" if tenths else base


def fmt_speed(speed: float) -> str:
    return f"{speed:g}×"
