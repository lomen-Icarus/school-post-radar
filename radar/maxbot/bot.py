"""Бот «Победы Абитуриента» в мессенджере MAX: разбор событий, команды и кнопки.

Экраны, тексты и клавиатуры общие с Telegram (radar.bot.services / keyboards / texts), поэтому оба бота
выглядят и ведут себя одинаково. Подписчик MAX — личный диалог (адресуется по user_id) или групповой
чат (по chat_id, бот должен быть администратором чата, иначе MAX не присылает ему сообщения).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from dataclasses import dataclass
from html import escape
from typing import Any

from aiogram.filters.callback_data import CallbackData

from radar.bot import formatting, keyboards, services, texts
from radar.bot.callbacks import (
    FeedbackCb,
    FormatCb,
    GradeCb,
    KindCb,
    MenuCb,
    ModeCb,
    NoopCb,
    PickCb,
    RegionCb,
    RegionPostsCb,
    SchedCb,
    WmCb,
)
from radar.classify.service import Classifier
from radar.config import Settings
from radar.db import repo
from radar.db.connection import Database
from radar.maxbot.client import MaxApiError, MaxClient
from radar.maxbot.markup import to_max_attachments
from radar.maxbot.watermark import MaxWatermark, image_attachment
from radar.pipeline.notifier import Notifier
from radar.pipeline.scanner import Scanner, TickStats
from radar.utils.timeutil import format_times, parse_times

log = logging.getLogger(__name__)

PLATFORM = "max"
UPDATE_TYPES = [
    "message_created",
    "message_callback",
    "bot_started",
    "bot_added",
    "bot_removed",
    "bot_stopped",
    "dialog_removed",
]
USER_COMMANDS = [
    ("start", "Главное меню"),
    ("radar", "Победы Абитуриента"),
    ("watermark", "Знак ВИШ на фото"),
    ("settings", "Настройки уведомлений"),
    ("regions", "Территории"),
    ("status", "Что происходит сейчас"),
    ("digest", "Прислать накопленное сейчас"),
    ("posts", "Следующие 5 достижений"),
    ("region", "Достижения одного округа или города"),
    ("sent", "Уже отправленное: подборка"),
    ("pause", "Пауза уведомлений"),
    ("resume", "Возобновить уведомления"),
    ("help", "Помощь"),
]
ADMIN_COMMANDS = {"scan_now", "reclassify", "resolve", "stats", "check", "hints"}
_CALLBACKS: dict[str, type[CallbackData]] = {
    "m": MenuCb,
    "mode": ModeCb,
    "sc": SchedCb,
    "rg": RegionCb,
    "rp": RegionPostsCb,
    "fmt": FormatCb,
    "fb": FeedbackCb,
    "noop": NoopCb,
    "kd": KindCb,
    "gr": GradeCb,
    "pk": PickCb,
    "wm": WmCb,
}
SCAN_PROGRESS_EVERY = 5.0  # секунд между правками сообщения о ходе обхода


def address(sub: repo.Subscriber) -> dict[str, int]:
    """Параметр адресата для POST /messages: личный диалог — user_id, групповой чат — chat_id."""
    if sub.platform_chat_type == "chat":
        return {"chat_id": sub.platform_chat_id}
    return {"user_id": sub.platform_chat_id}


def chat_key(sub: repo.Subscriber) -> str:
    return ("c" if sub.platform_chat_type == "chat" else "u") + str(sub.platform_chat_id)


@dataclass
class Ctx:
    """Входящее событие, сведённое к тому, что нужно обработчикам."""

    sub: repo.Subscriber
    created: bool
    user_id: int | None
    first_name: str | None
    callback_id: str | None = None

    @property
    def is_group(self) -> bool:
        return self.sub.platform_chat_type == "chat"


class MaxBot:
    def __init__(
        self,
        client: MaxClient,
        db: Database,
        settings: Settings,
        *,
        scanner: Scanner,
        notifier: Notifier,
        classifier: Classifier,
    ) -> None:
        self.client = client
        self.db = db
        self.settings = settings
        self.scanner = scanner
        self.notifier = notifier
        self.classifier = classifier
        self.admins = set(settings.max_admin_ids)
        self.allowed = set(settings.max_allowed_user_ids) | self.admins
        self.restricted = bool(settings.max_allowed_user_ids)
        self.states: dict[int, str] = {}  # внутренний chat_id → ожидаемый ввод (custom_times | timezone)
        self._tasks: set[asyncio.Task[Any]] = set()
        self.watermark = MaxWatermark(self)

    # --------------------------------------------------------------- запуск
    async def setup(self) -> dict[str, Any]:
        me = await self.client.get_me()
        try:
            await self.client.set_commands(USER_COMMANDS)
        except MaxApiError as exc:
            log.warning("MAX: не удалось задать команды бота: %s", exc)
        return me

    async def wait_background(self, grace_seconds: float) -> None:
        """Дождаться фоновых задач (ручной дайджест, обход по команде), затем отменить оставшиеся."""
        if not self._tasks:
            return
        _done, pending = await asyncio.wait(set(self._tasks), timeout=grace_seconds)
        for task in pending:
            task.cancel()

    def spawn(self, coro: Any) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # ------------------------------------------------------------- события
    async def handle_update(self, update: dict[str, Any]) -> None:
        kind = update.get("update_type")
        try:
            if kind == "message_created":
                await self._on_message(update)
            elif kind == "message_callback":
                await self._on_callback(update)
            elif kind in ("bot_started", "bot_added"):
                await self._on_started(update, group=kind == "bot_added")
            elif kind in ("bot_stopped", "dialog_removed", "bot_removed"):
                await self._on_stopped(update, group=kind == "bot_removed")
        except Exception:
            log.exception("MAX: ошибка обработки события %s", kind)

    async def _subscriber(
        self, chat_type: str, platform_chat_id: int, user: dict[str, Any] | None, title: str | None = None
    ) -> tuple[repo.Subscriber, bool]:
        user = user or {}
        if chat_type == "chat":
            username, name = None, title or f"Чат {platform_chat_id}"
        else:
            username, name = user.get("username"), user.get("first_name") or user.get("name")
        sub, created = await repo.upsert_platform_subscriber(
            self.db,
            PLATFORM,
            platform_chat_id,
            chat_type,
            username,
            name,
            self.settings.default_digest_times,
            self.settings.timezone,
            self.settings.default_mode,
        )
        return await services.init_new_subscriber(self.db, sub, created), created

    def _permitted(self, user_id: int | None) -> bool:
        return not self.restricted or (user_id is not None and user_id in self.allowed)

    async def _on_started(self, update: dict[str, Any], *, group: bool) -> None:
        user = update.get("user") or {}
        if group:
            if update.get("is_channel"):
                return  # каналы не обслуживаем
            chat_type, target = "chat", update.get("chat_id")
        else:
            chat_type, target = "dialog", user.get("user_id")
        if target is None:
            return
        if not self._permitted(user.get("user_id")):
            if not group:
                await self._send_raw(
                    chat_type, int(target), "⛔️ Доступ к боту ограничен. Обратитесь к администратору."
                )
            return
        sub, created = await self._subscriber(chat_type, int(target), user)
        if not sub.is_active and not created:
            await repo.update_subscriber(self.db, sub.chat_id, is_active=1)  # вернулся после остановки бота
            sub = await services.refreshed(self.db, sub)
        ctx = Ctx(sub, created, user.get("user_id"), user.get("first_name") or user.get("name"))
        await self._cmd_start(ctx)

    async def _on_stopped(self, update: dict[str, Any], *, group: bool) -> None:
        if group:
            target, chat_type = update.get("chat_id"), "chat"
        else:
            target, chat_type = (update.get("user") or {}).get("user_id"), "dialog"
        if target is None:
            return
        sub = await repo.get_platform_subscriber(self.db, PLATFORM, int(target))
        if sub is not None and sub.platform_chat_type == chat_type and sub.is_active:
            await repo.update_subscriber(self.db, sub.chat_id, is_active=0)
            log.info("MAX: %s %s остановил бота — уведомления на паузе", chat_type, target)

    async def _on_message(self, update: dict[str, Any]) -> None:
        message = update.get("message") or {}
        sender = message.get("sender") or {}
        if sender.get("is_bot"):
            return
        recipient = message.get("recipient") or {}
        chat_type = recipient.get("chat_type")
        if chat_type == "dialog":
            target = sender.get("user_id")
        elif chat_type == "chat":
            target = recipient.get("chat_id")
        else:
            return  # каналы
        if target is None:
            return
        text = ((message.get("body") or {}).get("text") or "").strip()
        image = image_attachment(message)
        if not text and image is None:
            return
        is_command = text.startswith("/")
        user_id = sender.get("user_id")
        if not self._permitted(user_id):
            if chat_type == "dialog" and is_command:
                await self._send_raw(
                    chat_type, int(target), "⛔️ Доступ к боту ограничен. Обратитесь к администратору."
                )
            return
        existing = await repo.get_platform_subscriber(self.db, PLATFORM, int(target))
        state = self.states.get(existing.chat_id) if existing else None
        wants_image = image is not None and (
            chat_type == "dialog" or (existing is not None and self.watermark.wants(existing.chat_id, False))
        )
        if chat_type == "chat" and not is_command and state is None and not wants_image:
            return  # обычная переписка в группе боту не адресована
        sub, created = await self._subscriber(chat_type, int(target), sender)
        ctx = Ctx(sub, created, user_id, sender.get("first_name") or sender.get("name"))
        if wants_image and not is_command:
            assert image is not None
            self.watermark.spawn(
                self.watermark.on_image(ctx, image)
            )  # скачивание и рендер не держат опрос событий
        elif not text:
            return
        elif is_command:
            name, _, arg = text[1:].partition(" ")
            await self._command(ctx, name.split("@", 1)[0].lower(), arg.strip())
        elif state == "custom_times":
            await self._on_custom_times(ctx, text)
        elif state == "timezone":
            await self._on_timezone_input(ctx, text)
        else:
            await self._show(ctx, services.home_screen("Я отвечаю на команды и кнопки:"))

    async def _on_callback(self, update: dict[str, Any]) -> None:
        callback = update.get("callback") or {}
        callback_id = callback.get("callback_id")
        user = callback.get("user") or {}
        if not callback_id:
            return
        message = update.get("message") or callback.get("message") or {}
        recipient = message.get("recipient") or {}
        if recipient.get("chat_type") == "chat" and recipient.get("chat_id") is not None:
            chat_type, target = "chat", recipient["chat_id"]
        else:
            chat_type, target = "dialog", user.get("user_id")
        if target is None:
            return
        if not self._permitted(user.get("user_id")):
            await self.client.answer_callback(callback_id, notification="Доступ ограничен")
            return
        sub, created = await self._subscriber(chat_type, int(target), user)
        ctx = Ctx(sub, created, user.get("user_id"), user.get("first_name"), callback_id=callback_id)
        payload = callback.get("payload") or ""
        cls = _CALLBACKS.get(payload.split(":", 1)[0])
        try:
            data = cls.unpack(payload) if cls else None
        except (ValueError, TypeError):
            data = None
        if data is None:
            await self._toast(ctx, "Кнопка устарела — откройте /start")
            return
        await self._dispatch_callback(ctx, data)

    # -------------------------------------------------------------- вывод
    async def _send_raw(self, chat_type: str, target: int, text: str) -> None:
        params = {"chat_id": target} if chat_type == "chat" else {"user_id": target}
        try:
            await self.client.send_message(text, **params)
        except MaxApiError as exc:
            log.info("MAX: не удалось ответить %s %s: %s", chat_type, target, exc)

    async def _send(self, ctx: Ctx, text: str, markup: Any = None) -> str | None:
        try:
            return await self.client.send_message(
                text, attachments=to_max_attachments(markup), **address(ctx.sub)
            )
        except MaxApiError as exc:
            log.warning("MAX: не удалось отправить в %s: %s", chat_key(ctx.sub), exc)
            return None

    async def _show(self, ctx: Ctx, screen: services.Screen, toast: str | None = None) -> None:
        """Нажатие кнопки — заменяем сообщение с меню; команда — отправляем новое."""
        if ctx.callback_id:
            try:
                await self.client.answer_callback(
                    ctx.callback_id,
                    text=screen.text,
                    attachments=to_max_attachments(screen.markup),
                    notification=toast,
                    chat_key=chat_key(ctx.sub),
                )
                return
            except MaxApiError as exc:
                log.debug("MAX: ответ на кнопку не удался (%s), отправляем новое сообщение", exc)
        await self._send(ctx, screen.text, screen.markup)

    async def _main_screen(
        self, db: Database, sub: repo.Subscriber, intro: str | None = None
    ) -> services.Screen:
        return await services.main_screen(db, sub, intro, self.settings)

    async def _toast(self, ctx: Ctx, text: str) -> None:
        if not ctx.callback_id:
            return
        try:
            await self.client.answer_callback(ctx.callback_id, notification=text, chat_key=chat_key(ctx.sub))
        except MaxApiError as exc:
            log.debug("MAX: уведомление не показано: %s", exc)

    # ------------------------------------------------------------- команды
    async def _command(self, ctx: Ctx, name: str, arg: str) -> None:
        if name in ADMIN_COMMANDS:
            if ctx.user_id in self.admins:
                await self._admin_command(ctx, name, arg)
            return
        if name == "start":
            await self._cmd_start(ctx)
        elif name == "menu":
            self.states.pop(ctx.sub.chat_id, None)
            await self._show(ctx, services.home_screen())
        elif name in ("radar", "settings"):
            self.states.pop(ctx.sub.chat_id, None)
            await self._show(ctx, await self._main_screen(self.db, ctx.sub))
        elif name == "watermark":
            await self.watermark.open(ctx)
        elif name == "help":
            await self._show(ctx, await services.help_screen(self.db, self.settings))
        elif name == "regions":
            await self._show(ctx, await services.regions_screen(self.db, ctx.sub))
        elif name == "status":
            await self._show(ctx, await services.status_screen(self.db, self.settings, self.scanner, ctx.sub))
        elif name == "digest":
            self.spawn(self.notifier.deliver_digest(ctx.sub, manual=True))
        elif name in ("posts", "next", "more"):
            self.spawn(self.notifier.deliver_batch(ctx.sub, services.PAGE_SIZE))
        elif name in ("region", "okrug"):
            found = services.find_municipality(arg) if arg else None
            if found:
                await self._show(
                    ctx, await services.region_posts_screen(self.db, self.settings, ctx.sub, found)
                )
            else:
                await self._show(ctx, await services.region_pick(self.db, ctx.sub))
        elif name in ("sent", "history"):
            await self._show(ctx, await services.start_pick(self.db, self.settings, ctx.sub, "h"))
        elif name in ("pause", "resume"):
            active = name == "resume"
            await repo.update_subscriber(self.db, ctx.sub.chat_id, is_active=1 if active else 0)
            sub = await services.refreshed(self.db, ctx.sub)
            intro = "▶️ Уведомления возобновлены." if active else "⏸ Уведомления поставлены на паузу."
            await self._show(ctx, await self._main_screen(self.db, sub, intro))
        elif name == "tz":
            if arg:
                await self._apply_timezone(ctx, arg)
            else:
                self.states[ctx.sub.chat_id] = "timezone"
                await self._send(ctx, texts.ask_timezone())
        elif name == "cancel":
            self.states.pop(ctx.sub.chat_id, None)
            await self._show(ctx, await self._main_screen(self.db, ctx.sub, "Отменено."))
        elif not ctx.is_group:
            await self._show(ctx, services.home_screen("Такой команды нет. Меню:"))

    async def _cmd_start(self, ctx: Ctx) -> None:
        self.states.pop(ctx.sub.chat_id, None)
        intro = texts.welcome(ctx.first_name if not ctx.is_group else None, ctx.created, ctx.sub)
        await self._show(ctx, services.home_screen(intro))

    async def _admin_command(self, ctx: Ctx, name: str, arg: str) -> None:
        if name == "stats":
            await self._send(ctx, await services.stats_text(self.db, self.settings))
        elif name == "resolve":
            await self._send(ctx, await services.resolve_text(self.db, self.settings, self.scanner))
        elif name == "hints":
            await self._send(ctx, await services.hints_text(self.db, self.classifier))
        elif name == "check":
            await self._send(ctx, await services.check_text(arg, self.classifier, self.scanner))
        elif name == "reclassify":
            if not self.classifier.llm_enabled:
                await self._send(ctx, "⚠️ ANTHROPIC_API_KEY не задан — проверять моделью нечего.")
                return
            self.spawn(self._reclassify(ctx))
        elif name == "scan_now":
            if self.scanner.vk is None:
                await self._send(ctx, "⚠️ VK_ACCESS_TOKEN не задан — сканирование невозможно.")
                return
            self.spawn(self._scan_now(ctx))

    async def _scan_now(self, ctx: Ctx) -> None:
        mid = await self._send(ctx, "🔄 Запускаю полный обход…")
        last = 0.0

        async def edit(text: str) -> None:
            if mid is None:
                return
            with contextlib.suppress(MaxApiError):
                await self.client.edit_message(mid, text, chat_key=chat_key(ctx.sub))

        async def progress(done: int, total: int, stats: TickStats) -> None:
            nonlocal last
            if time.monotonic() - last >= SCAN_PROGRESS_EVERY:
                last = time.monotonic()
                await edit(services.scan_progress_text(done, total, stats))

        try:
            stats = await self.scanner.full_scan(progress)
        except Exception as exc:
            log.exception("MAX scan_now failed")
            await edit(f"❌ Ошибка: {escape(str(exc))[:500]}")
            return
        await edit(services.scan_done_text(stats))

    async def _reclassify(self, ctx: Ctx) -> None:
        mid = await self._send(ctx, "🧠 Проверяю отложенные посты моделью…")
        last = 0.0

        async def edit(text: str) -> None:
            if mid is None:
                return
            with contextlib.suppress(MaxApiError):
                await self.client.edit_message(mid, text, chat_key=chat_key(ctx.sub))

        async def progress(done: int, total: int, stats: TickStats) -> None:
            nonlocal last
            if time.monotonic() - last >= SCAN_PROGRESS_EVERY:
                last = time.monotonic()
                await edit(services.reclassify_progress_text(done, total, stats))

        try:
            stats, left = await self.scanner.reclassify_all(progress)
        except Exception as exc:
            log.exception("MAX reclassify failed")
            await edit(f"❌ Ошибка: {escape(str(exc))[:500]}")
            return
        await edit(services.reclassify_done_text(stats, left, self.classifier.auth_error))

    # ---------------------------------------------------------------- ввод
    async def _on_custom_times(self, ctx: Ctx, raw: str) -> None:
        if raw.lower() == "отмена":
            self.states.pop(ctx.sub.chat_id, None)
            await self._show(ctx, await self._main_screen(self.db, ctx.sub, "Отменено."))
            return
        try:
            times = parse_times(raw)
        except ValueError as exc:
            await self._send(ctx, f"⚠️ {escape(str(exc))}. Пример: <code>09:30, 21:00</code>")
            return
        if len(times) > 6:
            await self._send(ctx, "⚠️ Не больше 6 отправок в день.")
            return
        self.states.pop(ctx.sub.chat_id, None)
        sub = await services.reschedule(
            self.db, ctx.sub.chat_id, digest_times=format_times(times).replace(" ", ""), mode="digest"
        )
        await self._show(ctx, services.schedule_screen(sub))

    async def _on_timezone_input(self, ctx: Ctx, raw: str) -> None:
        if raw.lower() == "отмена":
            self.states.pop(ctx.sub.chat_id, None)
            await self._show(ctx, await self._main_screen(self.db, ctx.sub, "Отменено."))
            return
        self.states.pop(ctx.sub.chat_id, None)
        await self._apply_timezone(ctx, raw)

    async def _apply_timezone(self, ctx: Ctx, raw: str) -> None:
        if not services.valid_timezone(raw):
            await self._send(ctx, "⚠️ Неизвестный часовой пояс. Пример: <code>Europe/Moscow</code>")
            return
        sub = await services.reschedule(self.db, ctx.sub.chat_id, timezone=raw)
        await self._show(ctx, services.schedule_screen(sub))

    # -------------------------------------------------------------- кнопки
    async def _dispatch_callback(self, ctx: Ctx, data: CallbackData) -> None:
        db, sub = self.db, ctx.sub
        if isinstance(data, MenuCb):
            section = data.section
            if section == "home":
                self.states.pop(sub.chat_id, None)
                await self._show(ctx, services.home_screen())
            elif section in texts.SOON_TOOLS:
                await self._toast(ctx, texts.soon_toast(section))
            elif section == "t_wmark":
                await self.watermark.open(ctx)
            elif section in texts.LIVE_TOOLS:
                await self._toast(ctx, texts.CIRCLE_MAX_TOAST)
            elif section == "main":
                self.states.pop(sub.chat_id, None)
                await self._show(ctx, await self._main_screen(db, sub))
            elif section == "mode":
                await self._show(ctx, services.mode_screen(sub))
            elif section == "sched":
                await self._show(ctx, services.schedule_screen(sub))
            elif section == "regions":
                await self._show(ctx, await services.regions_screen(db, sub))
            elif section == "status":
                await self._show(ctx, await services.status_screen(db, self.settings, self.scanner, sub))
            elif section == "help":
                await self._show(ctx, await services.help_screen(db, self.settings))
            elif section == "format":
                await self._show(ctx, services.format_screen(sub))
            elif section == "empty":
                await repo.update_subscriber(db, sub.chat_id, notify_empty=0 if sub.notify_empty else 1)
                await self._show(ctx, services.format_screen(await services.refreshed(db, sub)), "Сохранено")
            elif section in ("feed", "feed10"):
                await self._toast(ctx, "Отправляю…")
                size = 10 if section == "feed10" else services.PAGE_SIZE
                self.spawn(self.notifier.deliver_batch(sub, size))
            elif section in ("kinds", "sport"):
                await self._show(ctx, services.kinds_screen(sub))
            elif section == "grades":
                await self._show(ctx, services.grades_screen(sub))
            elif section == "pending":
                await self._show(ctx, await services.pending_screen(db, self.settings, sub))
            elif section == "digest_now":
                await self._toast(ctx, "Отправляю…")
                self.spawn(self.notifier.deliver_digest(sub, manual=True))
            elif section in ("pick", "history"):
                flow = "h" if section == "history" else "n"
                await self._show(ctx, await services.start_pick(db, self.settings, sub, flow))
            elif section in ("pause", "resume"):
                active = section == "resume"
                await repo.update_subscriber(db, sub.chat_id, is_active=1 if active else 0)
                screen = await self._main_screen(db, await services.refreshed(db, sub))
                await self._show(ctx, screen, "Возобновлено" if active else "Пауза")
            else:
                await self._toast(ctx, "Кнопка устарела — откройте /start")
        elif isinstance(data, ModeCb):
            if data.value == "digest":
                sub = await services.reschedule(db, sub.chat_id, mode="digest")
            elif data.value in ("instant", "box"):
                await repo.update_subscriber(db, sub.chat_id, mode=data.value)
                sub = await services.refreshed(db, sub)
            await self._show(ctx, services.mode_screen(sub), "Режим сохранён")
        elif isinstance(data, SchedCb):
            await self._schedule_callback(ctx, data)
        elif isinstance(data, RegionCb):
            await self._region_callback(ctx, data)
        elif isinstance(data, FormatCb):
            await self._show(
                ctx, services.format_screen(await services.set_feed_format(db, sub, data.value)), "Сохранено"
            )
        elif isinstance(data, RegionPostsCb):
            if data.m:
                screen = await services.region_posts_screen(db, self.settings, sub, data.m, data.p)
            else:
                screen = await services.region_pick(db, sub)
            await self._show(ctx, screen)
        elif isinstance(data, FeedbackCb):
            candidate = await repo.get_candidate(db, data.cid)
            if candidate is None:
                await self._toast(ctx, "Запись не найдена")
                return
            markup, toast = await services.apply_feedback(db, candidate, data.action, ctx.user_id)
            card = services.Screen(formatting.format_card(candidate, sub.timezone), markup)
            await self._show(ctx, card, toast)
        elif isinstance(data, KindCb):
            sub, toast = await services.toggle_kind(db, sub, data.value)
            await self._show(ctx, services.kinds_screen(sub), toast)
        elif isinstance(data, GradeCb):
            sub, toast = await services.toggle_grade(db, sub, data.value)
            await self._show(ctx, services.grades_screen(sub), toast)
        elif isinstance(data, PickCb):
            if data.v == "go":
                if not data.k or not data.r:
                    await self._toast(ctx, "Выберите хотя бы один тип и одну территорию")
                    return
                await self._toast(ctx, "Отправляю…")
                self.spawn(self.notifier.deliver_pick(sub, data))
            else:
                await self._show(ctx, await services.pick_screen(db, self.settings, sub, data))
        elif isinstance(data, NoopCb):
            await self._toast(ctx, "Уже отмечено")
        elif isinstance(data, WmCb):
            await self.watermark.on_callback(ctx, data)

    async def _schedule_callback(self, ctx: Ctx, data: SchedCb) -> None:
        sub = ctx.sub
        if data.action == "preset":
            preset = keyboards.SCHEDULE_PRESETS.get(data.value)
            if preset is None:
                await self._toast(ctx, "Кнопка устарела")
                return
            sub = await services.reschedule(self.db, sub.chat_id, digest_times=preset[1], mode="digest")
            await self._show(ctx, services.schedule_screen(sub), "Расписание сохранено")
        elif data.action == "interval":
            try:
                days = max(1, min(30, int(data.value)))
            except ValueError:
                await self._toast(ctx, "Кнопка устарела")
                return
            sub = await services.reschedule(self.db, sub.chat_id, interval_days=days)
            await self._show(ctx, services.schedule_screen(sub), "Частота сохранена")
        elif data.action in ("custom", "tz"):
            self.states[sub.chat_id] = "custom_times" if data.action == "custom" else "timezone"
            await self._toast(ctx, "Жду ответ сообщением")
            await self._send(
                ctx, texts.ask_custom_times() if data.action == "custom" else texts.ask_timezone()
            )

    async def _region_callback(self, ctx: Ctx, data: RegionCb) -> None:
        sub = ctx.sub
        if data.action == "toggle":
            regions = {r.municipality_id: r for r in await repo.list_regions(self.db, sub.profile_id)}
            region = regions.get(data.value)
            if region is None:
                await self._toast(ctx, "Неизвестная территория")
                return
            await repo.set_region_enabled(self.db, sub.profile_id, region.municipality_id, not region.enabled)
            toast = f"{'Включено' if not region.enabled else 'Выключено'}: {region.short_name}"
        elif data.action in ("all", "none"):
            await repo.set_all_regions(self.db, sub.profile_id, data.action == "all")
            toast = "Все территории включены" if data.action == "all" else "Все территории выключены"
        else:
            await self._toast(ctx, "Кнопка устарела")
            return
        await self._show(ctx, await services.regions_screen(self.db, sub), toast)
