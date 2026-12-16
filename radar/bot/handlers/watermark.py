"""«Вотермарка» в Telegram: фото → панель (или сразу базовый знак) → готовое фото файлом."""

from __future__ import annotations

import contextlib
import logging
from pathlib import Path

from aiogram import Bot, F, Router
from aiogram.enums import ChatAction
from aiogram.exceptions import TelegramBadRequest, TelegramEntityTooLarge
from aiogram.filters import Command
from aiogram.types import CallbackQuery, FSInputFile, Message
from aiogram.utils.chat_action import ChatActionSender

from radar.bot.callbacks import MenuCb, WmCb
from radar.bot.handlers.common import edit_or_send
from radar.config import Settings
from radar.db import repo
from radar.db.connection import Database
from radar.watermark import ui
from radar.watermark.engine import WatermarkError
from radar.watermark.flow import Job, Step, WatermarkFlow, is_image_name, out_filename
from radar.watermark.sessions import PhotoStore

log = logging.getLogger(__name__)

DOWNLOAD_TIMEOUT = 300


def _image(message: Message) -> tuple[str, int | None, str, bool] | None:
    """(file_id, размер, имя, сжато ли) присланной картинки: фото или файл-картинка."""
    if message.photo:
        best = message.photo[-1]
        return best.file_id, best.file_size, f"photo_{message.message_id}.jpg", True
    doc = message.document
    if doc and is_image_name(doc.file_name or "", doc.mime_type):
        return doc.file_id, doc.file_size, doc.file_name or f"image_{message.message_id}.jpg", False
    return None


def build_router(settings: Settings, db: Database, store: PhotoStore | None = None) -> Router:
    router = Router(name="watermark")
    flow = WatermarkFlow(db, store, max_bytes=settings.circle_max_bytes, platform="tg")
    router.shutdown.register(flow.store.close)

    async def apply(event: Message | CallbackQuery, bot: Bot, chat_id: int, step: Step) -> None:
        if isinstance(event, CallbackQuery):
            await event.answer(step.toast, show_alert=step.alert)
        if step.screen is not None:
            if step.new or isinstance(event, Message):
                await bot.send_message(chat_id, step.screen.text, reply_markup=step.screen.markup)
            else:
                await edit_or_send(event, step.screen.text, step.screen.markup)
        if step.job is not None:
            await run(bot, chat_id, step.job)

    async def run(bot: Bot, chat_id: int, job: Job) -> None:
        action = ChatAction.UPLOAD_PHOTO if job.preview else ChatAction.UPLOAD_DOCUMENT
        try:
            async with ChatActionSender(bot=bot, chat_id=chat_id, action=action):
                result = await flow.render(job)
                try:
                    if job.preview:
                        await bot.send_photo(
                            chat_id, FSInputFile(result.path), caption=ui.preview_caption(job.photo)
                        )
                    else:
                        name = out_filename(job.photo, result.path.suffix)
                        await bot.send_document(
                            chat_id,
                            FSInputFile(result.path, filename=name),
                            caption=ui.result_caption(job.photo, name, result.width, result.height),
                            reply_markup=ui.result_markup(job.photo),
                            disable_content_type_detection=True,
                        )
                finally:
                    _discard(result.path)
        except WatermarkError as exc:
            await bot.send_message(chat_id, f"⚠️ {exc}.")
            return
        except (TelegramBadRequest, TelegramEntityTooLarge) as exc:
            log.warning("Вотермарка: Telegram не принял файл: %s", exc)
            await bot.send_message(chat_id, "⚠️ Telegram не принял готовый файл. Попробуй ещё раз.")
            return
        if job.preview:
            screen = await flow.panel(chat_id, job.photo)
            await bot.send_message(chat_id, screen.text, reply_markup=screen.markup)

    # ---------------------------------------------------------------- вход
    @router.callback_query(MenuCb.filter(F.section == "t_wmark"))
    async def cb_open(query: CallbackQuery, subscriber: repo.Subscriber) -> None:
        screen = await flow.intro(subscriber.chat_id)
        await edit_or_send(query, screen.text, screen.markup)
        await query.answer()

    @router.message(Command("watermark"))
    async def cmd_open(message: Message, subscriber: repo.Subscriber) -> None:
        screen = await flow.intro(subscriber.chat_id)
        await message.answer(screen.text, reply_markup=screen.markup)

    def wants(message: Message) -> bool:
        return flow.wants_photo(message.chat.id, message.chat.type == "private")

    @router.message(F.func(_image), F.func(wants))
    async def on_image(message: Message, bot: Bot, subscriber: repo.Subscriber) -> None:
        found = _image(message)
        assert found is not None
        file_id, size, name, compressed = found
        error = flow.unsupported(name) or flow.too_big(size)
        if error:
            await message.reply(error)
            return
        no, dest = flow.reserve(subscriber.chat_id, name)
        try:
            await bot.download(file_id, destination=dest, timeout=DOWNLOAD_TIMEOUT)
        except (TelegramBadRequest, TelegramEntityTooLarge) as exc:
            _discard(dest)
            too_big = isinstance(exc, TelegramEntityTooLarge) or "too big" in str(exc).lower()
            text = flow.too_big(size or flow.max_bytes + 1) if too_big else None
            await message.reply(text or "⚠️ Telegram не отдал файл. Пришли его ещё раз.")
            return
        step = await flow.add_photo(subscriber.chat_id, no, dest, name, compressed=compressed)
        await apply(message, bot, message.chat.id, step)

    @router.callback_query(WmCb.filter())
    async def cb_any(
        query: CallbackQuery, callback_data: WmCb, bot: Bot, subscriber: repo.Subscriber
    ) -> None:
        step = await flow.callback(subscriber.chat_id, callback_data)
        await apply(query, bot, _chat_id(query), step)

    return router


def _discard(path: Path) -> None:
    with contextlib.suppress(OSError):
        path.unlink(missing_ok=True)


def _chat_id(query: CallbackQuery) -> int:
    message = query.message
    return message.chat.id if message is not None else query.from_user.id
