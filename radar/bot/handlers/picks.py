"""Типы постов, «Прислать накопленное» и «Уже отправленное» (подборка по параметрам)."""

from __future__ import annotations

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message

from radar.bot import services
from radar.bot.callbacks import GradeCb, KindCb, MenuCb, PickCb
from radar.bot.handlers.common import edit_or_send
from radar.config import Settings
from radar.db import repo
from radar.db.connection import Database
from radar.pipeline.notifier import Notifier


def build_router() -> Router:
    """Фабрика роутера: диспетчер можно собирать многократно (тесты, перезапуск)."""
    router = Router(name="picks")

    # ---------------------------------------------------------- типы постов
    @router.callback_query(MenuCb.filter(F.section.in_({"kinds", "sport"})))
    async def cb_kinds(query: CallbackQuery, subscriber: repo.Subscriber) -> None:
        screen = services.kinds_screen(subscriber)
        await edit_or_send(query, screen.text, screen.markup)
        await query.answer()

    @router.callback_query(KindCb.filter())
    async def cb_kind_toggle(
        query: CallbackQuery, callback_data: KindCb, db: Database, subscriber: repo.Subscriber
    ) -> None:
        sub, toast = await services.toggle_kind(db, subscriber, callback_data.value)
        screen = services.kinds_screen(sub)
        await edit_or_send(query, screen.text, screen.markup)
        await query.answer(toast)

    # ------------------------------------------------------------- классы
    @router.callback_query(MenuCb.filter(F.section == "grades"))
    async def cb_grades(query: CallbackQuery, subscriber: repo.Subscriber) -> None:
        screen = services.grades_screen(subscriber)
        await edit_or_send(query, screen.text, screen.markup)
        await query.answer()

    @router.callback_query(GradeCb.filter())
    async def cb_grade_toggle(
        query: CallbackQuery, callback_data: GradeCb, db: Database, subscriber: repo.Subscriber
    ) -> None:
        sub, toast = await services.toggle_grade(db, subscriber, callback_data.value)
        screen = services.grades_screen(sub)
        await edit_or_send(query, screen.text, screen.markup)
        await query.answer(toast)

    # -------------------------------------------------------- накопленное
    @router.callback_query(MenuCb.filter(F.section == "pending"))
    async def cb_pending(
        query: CallbackQuery, db: Database, settings: Settings, subscriber: repo.Subscriber
    ) -> None:
        screen = await services.pending_screen(db, settings, subscriber)
        await edit_or_send(query, screen.text, screen.markup)
        await query.answer()

    @router.callback_query(MenuCb.filter(F.section == "digest_now"))
    async def cb_digest_now(query: CallbackQuery, subscriber: repo.Subscriber, notifier: Notifier) -> None:
        await query.answer("Отправляю…")
        await notifier.deliver_digest(subscriber, manual=True)

    # ------------------------------------------------------------ подборка
    @router.callback_query(MenuCb.filter(F.section.in_({"pick", "history"})))
    async def cb_pick_start(
        query: CallbackQuery,
        callback_data: MenuCb,
        db: Database,
        settings: Settings,
        subscriber: repo.Subscriber,
    ) -> None:
        flow = "h" if callback_data.section == "history" else "n"
        screen = await services.start_pick(db, settings, subscriber, flow)
        await edit_or_send(query, screen.text, screen.markup)
        await query.answer()

    @router.message(Command("sent", "history"))
    async def cmd_sent(
        message: Message, db: Database, settings: Settings, subscriber: repo.Subscriber
    ) -> None:
        screen = await services.start_pick(db, settings, subscriber, "h")
        await edit_or_send(message, screen.text, screen.markup)

    @router.callback_query(PickCb.filter())
    async def cb_pick(
        query: CallbackQuery,
        callback_data: PickCb,
        db: Database,
        settings: Settings,
        subscriber: repo.Subscriber,
        notifier: Notifier,
    ) -> None:
        if callback_data.v == "go":
            if not callback_data.k or not callback_data.r:
                await query.answer("Выберите хотя бы один тип и одну территорию", show_alert=True)
                return
            await query.answer("Отправляю…")
            await notifier.deliver_pick(subscriber, callback_data)
            return
        screen = await services.pick_screen(db, settings, subscriber, callback_data)
        await edit_or_send(query, screen.text, screen.markup)
        await query.answer()

    return router
