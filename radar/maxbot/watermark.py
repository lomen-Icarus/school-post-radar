"""«Вотермарка» в MAX: те же экраны и логика, что в Telegram (radar.watermark.flow), свой ввод-вывод файлов.

Фото приходит вложением image (MAX его сжимает) или file (без сжатия). Готовое фото уходит вложением file,
превью — картинкой.
"""

from __future__ import annotations

import contextlib
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

from radar.bot.callbacks import WmCb
from radar.maxbot.client import MaxApiError
from radar.maxbot.markup import to_max_attachments
from radar.watermark import ui
from radar.watermark.engine import WatermarkError
from radar.watermark.flow import Job, Step, WatermarkFlow, is_image_name, out_filename
from radar.watermark.sessions import PhotoStore

if TYPE_CHECKING:
    from radar.maxbot.bot import Ctx, MaxBot

log = logging.getLogger(__name__)

MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024


def image_attachment(message: dict[str, Any]) -> tuple[str, int | None, str, bool] | None:
    """(url, размер, имя, сжато ли) первой картинки в сообщении MAX."""
    body = message.get("body") or {}
    for att in body.get("attachments") or []:
        kind = att.get("type")
        payload = att.get("payload") or {}
        url = payload.get("url")
        if not url:
            continue
        if kind == "image":
            return url, None, f"photo_{payload.get('photo_id') or 'max'}.jpg", True
        if kind == "file":
            name = att.get("filename") or payload.get("filename") or "file"
            size = att.get("size") or payload.get("size")
            if is_image_name(name):
                return url, int(size) if size else None, name, False
    return None


class MaxWatermark:
    def __init__(self, bot: MaxBot, store: PhotoStore | None = None) -> None:
        self.bot = bot
        self.flow = WatermarkFlow(bot.db, store, max_bytes=MAX_DOWNLOAD_BYTES, platform="max")

    def spawn(self, coro: Any) -> None:
        """Фоновая задача с записью ошибки в лог (иначе исключение в задаче потерялось бы молча)."""

        async def guarded() -> None:
            try:
                await coro
            except Exception:
                log.exception("MAX: ошибка в «Вотермарке»")

        self.bot.spawn(guarded())

    def wants(self, chat_id: int, private: bool) -> bool:
        return self.flow.wants_photo(chat_id, private)

    async def open(self, ctx: Ctx) -> None:
        await self.bot._show(ctx, await self.flow.intro(ctx.sub.chat_id))

    async def on_image(self, ctx: Ctx, found: tuple[str, int | None, str, bool]) -> None:
        url, size, name, compressed = found
        error = self.flow.unsupported(name) or self.flow.too_big(size)
        if error:
            await self.bot._send(ctx, error)
            return
        no, dest = self.flow.reserve(ctx.sub.chat_id, name)
        try:
            await self.bot.client.download(url, dest, max_bytes=self.flow.max_bytes)
        except MaxApiError as exc:
            _discard(dest)
            log.info("MAX: вотермарка не скачала файл: %s", exc)
            text = self.flow.too_big(self.flow.max_bytes + 1) if exc.code == "too.big" else None
            await self.bot._send(ctx, text or "⚠️ MAX не отдал файл. Пришли его ещё раз.")
            return
        step = await self.flow.add_photo(ctx.sub.chat_id, no, dest, name, compressed=compressed)
        await self.apply(ctx, step, background=False)  # on_image и так идёт фоновой задачей

    async def on_callback(self, ctx: Ctx, data: WmCb) -> None:
        await self.apply(ctx, await self.flow.callback(ctx.sub.chat_id, data))

    async def apply(self, ctx: Ctx, step: Step, *, background: bool = True) -> None:
        if step.screen is not None:
            if step.new or not ctx.callback_id:
                await self.bot._send(ctx, step.screen.text, step.screen.markup)
                if ctx.callback_id and step.toast:
                    await self.bot._toast(ctx, step.toast)
            else:
                await self.bot._show(ctx, step.screen, step.toast)
        elif step.toast:
            await self.bot._toast(ctx, step.toast)
        if step.job is not None:
            if background:
                self.spawn(self.run(ctx, step.job))  # рендер — секунды; опрос событий не ждёт
            else:
                await self.run(ctx, step.job)

    async def run(self, ctx: Ctx, job: Job) -> None:
        from radar.maxbot.bot import address

        try:
            result = await self.flow.render(job)
        except WatermarkError as exc:
            await self.bot._send(ctx, f"⚠️ {exc}.")
            return
        try:
            if job.preview:
                attachment = await self.bot.client.upload(result.path, result.path.name, "image")
                await self.bot.client.send_with_file(
                    ui.preview_caption(job.photo), attachment, **address(ctx.sub)
                )
            else:
                name = out_filename(job.photo, result.path.suffix)
                attachment = await self.bot.client.upload(result.path, name, "file")
                await self.bot.client.send_with_file(
                    ui.result_caption(job.photo, name, result.width, result.height),
                    attachment,
                    keyboard=to_max_attachments(ui.result_markup(job.photo)),
                    **address(ctx.sub),
                )
        except MaxApiError as exc:
            log.warning("MAX: вотермарка не отправила файл: %s", exc)
            await self.bot._send(ctx, "⚠️ MAX не принял готовый файл. Попробуй ещё раз.")
            return
        finally:
            _discard(result.path)
        if job.preview:
            screen = await self.flow.panel(ctx.sub.chat_id, job.photo)
            await self.bot._send(ctx, screen.text, screen.markup)


def _discard(path: Path) -> None:
    with contextlib.suppress(OSError):
        path.unlink(missing_ok=True)
