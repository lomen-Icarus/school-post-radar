from __future__ import annotations

import logging
from html import escape

from aiogram import Router
from aiogram.filters import BaseFilter, Command
from aiogram.types import Message

from radar.bot import services
from radar.classify.service import Classifier
from radar.config import Settings
from radar.db.connection import Database
from radar.pipeline.scanner import Scanner, TickStats

log = logging.getLogger(__name__)


class AdminFilter(BaseFilter):
    """Пропускает только администраторов из ADMIN_IDS.

    Обязательно наследник BaseFilter: обычный класс с async __call__ aiogram не считает
    awaitable и «выполняет» в потоке, получая объект корутины, который всегда истинен.
    """

    def __init__(self, settings: Settings) -> None:
        self.admins = set(settings.admin_ids)

    async def __call__(self, message: Message) -> bool:
        return bool(message.from_user and message.from_user.id in self.admins)


def build_router(settings: Settings) -> Router:
    """Фабрика роутера: диспетчер можно собирать многократно (тесты, перезапуск)."""
    router = Router(name="admin")
    router.message.filter(AdminFilter(settings))

    @router.message(Command("scan_now"))
    async def cmd_scan_now(message: Message, scanner: Scanner) -> None:
        if scanner.vk is None:
            await message.answer("⚠️ VK_ACCESS_TOKEN не задан — сканирование невозможно.")
            return
        status = await message.answer("🔄 Запускаю полный обход…")

        async def progress(done: int, total: int, stats: TickStats) -> None:
            try:
                await status.edit_text(services.scan_progress_text(done, total, stats))
            except Exception:  # слишком частые правки — не критично
                pass

        try:
            stats = await scanner.full_scan(progress)
        except Exception as exc:
            log.exception("scan_now failed")
            await status.edit_text(f"❌ Ошибка: {escape(str(exc))[:500]}")
            return
        await status.edit_text(services.scan_done_text(stats))

    @router.message(Command("resolve"))
    async def cmd_resolve(message: Message, scanner: Scanner, db: Database, settings: Settings) -> None:
        await message.answer(await services.resolve_text(db, settings, scanner))

    @router.message(Command("stats"))
    async def cmd_stats(message: Message, db: Database, settings: Settings) -> None:
        await message.answer(await services.stats_text(db, settings))

    @router.message(Command("check"))
    async def cmd_check(message: Message, classifier: Classifier, scanner: Scanner) -> None:
        """Проверить классификатор на тексте или ссылке на пост: /check <текст | https://vk.com/wall-1_2>."""
        parts = (message.text or "").split(maxsplit=1)
        await message.answer(
            await services.check_text(parts[1] if len(parts) > 1 else "", classifier, scanner)
        )

    return router
