"""«Кружочек» в Telegram: видео → настройки кнопками → превью → видеосообщение (sendVideoNote)."""

from __future__ import annotations

import contextlib
import logging
from dataclasses import replace
from pathlib import Path

from aiogram import Bot, F, Router
from aiogram.enums import ChatAction
from aiogram.exceptions import TelegramBadRequest, TelegramEntityTooLarge
from aiogram.filters import Command
from aiogram.types import CallbackQuery, FSInputFile, InlineKeyboardMarkup, Message
from aiogram.utils.chat_action import ChatActionSender

from radar.bot.callbacks import CircleCb, MenuCb
from radar.bot.handlers.common import edit_or_send
from radar.circle import media, presets, ui
from radar.circle.options import (
    MAX_NOTE_SECONDS,
    MIN_SECONDS,
    ZOOM_MAX,
    ZOOM_MIN,
    ZOOM_STEP,
    CircleOptions,
    Part,
    crop_for,
    parse_range,
    plan_parts,
    trim_range,
)
from radar.circle.sessions import CircleSession, SessionStore
from radar.config import Settings
from radar.db import repo
from radar.db.connection import Database

log = logging.getLogger(__name__)

TRY_SECONDS = 5.0
DOWNLOAD_TIMEOUT = 600


def _video_file(message: Message) -> tuple[str, int | None, str] | None:
    """(file_id, размер, имя) присланного видео: обычное видео, GIF, кружок или файл video/*."""
    if message.video:
        return message.video.file_id, message.video.file_size, message.video.file_name or "video.mp4"
    if message.animation:
        return (
            message.animation.file_id,
            message.animation.file_size,
            message.animation.file_name or "anim.mp4",
        )
    if message.video_note:
        return message.video_note.file_id, message.video_note.file_size, "note.mp4"
    doc = message.document
    if doc and (doc.mime_type or "").startswith("video/"):
        return doc.file_id, doc.file_size, doc.file_name or "video"
    return None


def _audio_file(message: Message) -> tuple[str, int | None, str] | None:
    if message.audio:
        name = message.audio.title or message.audio.file_name or "аудио"
        return message.audio.file_id, message.audio.file_size, name
    if message.voice:
        return message.voice.file_id, message.voice.file_size, "голосовое"
    doc = message.document
    if doc and (doc.mime_type or "").startswith("audio/"):
        return doc.file_id, doc.file_size, doc.file_name or "аудио"
    found = _video_file(message)
    if found:
        return found[0], found[1], "звук из видео"
    return None


def _suffix(name: str) -> str:
    suffix = Path(name).suffix.lower()
    return suffix if suffix and len(suffix) <= 6 and suffix[1:].isalnum() else ".bin"


def build_router(settings: Settings, db: Database, store: SessionStore | None = None) -> Router:
    router = Router(name="circle")
    sessions = store or SessionStore()
    router.shutdown.register(sessions.close)
    max_bytes = settings.circle_max_bytes
    local_api = bool(settings.telegram_api_url.strip())

    def ffmpeg() -> str:
        return media.find_ffmpeg(settings.ffmpeg_path)

    async def download(bot: Bot, file_id: str, size: int | None, dest: Path) -> str | None:
        """Скачать файл; вернуть текст ошибки для пользователя или None."""
        if size and size > max_bytes:
            return _too_big(size)
        try:
            await bot.download(file_id, destination=dest, timeout=DOWNLOAD_TIMEOUT)
        except TelegramBadRequest as exc:
            if "file is too big" in str(exc).lower():
                return _too_big(size or 0)
            log.warning("Кружочек: не удалось скачать файл: %s", exc)
            return "⚠️ Telegram не отдал файл. Попробуй прислать его ещё раз."
        except TelegramEntityTooLarge:
            return _too_big(size or 0)
        return None

    def _too_big(size: int) -> str:
        got = f" (у тебя {ui._mb(size)})" if size else ""
        hint = (
            ""
            if local_api
            else " Это ограничение Telegram для ботов: сожми видео или обрежь его в галерее перед отправкой."
        )
        return f"⚠️ Видео больше {ui._mb(max_bytes)}{got}.{hint}"

    async def show_panel(
        event: Message | CallbackQuery, session: CircleSession, intro: str | None = None, *, new: bool = False
    ) -> None:
        text, markup = ui.panel_text(session, intro), ui.panel_markup(session)
        if new or isinstance(event, Message):
            target = event if isinstance(event, Message) else event.message
            bot = event.bot
            sent = await bot.send_message(target.chat.id, text, reply_markup=markup)  # type: ignore[union-attr]
            session.panel_message_id = sent.message_id
        else:
            await edit_or_send(event, text, markup)

    async def show(query: CallbackQuery, text: str, markup: InlineKeyboardMarkup) -> None:
        await edit_or_send(query, text, markup)

    # ---------------------------------------------------------------- вход
    async def open_intro(event: Message | CallbackQuery, chat_id: int) -> None:
        session = sessions.get_or_create(chat_id)
        if session.ready:
            session.waiting = ""
            await show_panel(event, session, "Продолжаем с прошлым видео. Пришли новое, чтобы начать заново.")
            return
        session.waiting = "video"
        await edit_or_send(event, ui.intro_text(max_bytes, local_api), ui.intro_markup())

    @router.callback_query(MenuCb.filter(F.section == "t_circle"))
    async def cb_open(query: CallbackQuery, subscriber: repo.Subscriber) -> None:
        await open_intro(query, subscriber.chat_id)
        await query.answer()

    @router.message(Command("circle"))
    async def cmd_open(message: Message, subscriber: repo.Subscriber) -> None:
        await open_intro(message, subscriber.chat_id)

    def wants_video(message: Message) -> bool:
        # В личке видео всегда идёт в «Кружочек»; в группе — только после нажатия кнопки.
        if message.chat.type == "private":
            return sessions.waiting(message.chat.id) != "audio"
        return sessions.waiting(message.chat.id) == "video"

    @router.message(F.func(_video_file), F.func(wants_video))
    async def on_video(message: Message, bot: Bot, subscriber: repo.Subscriber) -> None:
        found = _video_file(message)
        assert found is not None
        file_id, size, name = found
        session = sessions.get_or_create(subscriber.chat_id)
        if session.busy:
            await message.reply("⏳ Ещё собираю прошлый кружок, пришли видео чуть позже.")
            return
        session.busy = True
        try:
            sessions.reset_media(session)
            dest = session.workdir / f"source{_suffix(name)}"
            status = await bot.send_message(message.chat.id, "⏬ Скачиваю видео…")
            async with ChatActionSender(bot=bot, chat_id=message.chat.id, action=ChatAction.UPLOAD_VIDEO):
                error = await download(bot, file_id, size, dest)
                if error:
                    await _replace(bot, status, error)
                    return
                try:
                    info = await media.probe(dest, ffmpeg())
                except media.MediaError as exc:
                    await _replace(bot, status, f"⚠️ {exc}.")
                    return
            if info.duration < MIN_SECONDS:
                await _replace(bot, status, "⚠️ Видео короче секунды — из него кружок не получится.")
                return
            session.source, session.info = dest, info
            default = await presets.load(db, subscriber.chat_id, presets.DEFAULT_SLOT)
            session.opts = default or CircleOptions()
            session.waiting = ""
            await _delete(bot, status)
            intro = "Видео получил. Настрой и жми «Сделать кружок»."
            if default:
                intro += " Применил твои ⭐ основные настройки."
            await show_panel(message, session, intro)
        finally:
            session.busy = False

    @router.message(F.func(lambda m: sessions.waiting(m.chat.id) == "audio"), F.func(_audio_file))
    async def on_audio(message: Message, bot: Bot, subscriber: repo.Subscriber) -> None:
        session = sessions.get(subscriber.chat_id)
        if session is None or not session.ready:
            return
        found = _audio_file(message)
        assert found is not None
        file_id, size, name = found
        dest = session.workdir / f"audio{_suffix(name if '.' in name else 'a.bin')}"
        error = await download(bot, file_id, size, dest)
        if error:
            await message.reply(error)
            return
        if not await media.probe_audio(dest, ffmpeg()):
            await message.reply("⚠️ В этом файле нет звуковой дорожки. Пришли другой.")
            return
        session.audio_source, session.audio_name = dest, name
        session.opts.audio = "replace"
        session.waiting = ""
        await show_panel(message, session, f"🎵 Звук заменю на «{name}».")

    @router.message(F.text, ~F.text.startswith("/"), F.func(lambda m: sessions.waiting(m.chat.id) == "trim"))
    async def on_trim_text(message: Message, subscriber: repo.Subscriber) -> None:
        session = sessions.get(subscriber.chat_id)
        if session is None or not session.ready:
            return
        parsed = parse_range(message.text or "")
        if parsed is None:
            await message.reply(
                "Не понял отрезок. Примеры: <code>0:12-0:47</code>, <code>12 47</code>, <code>1:05-</code>."
            )
            return
        start, end = parsed
        session.opts.start, session.opts.end = start or 0.0, end
        await message.answer(ui.trim_text(session), reply_markup=ui.trim_markup())

    # ---------------------------------------------------------------- кнопки
    async def need_session(query: CallbackQuery, chat_id: int) -> CircleSession | None:
        session = sessions.get(chat_id)
        if session is None or not session.ready:
            await query.answer("Видео уже забыто — пришли его ещё раз", show_alert=True)
            return None
        return session

    @router.callback_query(CircleCb.filter(F.a == "pre"))
    async def cb_presets(query: CallbackQuery, subscriber: repo.Subscriber) -> None:
        session = sessions.get(subscriber.chat_id)
        has_video = bool(session and session.ready)
        saved = await presets.load_all(db, subscriber.chat_id)
        await show(query, ui.presets_text(saved, has_video), ui.presets_markup(saved, has_video))
        await query.answer()

    @router.callback_query(CircleCb.filter(F.a == "pdx"))
    async def cb_preset_reset(query: CallbackQuery, subscriber: repo.Subscriber) -> None:
        await presets.delete(db, subscriber.chat_id, presets.DEFAULT_SLOT)
        session = sessions.get(subscriber.chat_id)
        has_video = bool(session and session.ready)
        saved = await presets.load_all(db, subscriber.chat_id)
        await show(query, ui.presets_text(saved, has_video), ui.presets_markup(saved, has_video))
        await query.answer("Основные настройки сброшены")

    @router.callback_query(CircleCb.filter(F.a == "new"))
    async def cb_new(query: CallbackQuery, subscriber: repo.Subscriber) -> None:
        session = sessions.get_or_create(subscriber.chat_id)
        if session.busy:
            await query.answer("Сейчас собираю кружок, подожди", show_alert=True)
            return
        sessions.reset_media(session)
        session.waiting = "video"
        await show(query, ui.intro_text(max_bytes, local_api), ui.intro_markup())
        await query.answer()

    @router.callback_query(CircleCb.filter())
    async def cb_any(
        query: CallbackQuery, callback_data: CircleCb, bot: Bot, subscriber: repo.Subscriber
    ) -> None:
        session = await need_session(query, subscriber.chat_id)
        if session is None:
            return
        info, opts = session.info, session.opts
        assert info is not None
        a, v = callback_data.a, callback_data.v
        if a != "trim" and session.waiting == "trim":
            session.waiting = ""
        toast: str | None = None

        if a == "menu":
            session.waiting = ""
            await show_panel(query, session)
        elif a == "trim":
            session.waiting = "trim"
            await show(query, ui.trim_text(session), ui.trim_markup())
        elif a in ("ts", "te"):
            session.waiting = "trim"
            start, end = trim_range(info, opts)
            delta = _float(v)
            if a == "ts":
                opts.start = max(0.0, min(end - MIN_SECONDS, start + delta))
            else:
                new_end = max(start + MIN_SECONDS, min(info.duration, end + delta))
                opts.end = None if new_end >= info.duration else new_end
            await show(query, ui.trim_text(session), ui.trim_markup())
        elif a == "tr":
            session.waiting = "trim"
            opts.start, opts.end = 0.0, None
            await show(query, ui.trim_text(session), ui.trim_markup())
        elif a == "pos":
            await show(query, ui.position_text(session), ui.position_markup(session))
        elif a in ("px", "py"):
            field = "pos_x" if a == "px" else "pos_y"
            value = 0 if v == "0" else max(-100, min(100, getattr(opts, field) + int(_float(v))))
            setattr(opts, field, value)
            await show(query, ui.position_text(session), ui.position_markup(session))
        elif a == "z":
            step = ZOOM_STEP if v == "+" else -ZOOM_STEP
            opts.zoom = max(ZOOM_MIN, min(ZOOM_MAX, opts.zoom + step))
            await show(query, ui.position_text(session), ui.position_markup(session))
        elif a == "spd":
            await show(query, ui.speed_text(session), ui.speed_markup(opts))
        elif a == "sp":
            session.opts = replace(opts, speed=_float(v) or 1.0).normalized()
            await show(query, ui.speed_text(session), ui.speed_markup(session.opts))
        elif a == "snd":
            await show(query, ui.sound_text(session), ui.sound_markup(opts))
        elif a == "sa":
            if v == "replace":
                opts.audio = "replace"
                if session.audio_source is None:
                    session.waiting = "audio"
            elif v in ("keep", "mute"):
                opts.audio = v
                session.waiting = ""
            await show(query, ui.sound_text(session), ui.sound_markup(opts))
        elif a == "split":
            opts.split = not opts.split
            await show_panel(query, session)
        elif a == "mir":
            opts.mirror = not opts.mirror
            await show_panel(query, session)
        elif a == "pd":
            await presets.save(db, subscriber.chat_id, presets.DEFAULT_SLOT, opts)
            toast = "⭐ Теперь это основные настройки"
            await _refresh_presets(query, subscriber.chat_id)
        elif a == "ps" and v.isdigit() and int(v) in presets.SLOTS:
            await presets.save(db, subscriber.chat_id, int(v), opts)
            toast = f"Сохранено в пресет {v}"
            await _refresh_presets(query, subscriber.chat_id)
        elif a == "pl" and v.isdigit() and int(v) in presets.SLOTS:
            loaded = await presets.load(db, subscriber.chat_id, int(v))
            if loaded:
                loaded.start, loaded.end = opts.start, opts.end
                if opts.audio == "replace" and session.audio_source is not None:
                    loaded.audio = "replace"
                session.opts = loaded
                await show_panel(query, session, f"Применил пресет {v}.")
        elif a == "prev":
            await query.answer("Готовлю кадр…")
            await send_preview(query, bot, session)
            return
        elif a in ("try", "go"):
            if opts.audio == "replace" and session.audio_source is None:
                await query.answer(
                    "Сначала пришли аудио для замены звука или выбери другой режим", show_alert=True
                )
                return
            if session.busy:
                await query.answer("Уже собираю, подожди", show_alert=True)
                return
            await query.answer("Собираю…")
            await make_notes(query, bot, session, trial=a == "try")
            return
        await query.answer(toast)

    async def _refresh_presets(query: CallbackQuery, chat_id: int) -> None:
        saved = await presets.load_all(db, chat_id)
        await show(query, ui.presets_text(saved, True), ui.presets_markup(saved, True))

    # ---------------------------------------------------------------- рендер
    async def send_preview(query: CallbackQuery, bot: Bot, session: CircleSession) -> None:
        assert session.info is not None and session.source is not None
        chat_id = _chat_id(query)
        out = session.workdir / "preview.jpg"
        try:
            async with ChatActionSender(bot=bot, chat_id=chat_id, action=ChatAction.UPLOAD_PHOTO):
                await media.render_preview(ffmpeg(), session.info, session.opts, session.source, out)
                await bot.send_photo(
                    chat_id,
                    FSInputFile(out),
                    caption="👁 Так встанет круг (снаружи — затемнено). Зеркало и скорость видны только в кружке.",
                )
        except media.MediaError as exc:
            await bot.send_message(chat_id, f"⚠️ {exc}.")
            return
        await show_panel(query, session, new=True)

    async def make_notes(query: CallbackQuery, bot: Bot, session: CircleSession, *, trial: bool) -> None:
        assert session.info is not None and session.source is not None
        info, opts = session.info, session.opts
        chat_id = _chat_id(query)
        parts = plan_parts(info, opts)
        if trial:
            first = parts[0]
            length = min(TRY_SECONDS, first.out_length)
            parts = [Part(first.src_start, length * opts.speed, first.out_offset, length)]
        session.busy = True
        status: Message | None = None
        try:
            if sessions.render_lock.locked():
                status = await bot.send_message(chat_id, "⏳ В очереди: сервер собирает чужой кружок…")
            async with sessions.render_lock:
                total = len(parts)
                for index, part in enumerate(parts, start=1):
                    label = f"Собираю кружок {index}/{total}…" if total > 1 else "Собираю кружок…"
                    status = await _status(bot, chat_id, status, f"⚙️ {label}")
                    out = session.workdir / f"note{index}.mp4"
                    job = media.RenderJob(session.source, out, part, session.audio_source)
                    async with ChatActionSender(
                        bot=bot, chat_id=chat_id, action=ChatAction.RECORD_VIDEO_NOTE
                    ):
                        await media.render(ffmpeg(), info, opts, job)
                    diameter = crop_for(info, opts).diameter
                    await _send_note(bot, chat_id, out, diameter, part.out_length)
                    out.unlink(missing_ok=True)
        except media.MediaError as exc:
            await bot.send_message(chat_id, f"⚠️ {exc}. Попробуй другие настройки или другое видео.")
        finally:
            session.busy = False
            await _delete(bot, status)
        intro = "🎬 Это проба первых секунд. Нравится — жми «Сделать кружок»." if trial else "✅ Готово."
        await show_panel(query, session, intro, new=True)

    async def _send_note(bot: Bot, chat_id: int, path: Path, diameter: int, length: float) -> None:
        duration = max(1, round(min(length, MAX_NOTE_SECONDS)))
        try:
            await bot.send_video_note(chat_id, FSInputFile(path), length=diameter, duration=duration)
        except TelegramBadRequest as exc:
            # Пользователь запретил получать голосовые и видеосообщения (настройка Premium).
            if "VOICE_MESSAGES_FORBIDDEN" not in str(exc):
                raise media.MediaError(f"Telegram не принял кружок ({exc.message})") from exc
            await bot.send_video(
                chat_id,
                FSInputFile(path),
                width=diameter,
                height=diameter,
                duration=duration,
                caption="У тебя запрещены видеосообщения, поэтому присылаю обычным видео.",
            )

    return router


# Ответы методов вызываем через bot явно: сообщение, которое вернул send_message, не всегда привязано к боту.
async def _replace(bot: Bot, status: Message, text: str) -> None:
    try:
        await bot.edit_message_text(text, chat_id=status.chat.id, message_id=status.message_id)
    except TelegramBadRequest:
        await bot.send_message(status.chat.id, text)


async def _delete(bot: Bot, status: Message | None) -> None:
    if status is not None:
        with contextlib.suppress(TelegramBadRequest):
            await bot.delete_message(status.chat.id, status.message_id)


async def _status(bot: Bot, chat_id: int, status: Message | None, text: str) -> Message:
    if status is not None:
        with contextlib.suppress(TelegramBadRequest):
            await bot.edit_message_text(text, chat_id=status.chat.id, message_id=status.message_id)
            return status
    return await bot.send_message(chat_id, text)


def _chat_id(query: CallbackQuery) -> int:
    message = query.message
    return message.chat.id if message is not None else query.from_user.id


def _float(raw: str) -> float:
    try:
        return float(raw.replace(",", "."))
    except ValueError:
        return 0.0
