"""Сборка Telegram-бота: диспетчер, роутеры, middleware, команды."""

from __future__ import annotations

import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand, BotCommandScopeChat

from radar.bot.handlers import admin, circle, feedback, picks, regions, start, status, watermark
from radar.bot.handlers import settings as settings_handlers
from radar.bot.middlewares import AccessMiddleware, SubscriberMiddleware
from radar.config import Settings
from radar.db.connection import Database

log = logging.getLogger(__name__)

USER_COMMANDS = [
    BotCommand(command="start", description="Главное меню"),
    BotCommand(command="radar", description="Победы Абитуриента"),
    BotCommand(command="circle", description="Кружочек из видео"),
    BotCommand(command="watermark", description="Знак ВИШ на фото"),
    BotCommand(command="settings", description="Настройки уведомлений"),
    BotCommand(command="regions", description="Территории"),
    BotCommand(command="status", description="Что происходит сейчас"),
    BotCommand(command="digest", description="Прислать накопленное сейчас"),
    BotCommand(command="posts", description="Следующие 5 достижений"),
    BotCommand(command="region", description="Достижения одного округа или города"),
    BotCommand(command="sent", description="Уже отправленное: подборка"),
    BotCommand(command="pause", description="Пауза уведомлений"),
    BotCommand(command="resume", description="Возобновить уведомления"),
    BotCommand(command="help", description="Помощь"),
]
ADMIN_COMMANDS = [
    *USER_COMMANDS,
    BotCommand(command="scan_now", description="Полный обход сообществ сейчас"),
    BotCommand(command="reclassify", description="Проверить моделью отложенные посты"),
    BotCommand(command="resolve", description="Разрешить короткие адреса ВК"),
    BotCommand(command="stats", description="Статистика бота"),
    BotCommand(command="check", description="Проверить классификатор на посте"),
]


def create_bot(settings: Settings) -> Bot:
    session = None
    if settings.telegram_api_url.strip():
        server = TelegramAPIServer.from_base(
            settings.telegram_api_url.strip(), is_local=settings.telegram_api_local
        )
        session = AiohttpSession(api=server)
        log.info("Telegram Bot API: свой сервер %s", settings.telegram_api_url.strip())
    return Bot(
        token=settings.bot_token,
        session=session,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML, link_preview_is_disabled=True),
    )


def create_dispatcher(settings: Settings, db: Database, **deps: object) -> Dispatcher:
    dp = Dispatcher(storage=MemoryStorage())
    dp["settings"] = settings
    dp["db"] = db
    for name, dep in deps.items():
        dp[name] = dep
    access = AccessMiddleware(settings)
    subscriber_mw = SubscriberMiddleware(db, settings)
    dp.message.outer_middleware(access)
    dp.callback_query.outer_middleware(access)
    dp.message.middleware(subscriber_mw)
    dp.callback_query.middleware(subscriber_mw)
    dp.include_router(start.build_router())
    dp.include_router(settings_handlers.build_router())
    # После настроек: их текстовые шаги привязаны к FSM и должны срабатывать раньше ожидания «Кружочка».
    dp.include_router(circle.build_router(settings, db))
    dp.include_router(watermark.build_router(settings, db))
    dp.include_router(regions.build_router())
    dp.include_router(status.build_router())
    dp.include_router(picks.build_router())
    dp.include_router(feedback.build_router())
    dp.include_router(admin.build_router(settings))
    return dp


async def drop_stale_webhook(bot: Bot) -> None:
    """Бот получает обновления опросом; оставшийся webhook (например, от прежнего сервиса на этом же токене)
    заставил бы Telegram отвечать на getUpdates ошибкой Conflict, и бот молча не видел бы сообщений."""
    info = await bot.get_webhook_info()
    if info.url:
        log.warning("У бота был webhook на %s — снимаю его, иначе опрос Telegram не работает", info.url)
        await bot.delete_webhook(drop_pending_updates=False)


async def setup_bot_commands(bot: Bot, settings: Settings) -> None:
    await drop_stale_webhook(bot)
    await bot.set_my_commands(USER_COMMANDS)
    for admin_id in settings.admin_ids:
        try:
            await bot.set_my_commands(ADMIN_COMMANDS, scope=BotCommandScopeChat(chat_id=admin_id))
        except Exception as exc:  # админ мог ещё не начать диалог с ботом
            log.debug("Не удалось задать команды для %s: %s", admin_id, exc)
    try:
        await bot.set_my_short_description("Достижения учеников школ Чувашии из ВК — в Telegram")
        await bot.set_my_description(
            "Победы Абитуриента: дважды в день просматривает ленты ВК школ Чувашии и присылает посты, "
            "где ученики победили, стали призёрами или поступили — чтобы факультет успел поздравить их."
        )
    except Exception as exc:
        log.debug("Не удалось задать описание бота: %s", exc)
