from __future__ import annotations

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message

from radar.bot import keyboards, services
from radar.bot.callbacks import MenuCb
from radar.bot.handlers.common import edit_or_send
from radar.config import Settings
from radar.db import repo
from radar.db.connection import Database
from radar.pipeline.notifier import Notifier
from radar.pipeline.scanner import Scanner


def build_router() -> Router:
    """Фабрика роутера: диспетчер можно собирать многократно (тесты, перезапуск)."""
    router = Router(name="status")

    @router.message(Command("status"))
    async def cmd_status(
        message: Message, db: Database, settings: Settings, scanner: Scanner, subscriber: repo.Subscriber
    ) -> None:
        await message.answer(
            await services.build_status(db, settings, scanner, subscriber),
            reply_markup=keyboards.status_menu(),
        )

    @router.callback_query(MenuCb.filter(F.section == "status"))
    async def cb_status(
        query: CallbackQuery, db: Database, settings: Settings, scanner: Scanner, subscriber: repo.Subscriber
    ) -> None:
        await edit_or_send(
            query, await services.build_status(db, settings, scanner, subscriber), keyboards.status_menu()
        )
        await query.answer()

    @router.message(Command("digest"))
    async def cmd_digest(message: Message, subscriber: repo.Subscriber, notifier: Notifier) -> None:
        """Прислать всё накопленное прямо сейчас (не сдвигает расписание)."""
        await notifier.deliver_digest(subscriber, manual=True)

    @router.message(Command("posts", "next", "more"))
    async def cmd_posts(message: Message, subscriber: repo.Subscriber, notifier: Notifier) -> None:
        """Следующие 5 ещё не отправленных достижений; дальше — кнопкой «Ещё 5»."""
        await notifier.deliver_batch(subscriber, services.PAGE_SIZE)

    @router.callback_query(MenuCb.filter(F.section.in_({"feed", "feed10"})))
    async def cb_feed(
        query: CallbackQuery, callback_data: MenuCb, subscriber: repo.Subscriber, notifier: Notifier
    ) -> None:
        await query.answer("Отправляю…")
        size = 10 if callback_data.section == "feed10" else services.PAGE_SIZE
        await notifier.deliver_batch(subscriber, size)

    return router
