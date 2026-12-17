"""Присланные фото, над которыми человек сейчас работает. Живут в памяти процесса и во временной папке.

У каждого фото свой номер (VISH_01, VISH_02…), по нему кнопки панели находят нужный кадр. Хранится не больше
MAX_PHOTOS последних фото на чат; всё удаляется через SESSION_TTL простоя или после перезапуска бота.
"""

from __future__ import annotations

import asyncio
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from radar.watermark.engine import PhotoInfo, WmOptions

SESSION_TTL = 3600.0
MAX_PHOTOS = 20


@dataclass
class WmPhoto:
    no: int
    path: Path
    name: str
    info: PhotoInfo
    compressed: bool  # пришло «фото» (мессенджер сжал), а не файлом
    opts: WmOptions = field(default_factory=WmOptions)

    @property
    def out_stem(self) -> str:
        return f"VISH_{self.no:02d}"


@dataclass
class WmSession:
    chat_id: int
    workdir: Path
    photos: dict[int, WmPhoto] = field(default_factory=dict)
    next_no: int = 1
    waiting: bool = False  # в группе: человек открыл раздел и бот ждёт фото
    mode: str = "std"  # std — стандартный знак, custom — настройки из экрана «Настроить»
    touched: float = field(default_factory=time.monotonic)

    def touch(self) -> None:
        self.touched = time.monotonic()


class PhotoStore:
    def __init__(self, root: Path | None = None, *, name: str = "radar-watermark") -> None:
        self.root = root or Path(tempfile.gettempdir()) / name
        self._sessions: dict[int, WmSession] = {}
        # Наложение на 24 Мп — секунды процессора; на слабом сервере фото обрабатываются по одному.
        self.render_lock = asyncio.Semaphore(1)
        self._wiped = False

    def _prepare_root(self) -> None:
        if not self._wiped:
            self._wiped = True
            shutil.rmtree(self.root, ignore_errors=True)
        self.root.mkdir(parents=True, exist_ok=True)

    def get(self, chat_id: int) -> WmSession | None:
        self.expire()
        session = self._sessions.get(chat_id)
        if session:
            session.touch()
        return session

    def get_or_create(self, chat_id: int) -> WmSession:
        session = self.get(chat_id)
        if session is None:
            self._prepare_root()
            workdir = Path(tempfile.mkdtemp(prefix=f"w{abs(chat_id)}-", dir=self.root))
            session = WmSession(chat_id=chat_id, workdir=workdir)
            self._sessions[chat_id] = session
        return session

    def is_waiting(self, chat_id: int) -> bool:
        session = self._sessions.get(chat_id)
        return bool(session and session.waiting)

    def new_path(self, session: WmSession, suffix: str) -> tuple[int, Path]:
        """Номер для следующего фото и путь, куда его скачать."""
        no = session.next_no
        session.next_no += 1
        session.workdir.mkdir(parents=True, exist_ok=True)  # папку могли удалить снаружи (очистка /tmp)
        return no, session.workdir / f"src{no:03d}{suffix}"

    def add(self, session: WmSession, photo: WmPhoto) -> None:
        session.photos[photo.no] = photo
        while len(session.photos) > MAX_PHOTOS:
            oldest = min(session.photos)
            session.photos.pop(oldest).path.unlink(missing_ok=True)

    def drop(self, chat_id: int) -> None:
        session = self._sessions.pop(chat_id, None)
        if session:
            shutil.rmtree(session.workdir, ignore_errors=True)

    def expire(self) -> None:
        now = time.monotonic()
        for chat_id, session in list(self._sessions.items()):
            if now - session.touched > SESSION_TTL:
                self.drop(chat_id)

    def close(self) -> None:
        for chat_id in list(self._sessions):
            self.drop(chat_id)
