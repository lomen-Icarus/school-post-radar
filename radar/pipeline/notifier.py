"""Доставка карточек и дайджестов подписчикам."""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import InlineKeyboardMarkup, LinkPreviewOptions

from radar.bot import formatting, picker
from radar.bot.callbacks import PickCb
from radar.bot.keyboards import card_keyboard, more_keyboard, pick_done_keyboard
from radar.config import Settings
from radar.db import repo
from radar.db.connection import Database
from radar.pipeline.schedule import next_digest_after_send
from radar.utils.timeutil import humanize_local, now_utc

if TYPE_CHECKING:
    from radar.maxbot.client import MaxClient

log = logging.getLogger(__name__)


class Notifier:
    """Рассылка подписчикам Telegram (bot) и MAX (max_client); любой из них может быть не настроен."""

    def __init__(
        self, bot: Bot | None, db: Database, settings: Settings, *, max_client: MaxClient | None = None
    ) -> None:
        self.bot = bot
        self.max_client = max_client
        self.db = db
        self.settings = settings
        self._send_lock = asyncio.Lock()

    @property
    def busy(self) -> bool:
        return self._send_lock.locked()

    async def wait_idle(self) -> None:
        async with self._send_lock:
            pass

    # ------------------------------------------------------------ helpers
    async def _send(
        self, sub: repo.Subscriber, text: str, reply_markup: InlineKeyboardMarkup | None = None
    ) -> int | str | None:
        """Отправить сообщение подписчику в его мессенджер. None — если не отправлено (чат недоступен и т.п.)."""
        if sub.platform == "max":
            return await self._send_max(sub, text, reply_markup)
        if self.bot is None:
            log.debug("Telegram не настроен — пропускаю подписчика %s", sub.chat_id)
            return None
        kwargs: dict[str, Any] = {"reply_markup": reply_markup} if reply_markup is not None else {}
        return await self._send_telegram(sub.chat_id, sub.platform_chat_id, text, **kwargs)

    async def _send_telegram(self, chat_id: int, tg_chat_id: int, text: str, **kwargs: Any) -> int | None:
        """Отправить сообщение с обработкой лимитов Telegram. None — если чат недоступен."""
        assert self.bot is not None
        for attempt in range(3):
            await asyncio.sleep(0.05)  # пауза ДО отправки: после send_message сразу фиксируем доставку
            try:
                msg = await self.bot.send_message(
                    tg_chat_id, text, link_preview_options=LinkPreviewOptions(is_disabled=True), **kwargs
                )
                return msg.message_id
            except TelegramRetryAfter as exc:
                log.warning("Telegram: flood control, ждём %sс", exc.retry_after)
                await asyncio.sleep(exc.retry_after + 0.5)
            except TelegramForbiddenError:
                log.info("Чат %s заблокировал бота — ставим на паузу", tg_chat_id)
                await repo.update_subscriber(self.db, chat_id, is_active=0)
                return None
            except TelegramBadRequest as exc:
                if "chat not found" in str(exc).lower():
                    await repo.update_subscriber(self.db, chat_id, is_active=0)
                    return None
                log.error(
                    "Telegram: не удалось отправить в %s: %s (попытка %d)", tg_chat_id, exc, attempt + 1
                )
                if attempt == 2:
                    return None
                await asyncio.sleep(1.0)
        return None

    async def _send_max(
        self, sub: repo.Subscriber, text: str, reply_markup: InlineKeyboardMarkup | None
    ) -> str | None:
        from radar.maxbot.bot import address
        from radar.maxbot.client import MaxApiError
        from radar.maxbot.markup import to_max_attachments

        if self.max_client is None:
            log.debug("MAX не настроен — пропускаю подписчика %s", sub.chat_id)
            return None
        for attempt in range(3):
            try:
                mid = await self.max_client.send_message(
                    text, attachments=to_max_attachments(reply_markup), **address(sub)
                )
                return mid or ""
            except MaxApiError as exc:
                if exc.chat_unavailable:
                    log.info("MAX: чат %s недоступен (%s) — ставим на паузу", sub.platform_chat_id, exc.code)
                    await repo.update_subscriber(self.db, sub.chat_id, is_active=0)
                    return None
                log.error(
                    "MAX: не удалось отправить в %s: %s (попытка %d)", sub.platform_chat_id, exc, attempt + 1
                )
                if attempt == 2:
                    return None
                await asyncio.sleep(1.0 + attempt)
        return None

    def _filter_regions(self, items: list[repo.Candidate], enabled: set[str]) -> list[repo.Candidate]:
        return filter_for_subscriber(items, enabled)

    def _window_hours(self, sub: repo.Subscriber) -> int:
        return window_hours(self.settings, sub)

    async def _pending_for(self, sub: repo.Subscriber) -> list[repo.Candidate]:
        return await pending_for(self.db, self.settings, sub)

    # ------------------------------------------------------------ instant
    async def deliver_instant(self, candidate_ids: list[int] | None = None) -> int:
        """Отправить подписчикам в режиме «сразу» всё ещё не доставленное (pull-модель: сбой не теряет посты)."""
        subs = await repo.list_active_subscribers(self.db, mode="instant")
        if not subs:
            return 0
        sent = 0
        async with self._send_lock:
            for sub in subs:
                for c in await self._pending_for(sub):
                    mid = await self._send(
                        sub,
                        formatting.format_card(c, sub.timezone),
                        reply_markup=card_keyboard(c.candidate_id, c.url),
                    )
                    if mid is None:
                        break
                    await repo.record_delivery(
                        self.db, sub.chat_id, c.owner_id, c.post_id, "instant", _int_or_none(mid)
                    )
                    await self.db.commit()
                    sent += 1
        return sent

    # ------------------------------------------------------------- digest
    async def deliver_digest(self, sub: repo.Subscriber, *, manual: bool = False) -> int:
        """Собрать и отправить дайджест подписчику. Возвращает число достижений в нём.

        Расписание сдвигается всегда (кроме ручного вызова), даже если отправка не удалась:
        недоставленные посты останутся в очереди и уйдут в следующий раз.
        """
        expected_next = sub.next_digest_at
        try:
            return await self._deliver_digest_inner(sub, manual=manual)
        finally:
            if not manual:
                # Настройки перечитываем: пользователь мог сменить расписание, пока шла отправка.
                fresh = await repo.get_subscriber(self.db, sub.chat_id) or sub
                sent_at = now_utc()
                nxt = next_digest_after_send(sent_at, fresh.digest_times, fresh.interval_days, fresh.timezone)
                await repo.advance_digest_schedule(self.db, sub.chat_id, expected_next, sent_at, nxt)

    async def _deliver_digest_inner(self, sub: repo.Subscriber, *, manual: bool) -> int:
        channel = "manual" if manual else "digest"
        async with self._send_lock:
            # Выборка под замком: ручной /digest и плановый дайджест не отправят одно и то же дважды.
            items = await self._pending_for(sub)
            if not items:
                if sub.notify_empty or manual:
                    await self._send(
                        sub,
                        f"🏆 Новых достижений за последние {self._window_hours(sub)} ч не найдено.",
                    )
                return 0
            when = humanize_local(now_utc(), sub.timezone)
            header = formatting.digest_header(len(items), sub.timezone, when)
            delivered = 0
            if sub.digest_format == "list":
                for text, chunk_items in formatting.format_digest_list(
                    items, sub.timezone, header, style=sub.list_style
                ):
                    if await self._send(sub, text) is None:
                        break
                    for c in chunk_items:
                        await repo.record_delivery(self.db, sub.chat_id, c.owner_id, c.post_id, channel, None)
                    await self.db.commit()
                    delivered += len(chunk_items)
            else:
                if await self._send(sub, header) is None:
                    return 0
                for c in items:
                    mid = await self._send(
                        sub,
                        formatting.format_card(c, sub.timezone),
                        reply_markup=card_keyboard(c.candidate_id, c.url),
                    )
                    if mid is None:
                        break
                    await repo.record_delivery(
                        self.db, sub.chat_id, c.owner_id, c.post_id, channel, _int_or_none(mid)
                    )
                    delivered += 1
            await self.db.commit()
        return delivered

    async def deliver_batch(self, sub: repo.Subscriber, limit: int = 5) -> tuple[int, int]:
        """Прислать по запросу следующие `limit` ещё не отправленных достижений (/posts, кнопка «Ещё 5»).

        Формат — как у дайджеста подписчика: карточки по одной или одним сообщением. Отправленное
        отмечается доставленным, поэтому в дайджест оно уже не попадёт. Возвращает (отправлено, осталось).
        """
        async with self._send_lock:
            items = await self._pending_for(sub)
            batch, rest = items[:limit], len(items) - min(limit, len(items))
            delivered = 0
            if sub.digest_format == "list" and batch:
                header = f"<b>📥 {len(batch)} из {len(items)}</b>"
                for text, chunk in formatting.format_digest_list(
                    batch, sub.timezone, header, style=sub.list_style
                ):
                    if await self._send(sub, text) is None:
                        break
                    for c in chunk:
                        await repo.record_delivery(
                            self.db, sub.chat_id, c.owner_id, c.post_id, "manual", None
                        )
                    delivered += len(chunk)
            else:
                for c in batch:
                    mid = await self._send(
                        sub,
                        formatting.format_card(c, sub.timezone),
                        reply_markup=card_keyboard(c.candidate_id, c.url),
                    )
                    if mid is None:
                        break
                    await repo.record_delivery(
                        self.db, sub.chat_id, c.owner_id, c.post_id, "manual", _int_or_none(mid)
                    )
                    delivered += 1
            await self.db.commit()
            rest += len(batch) - delivered
            if delivered or not batch:
                await self._send(
                    sub, formatting.batch_footer(delivered, rest), reply_markup=more_keyboard(rest, limit)
                )
        return delivered, rest

    async def deliver_pick(self, sub: repo.Subscriber, pick: PickCb) -> int:
        """Отправить подборку (кнопка «Отправить» на экране подборки). Возвращает число отправленных постов.

        Накопленное (f=n) отмечается доставленным, как ручной /digest; уже отправленное (f=h) — просто
        повтор, доставки не меняются. Карточек за раз не больше CARDS_LIMIT, строк списка — LIST_LIMIT.
        """
        async with self._send_lock:
            items = await picker.fetch(self.db, self.settings, sub, pick)
            record = pick.f == "n"
            fmt = picker.FORMATS.get(pick.o, "cards")
            limit = picker.CARDS_LIMIT if fmt == "cards" else picker.LIST_LIMIT
            if pick.n > 0:
                limit = min(limit, pick.n)
            # Накопленное после отправки уходит из выборки само; уже отправленное листаем сдвигом.
            offset = pick.a if pick.f == "h" else 0
            total = len(items)
            items = items[offset:]
            batch = items[:limit]
            again = picker.with_(pick, a=0, v="")
            if not batch:
                await self._send(
                    sub,
                    "🤷 По выбранным параметрам ничего не нашлось.",
                    reply_markup=pick_done_keyboard(again),
                )
                return 0
            title = picker.FLOW_TITLES.get(pick.f, "🎛 Подборка")
            shown = f"{offset + 1}–{offset + len(batch)} из {total}" if len(batch) < total else str(total)
            header = f"<b>{title}: {shown}</b>\n{picker.describe(pick)}"
            delivered = 0
            if fmt == "cards":
                if await self._send(sub, header) is None:
                    return 0
                for c in batch:
                    mid = await self._send(
                        sub,
                        formatting.format_card(c, sub.timezone),
                        reply_markup=card_keyboard(c.candidate_id, c.url, done=c.review_status == "done"),
                    )
                    if mid is None:
                        break
                    if record:
                        await repo.record_delivery(
                            self.db, sub.chat_id, c.owner_id, c.post_id, "manual", _int_or_none(mid)
                        )
                        await self.db.commit()
                    delivered += 1
            else:
                group_by = {"r": "region", "t": "kind"}.get(pick.s)
                for text, chunk in formatting.format_digest_list(
                    batch,
                    sub.timezone,
                    header,
                    style="links" if fmt == "links" else "titles",
                    group_by=group_by,
                    with_date=True,
                ):
                    if await self._send(sub, text) is None:
                        break
                    if record:
                        for c in chunk:
                            await repo.record_delivery(
                                self.db, sub.chat_id, c.owner_id, c.post_id, "manual", None
                            )
                        await self.db.commit()
                    delivered += len(chunk)
            rest = len(items) - delivered
            more = picker.with_(pick, a=offset + delivered if pick.f == "h" else 0, v="go")
            footer = f"Отправлено {delivered}. Осталось: <b>{rest}</b>." if rest else f"Готово: {delivered}."
            await self._send(sub, footer, reply_markup=pick_done_keyboard(again, more, rest))
        return delivered

    async def dispatch_due_digests(self) -> int:
        """Вызывается планировщиком раз в минуту: отправить дайджесты, чьё время пришло."""
        due = await repo.list_due_digests(self.db, now_utc())
        total = 0
        for sub in due:
            try:
                total += await self.deliver_digest(sub)
            except Exception:  # один подписчик не должен ломать рассылку остальным
                log.exception("Ошибка отправки дайджеста %s", sub.chat_id)
        return total


def _int_or_none(mid: int | str | None) -> int | None:
    """deliveries.message_id хранит id сообщения Telegram; у MAX id строковые (mid) — их не храним."""
    return mid if isinstance(mid, int) else None


def window_hours(settings: Settings, sub: repo.Subscriber) -> int:
    """Глубина выборки: не меньше LOOKBACK_HOURS, для «коробки» — BOX_LOOKBACK_HOURS (её открывают когда
    удобно), а для редких дайджестов — весь интервал с запасом."""
    if sub.is_box:
        return max(settings.lookback_hours, settings.box_lookback_hours)
    if sub.mode == "digest" and sub.interval_days > 1:
        return max(settings.lookback_hours, sub.interval_days * 24 + 12)
    return settings.lookback_hours


async def pending_for(db: Database, settings: Settings, sub: repo.Subscriber) -> list[repo.Candidate]:
    """Накопленное для подписчика по его настройкам (то, что уйдёт в ближайший дайджест)."""
    since = now_utc() - timedelta(hours=window_hours(settings, sub))
    items = await repo.list_pending_for_chat(db, sub.chat_id, since, settings.min_confidence)
    enabled = await repo.enabled_region_ids(db, sub.profile_id)
    return filter_for_subscriber(
        items, enabled, excluded_kinds=sub.excluded_kinds, excluded_grades=sub.excluded_grades
    )


def filter_for_subscriber(
    items: list[repo.Candidate],
    enabled_regions: set[str],
    *,
    excluded_kinds: frozenset[str] | set[str] = frozenset(),
    excluded_grades: frozenset[int] | set[int] = frozenset(),
) -> list[repo.Candidate]:
    """Территории подписчика (пост без территории показываем всем), без отключённых типов постов и классов."""
    out: list[repo.Candidate] = []
    for c in items:
        if excluded_kinds and picker.candidate_kind(c) in excluded_kinds:
            continue
        if excluded_grades and not picker.grades_ok(c, excluded_grades):
            continue
        if not c.municipality_ids or any(m in enabled_regions for m in c.municipality_ids):
            out.append(c)
    return out
