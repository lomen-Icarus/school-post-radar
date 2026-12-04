from __future__ import annotations

from aiogram import Router
from aiogram.types import CallbackQuery, Message

from radar.bot import services
from radar.bot.callbacks import FeedbackCb, NoopCb
from radar.db import repo
from radar.db.connection import Database


def build_router() -> Router:
    """Фабрика роутера: диспетчер можно собирать многократно (тесты, перезапуск)."""
    router = Router(name="feedback")

    @router.callback_query(FeedbackCb.filter())
    async def cb_feedback(query: CallbackQuery, callback_data: FeedbackCb, db: Database) -> None:
        candidate = await repo.get_candidate(db, callback_data.cid)
        if candidate is None:
            await query.answer("Запись не найдена", show_alert=True)
            return
        markup, toast = await services.apply_feedback(db, candidate, callback_data.action, query.from_user.id)
        if isinstance(query.message, Message):
            try:
                await query.message.edit_reply_markup(reply_markup=markup)
            except Exception:  # сообщение могло быть удалено — не критично
                pass
        await query.answer(toast)

    @router.callback_query(NoopCb.filter())
    async def cb_noop(query: CallbackQuery) -> None:
        await query.answer()

    return router
