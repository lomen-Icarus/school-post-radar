"""Точка входа: сборка зависимостей и запуск бота с планировщиком."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import signal
from typing import Any

from aiogram.exceptions import TelegramUnauthorizedError
from aiogram.utils.token import TokenValidationError

from radar.bot.app import create_bot, create_dispatcher, setup_bot_commands
from radar.classify.llm import ClaudeClassifier
from radar.classify.service import Classifier
from radar.config import Settings
from radar.db.bootstrap import initialize_database
from radar.maxbot.bot import MaxBot
from radar.maxbot.client import MaxClient
from radar.maxbot.runner import MaxRunner
from radar.pipeline.notifier import Notifier
from radar.pipeline.scanner import Scanner
from radar.pipeline.scheduler import build_scheduler
from radar.vk.client import VkClient

log = logging.getLogger(__name__)

SHUTDOWN_GRACE_SECONDS = 30


def setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    for noisy in ("httpx", "httpx2"):  # по строке на каждый HTTP-запрос — забивают консоль панели
        logging.getLogger(noisy).setLevel(logging.WARNING)
    logging.getLogger("apscheduler").setLevel(logging.WARNING)


def build_classifier(settings: Settings) -> Classifier:
    llm = None
    if settings.llm_enabled:
        if settings.classifier_values_swapped:
            log.warning(
                "В .env перепутаны CLASSIFIER_BASE_URL и CLASSIFIER_API_KEY (в адресе ключ, в ключе адрес) — "
                "бот поменял их местами сам; поправьте .env, когда будет удобно"
            )
        base_url = settings.classifier_base_url.strip()
        if base_url and not base_url.lower().startswith(("http://", "https://")):
            # Значение не печатаем: чаще всего сюда по ошибке вставлен ключ.
            log.error(
                "CLASSIFIER_BASE_URL не похож на адрес (должен начинаться с http:// или https://). "
                "Проверьте, не перепутаны ли значения CLASSIFIER_BASE_URL и CLASSIFIER_API_KEY в .env"
            )
        llm = ClaudeClassifier(
            model=settings.claude_model,
            effort=settings.claude_effort,
            use_fallbacks=settings.claude_fallbacks,
            api_key=settings.llm_api_key,
            base_url=settings.classifier_base_url,
        )
        log.info(
            "Классификатор: Claude %s (effort=%s)%s",
            settings.claude_model,
            settings.claude_effort,
            f" через {llm.endpoint}" if llm.custom_endpoint else "",
        )
    else:
        log.warning("ANTHROPIC_API_KEY не задан — классификация только по ключевым словам")
    return Classifier(
        llm, concurrency=settings.classifier_concurrency, min_confidence=settings.min_confidence
    )


def build_vk_client(settings: Settings) -> VkClient | None:
    if not settings.vk_enabled:
        log.warning("VK_ACCESS_TOKEN не задан — опрос сообществ отключён")
        return None
    return VkClient(
        settings.vk_access_token,
        version=settings.vk_api_version,
        rps=settings.vk_rps,
        api_base=settings.vk_api_base,
        use_execute=settings.vk_use_execute,
    )


async def _wait_idle(scanner: Scanner, notifier: Notifier, grace_seconds: float) -> None:
    """Дождаться, пока завершатся текущий тик и отправка, чтобы не оборвать доставку между send и записью."""
    try:
        async with asyncio.timeout(grace_seconds):
            await scanner.wait_idle()
            await notifier.wait_idle()
    except TimeoutError:
        log.warning("Фоновые задачи не завершились за %.0f с — останавливаем принудительно", grace_seconds)


class StartupError(Exception):
    """Ошибка конфигурации при запуске: сообщение уже понятно человеку, трассировка не нужна."""


TELEGRAM_TOKEN_RE = re.compile(r"^\d{5,}:[A-Za-z0-9_-]{30,}$")


def telegram_token_hint(token: str) -> str:
    """Понятное объяснение, почему Telegram не принял BOT_TOKEN (без печати самого токена)."""
    token = token.strip()
    if not TELEGRAM_TOKEN_RE.match(token):
        return (
            "BOT_TOKEN не похож на токен Telegram (ожидается вид 1234567890:AA…, около 46 символов, "
            "без кавычек, пробелов и пояснений). Скопируйте его заново из @BotFather → /mybots → API Token."
        )
    return (
        "Telegram не принял BOT_TOKEN (Unauthorized): токен отозван или от другого бота. "
        "Возьмите актуальный в @BotFather → /mybots → бот → API Token и замените строку BOT_TOKEN в .env."
    )


def build_max(settings: Settings) -> MaxClient | None:
    if not settings.max_enabled:
        return None
    return MaxClient(settings.max_bot_token, api_base=settings.max_api_base)


async def run(settings: Settings) -> None:
    setup_logging(settings.log_level)
    if not settings.telegram_enabled and not settings.max_enabled:
        raise StartupError("Не задан ни BOT_TOKEN (Telegram), ни MAX_BOT_TOKEN (MAX) — боту некуда писать.")
    db = await initialize_database(settings.db_path, settings.registry_seed_path)
    vk = build_vk_client(settings)
    classifier = build_classifier(settings)
    max_client = build_max(settings)
    bot = None
    if settings.telegram_enabled:
        try:
            bot = create_bot(settings)
        except TokenValidationError:
            hint = telegram_token_hint(settings.bot_token)
            if max_client is None:
                await db.close()
                raise StartupError(hint) from None
            log.error("%s Продолжаю только в MAX.", hint)
    notifier = Notifier(bot, db, settings, max_client=max_client)
    scanner = Scanner(db, vk, classifier, settings, on_new_candidates=notifier.deliver_instant)
    scheduler = build_scheduler(settings, scanner, notifier, db)
    dp = (
        create_dispatcher(settings, db, scanner=scanner, notifier=notifier, classifier=classifier)
        if bot is not None
        else None
    )
    max_bot = (
        MaxBot(max_client, db, settings, scanner=scanner, notifier=notifier, classifier=classifier)
        if max_client is not None
        else None
    )
    max_runner = MaxRunner(max_bot, settings) if max_bot is not None else None

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:  # Windows
            pass

    failure: BaseException | None = None
    polling: asyncio.Task[None] | None = None
    max_task: asyncio.Task[None] | None = None
    try:
        if bot is not None:
            try:
                await setup_bot_commands(bot, settings)
            except TelegramUnauthorizedError:
                hint = telegram_token_hint(settings.bot_token)
                if max_client is None:
                    raise StartupError(hint) from None
                log.error(hint)
                log.error("Продолжаю только в MAX, Telegram отключён до исправления BOT_TOKEN")
                await bot.session.close()
                bot, dp = None, None
        scheduler.start()
        channels = ", ".join(n for n, on in (("Telegram", bot), ("MAX", max_client)) if on is not None)
        log.info(
            "Бот запущен (%s). Окна сканирования: %s (%s)", channels, settings.scan_windows, settings.timezone
        )
        watched: set[asyncio.Task[Any]] = set()
        if dp is not None and bot is not None:
            polling = asyncio.create_task(dp.start_polling(bot, handle_signals=False))
            watched.add(polling)
        if max_runner is not None:
            max_task = asyncio.create_task(max_runner.run())
            watched.add(max_task)
        stopper = asyncio.create_task(stop_event.wait())
        while True:
            done, _ = await asyncio.wait({*watched, stopper}, return_when=asyncio.FIRST_COMPLETED)
            if stopper in done:
                break
            for task in done:
                watched.discard(task)
                if task.cancelled():
                    continue
                exc = task.exception()
                if task is polling:
                    failure = exc  # без опроса Telegram дальше работать нельзя
                elif exc is not None:
                    log.error("Бот MAX остановился с ошибкой — Telegram продолжает работу", exc_info=exc)
            if polling is not None and polling.done():
                break
            if not watched:  # MAX выключился сам (например, неверный токен), а Telegram не настроен
                break
        stopper.cancel()
    finally:
        if scheduler.running:
            scheduler.pause()  # новые задачи не стартуют, текущие дорабатывают
            await _wait_idle(scanner, notifier, SHUTDOWN_GRACE_SECONDS)
            scheduler.shutdown(wait=False)
        if dp is not None and polling is not None and not polling.done():
            try:
                await dp.stop_polling()
            except RuntimeError:  # polling уже завершился
                pass
            polling.cancel()
            try:
                await polling
            except (asyncio.CancelledError, Exception):
                pass
        if max_runner is not None:
            await max_runner.stop()
        if max_task is not None and not max_task.done():
            with contextlib.suppress(TimeoutError, asyncio.CancelledError, Exception):
                await asyncio.wait_for(asyncio.shield(max_task), timeout=5)
        if max_task is not None and not max_task.done():
            max_task.cancel()
            try:
                await max_task
            except (asyncio.CancelledError, Exception):
                pass
        if max_bot is not None:
            await max_bot.wait_background(SHUTDOWN_GRACE_SECONDS)
        if vk is not None:
            await vk.close()
        if bot is not None:
            await bot.session.close()
        if max_client is not None:
            await max_client.close()
        await db.close()
        log.info("Бот остановлен")
    if failure is not None:
        log.error("Опрос Telegram завершился с ошибкой", exc_info=failure)
        raise failure
