"""Логика «Вотермарки», общая для Telegram и MAX: что показать и что отрендерить в ответ на фото и кнопки.

Мессенджер-специфичное (скачать файл, отправить документ, изменить сообщение) делают адаптеры:
radar.bot.handlers.watermark (Telegram) и radar.maxbot.watermark (MAX).
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, replace
from pathlib import Path

from radar.bot.callbacks import WmCb
from radar.bot.services import Screen
from radar.db.connection import Database
from radar.watermark import engine, prefs, ui
from radar.watermark.engine import CROPS, MARKS, POSITIONS, SHIFT_STEP, SIZES, RenderResult, WmOptions
from radar.watermark.sessions import PhotoStore, WmPhoto, WmSession

# Что умеет открыть Pillow (с pillow-heif — ещё HEIC). RAW-форматы камер не поддерживаются.
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".jfif", ".png", ".webp", ".heic", ".heif", ".tif", ".tiff", ".bmp"}
RAW_SUFFIXES = {".nef", ".nrw", ".cr2", ".cr3", ".arw", ".dng", ".raf", ".orf", ".rw2", ".pef", ".srw"}
FORGOTTEN = "Фото уже забыто — пришли его ещё раз"


@dataclass
class Job:
    photo: WmPhoto
    opts: WmOptions
    preview: bool = False


@dataclass
class Step:
    """Ответ на событие: экран (новым сообщением или правкой), всплывашка и/или задача на рендер."""

    screen: Screen | None = None
    new: bool = False
    toast: str | None = None
    alert: bool = False
    job: Job | None = None


def suffix_of(name: str) -> str:
    suffix = Path(name).suffix.lower()
    return suffix if suffix and len(suffix) <= 6 and suffix[1:].isalnum() else ".jpg"


def is_image_name(name: str, mime: str | None = None) -> bool:
    return (mime or "").startswith("image/") or Path(name).suffix.lower() in IMAGE_SUFFIXES | RAW_SUFFIXES


def out_filename(photo: WmPhoto, suffix: str) -> str:
    stem = re.sub(r"[^\w\-]+", "_", Path(photo.name).stem, flags=re.UNICODE).strip("_")[:40]
    return f"{photo.out_stem}_{stem}{suffix}" if stem else f"{photo.out_stem}{suffix}"


class WatermarkFlow:
    def __init__(
        self, db: Database, store: PhotoStore | None = None, *, max_bytes: int, platform: str
    ) -> None:
        self.db = db
        # У каждого мессенджера своя временная папка: иначе первый запуск одного стирал бы файлы другого.
        self.store = store or PhotoStore(name=f"radar-watermark-{platform}")
        self.max_bytes = max_bytes
        self.platform = platform

    # ------------------------------------------------------------ экраны
    async def intro(self, chat_id: int) -> Screen:
        """Экран раздела. Открыли его — значит, следующие фото получают стандартный знак."""
        session = self._mode(chat_id, "std")
        session.waiting = True
        p = await prefs.load(self.db, chat_id)
        return Screen(ui.intro_text(p, self.max_bytes, self.platform), ui.intro_markup())

    def _mode(self, chat_id: int, mode: str) -> WmSession:
        session = self.store.get_or_create(chat_id)
        session.mode = mode
        session.waiting = True
        return session

    def wants_photo(self, chat_id: int, private: bool) -> bool:
        """В личке любое фото — в «Вотермарку»; в группе — только после того, как открыли раздел."""
        return private or self.store.is_waiting(chat_id)

    # ------------------------------------------------------------ фото
    def reserve(self, chat_id: int, name: str) -> tuple[int, Path]:
        session = self.store.get_or_create(chat_id)
        return self.store.new_path(session, suffix_of(name))

    def too_big(self, size: int | None) -> str | None:
        if size and size > self.max_bytes:
            hint = (
                " Это ограничение Telegram для ботов: уменьши фото перед отправкой."
                if self.platform == "tg"
                else ""
            )
            return f"⚠️ Файл больше {ui._mb(self.max_bytes)} (у тебя {ui._mb(size)}).{hint}"
        return None

    @staticmethod
    def unsupported(name: str) -> str | None:
        if Path(name).suffix.lower() in RAW_SUFFIXES:
            return "⚠️ RAW-файлы камер я не открываю. Пришли JPEG (или PNG) — его и отправляют в посты."
        return None

    async def add_photo(self, chat_id: int, no: int, path: Path, name: str, *, compressed: bool) -> Step:
        session = self.store.get_or_create(chat_id)
        try:
            info = await asyncio.to_thread(engine.probe, path)
        except engine.WatermarkError as exc:
            _discard(path)
            return Step(Screen(f"⚠️ {exc}. Пришли JPEG, PNG, WEBP или HEIC."), new=True)
        p = await prefs.load(self.db, chat_id)
        chosen = p.custom if session.mode == "custom" else p.base
        photo = WmPhoto(no=no, path=path, name=name, info=info, compressed=compressed, opts=replace(chosen))
        self.store.add(session, photo)
        # Вытянутый кадр тоже сразу получает знак; обрезать его можно кнопками под готовым файлом.
        return Step(job=Job(photo, photo.opts))

    async def panel(self, chat_id: int, photo: WmPhoto) -> Screen:
        """Панель фото заново (например, под присланным превью)."""
        return self._panel(photo, (await prefs.load(self.db, chat_id)).base)

    def _panel(self, photo: WmPhoto, base: WmOptions, intro: str | None = None) -> Screen:
        return Screen(ui.panel_text(photo, base, intro), ui.panel_markup(photo))

    def _photo(self, chat_id: int, no: int) -> WmPhoto | None:
        session: WmSession | None = self.store.get(chat_id)
        return session.photos.get(no) if session else None

    # ------------------------------------------------------------ кнопки
    async def callback(self, chat_id: int, cb: WmCb) -> Step:
        a, no, v = cb.a, cb.p, cb.v
        p = await prefs.load(self.db, chat_id)

        if a == "intro":
            return Step(await self.intro(chat_id))
        if a == "std":
            self._mode(chat_id, "std")
            return Step(Screen(ui.std_text(p), ui.std_markup()))
        if a == "cfg":
            self._mode(chat_id, "custom")
            return Step(Screen(ui.cfg_text(p), ui.cfg_markup(p)))
        if a == "do":
            self._mode(chat_id, "custom")
            return Step(Screen(ui.wait_text(p), ui.wait_markup()), toast="Жду фото")
        if a == "mkstd":
            p.base = replace(p.custom)
            await prefs.save(self.db, chat_id, p)
            return Step(Screen(ui.cfg_text(p), ui.cfg_markup(p)), toast="⭐ Теперь это стандарт")
        if no == 0 and a in ("mk", "ps", "sz"):
            self._mode(chat_id, "custom")
            p.custom = _apply_choice(p.custom, a, v)
            await prefs.save(self.db, chat_id, p)
            return Step(Screen(ui.cfg_text(p), ui.cfg_markup(p)))

        photo = self._photo(chat_id, no)
        if photo is None:
            return Step(toast=FORGOTTEN, alert=True)
        if a in ("mk", "ps", "sz"):
            photo.opts = _apply_choice(photo.opts, a, v)
        elif a == "cr" and v in CROPS:
            photo.opts = replace(photo.opts, crop=v, shift=0)
        elif a == "sh":
            shift = 0 if v == "0" else photo.opts.shift + _int(v, SHIFT_STEP)
            photo.opts = replace(photo.opts, shift=max(-100, min(100, shift)))
        elif a == "ask" and v in CROPS:  # кнопка обрезки под готовым файлом: пересобрать фото
            photo.opts = replace(photo.opts, crop=v, shift=0)
            label = "Убираю обрезку…" if v == "keep" else f"Обрезаю до {CROPS[v][0]}…"
            return Step(toast=label, job=Job(photo, photo.opts))
        elif a == "edit":
            return Step(self._panel(photo, p.base), new=True)
        elif a == "prev":
            return Step(toast="Готовлю превью…", job=Job(photo, photo.opts, preview=True))
        elif a == "go":
            return Step(toast="Ставлю знак…", job=Job(photo, photo.opts))
        elif a == "def":
            photo.opts = photo.opts.with_base(p.base)
            return Step(
                self._panel(photo, p.base), toast="Ставлю стандартный знак…", job=Job(photo, photo.opts)
            )
        elif a == "save":
            p.base = WmOptions(**photo.opts.base_dict())
            await prefs.save(self.db, chat_id, p)
            return Step(self._panel(photo, p.base), toast="⭐ Теперь это стандарт")
        return Step(self._panel(photo, p.base))

    # ------------------------------------------------------------ рендер
    async def render(self, job: Job) -> RenderResult:
        """Отрендерить в папку сессии (рядом с исходником); файл результата удаляет адаптер после отправки."""
        stem = "preview" if job.preview else job.photo.out_stem
        out = job.photo.path.with_name(f"{stem}_{job.photo.no:03d}")
        if not _exists(job.photo.path):
            raise engine.WatermarkError(FORGOTTEN)
        async with self.store.render_lock:
            return await asyncio.to_thread(engine.render, job.photo.path, out, job.opts, preview=job.preview)


def _discard(path: Path) -> None:
    path.unlink(missing_ok=True)


def _exists(path: Path) -> bool:
    return path.exists()


def _apply_choice(opts: WmOptions, action: str, value: str) -> WmOptions:
    if action == "mk" and value in MARKS:
        return replace(opts, mark=value)
    if action == "ps" and value in POSITIONS:
        return replace(opts, pos=value)
    if action == "sz" and value in SIZES:
        return replace(opts, size=value)
    return opts


def _int(raw: str, default: int) -> int:
    try:
        return int(raw)
    except ValueError:
        return default
