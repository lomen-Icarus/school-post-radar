"""Видео, над которым человек сейчас колдует: файл на диске, его параметры и текущие настройки.

Сессии живут в памяти процесса: после перезапуска бота видео нужно прислать заново. Файлы лежат во
временной папке и удаляются, когда приходит новое видео, по кнопке «Другое видео» или через
SESSION_TTL простоя.
"""

from __future__ import annotations

import asyncio
import contextlib
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from radar.circle.options import CircleOptions, VideoInfo

SESSION_TTL = 2 * 3600.0


@dataclass
class CircleSession:
    chat_id: int
    workdir: Path
    source: Path | None = None
    info: VideoInfo | None = None
    opts: CircleOptions = field(default_factory=CircleOptions)
    audio_source: Path | None = None
    audio_name: str = ""
    # Чего бот ждёт текстом или файлом: "" | "video" | "trim" | "audio"
    waiting: str = ""
    panel_message_id: int | None = None
    busy: bool = False
    touched: float = field(default_factory=time.monotonic)

    @property
    def ready(self) -> bool:
        return self.source is not None and self.info is not None

    def touch(self) -> None:
        self.touched = time.monotonic()


class SessionStore:
    def __init__(self, root: Path | None = None) -> None:
        self.root = root or Path(tempfile.gettempdir()) / "radar-circles"
        self._sessions: dict[int, CircleSession] = {}
        # Кодирование нагружает процессор; на слабом сервере кружки собираются по одному.
        self.render_lock = asyncio.Semaphore(1)
        self._wiped = False

    def _wipe_root_once(self) -> None:
        """Остатки от прошлого запуска процесса никому не нужны."""
        if not self._wiped:
            self._wiped = True
            shutil.rmtree(self.root, ignore_errors=True)
        self.root.mkdir(parents=True, exist_ok=True)

    def get(self, chat_id: int) -> CircleSession | None:
        self.expire()
        session = self._sessions.get(chat_id)
        if session:
            session.touch()
        return session

    def get_or_create(self, chat_id: int) -> CircleSession:
        session = self.get(chat_id)
        if session is None:
            self._wipe_root_once()
            workdir = Path(tempfile.mkdtemp(prefix=f"c{abs(chat_id)}-", dir=self.root))
            session = CircleSession(chat_id=chat_id, workdir=workdir)
            self._sessions[chat_id] = session
        return session

    def waiting(self, chat_id: int) -> str:
        session = self._sessions.get(chat_id)
        return session.waiting if session else ""

    def reset_media(self, session: CircleSession) -> None:
        """Забыть видео и чужой звук, но оставить сессию (и её папку) для следующего файла."""
        for child in session.workdir.iterdir() if session.workdir.exists() else ():
            with contextlib.suppress(OSError):
                shutil.rmtree(child) if child.is_dir() else child.unlink()
        session.workdir.mkdir(parents=True, exist_ok=True)
        session.source = None
        session.info = None
        session.audio_source = None
        session.audio_name = ""

    def drop(self, chat_id: int) -> None:
        session = self._sessions.pop(chat_id, None)
        if session:
            shutil.rmtree(session.workdir, ignore_errors=True)

    def expire(self) -> None:
        now = time.monotonic()
        for chat_id, session in list(self._sessions.items()):
            if not session.busy and now - session.touched > SESSION_TTL:
                self.drop(chat_id)

    def close(self) -> None:
        for chat_id in list(self._sessions):
            self.drop(chat_id)
