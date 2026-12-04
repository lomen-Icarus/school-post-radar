"""Получение событий MAX: long polling или webhook.

* polling (по умолчанию) — бот сам опрашивает GET /updates; работает на любом хостинге, домен не нужен.
  MAX называет этот способ подходящим для разработки и ограничивает его по частоте и сроку хранения
  событий, но для радара (единицы нажатий в минуту) этого с запасом хватает.
* webhook — MAX присылает события на MAX_WEBHOOK_URL (только https на 443 порту с сертификатом от
  доверенного центра); бот слушает MAX_WEBHOOK_HOST:MAX_WEBHOOK_PORT за обратным прокси и проверяет
  заголовок X-Max-Bot-Api-Secret.

Polling и webhook одновременно не работают: при запуске в режиме polling подписки на webhook снимаются.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import logging
from typing import Any
from urllib.parse import urlsplit

from radar.config import Settings
from radar.maxbot.bot import UPDATE_TYPES, MaxBot
from radar.maxbot.client import MaxApiError

log = logging.getLogger(__name__)

POLL_TIMEOUT = 30
MAX_BACKOFF = 60.0
SECRET_HEADER = "X-Max-Bot-Api-Secret"


class MaxRunner:
    def __init__(self, bot: MaxBot, settings: Settings) -> None:
        self.bot = bot
        self.settings = settings
        self._stop = asyncio.Event()
        self._web_runner: Any = None

    async def run(self) -> None:
        """Работает до stop(). Ошибки сети переживает сам; неверный токен — выключает только MAX."""
        try:
            me = await self.bot.setup()
        except MaxApiError as exc:
            if exc.status == 401:
                log.error("MAX: токен не принят (%s) — бот в MAX не запущен, Telegram работает", exc)
                return
            raise
        log.info(
            "MAX: бот %s (@%s) запущен, режим %s",
            me.get("first_name"),
            me.get("username"),
            self.settings.max_mode,
        )
        if self.settings.max_mode == "webhook":
            await self._run_webhook()
        else:
            await self._run_polling()

    async def stop(self) -> None:
        self._stop.set()
        if self._web_runner is not None:
            await self._web_runner.cleanup()
            self._web_runner = None

    # -------------------------------------------------------------- polling
    async def _drop_webhooks(self) -> None:
        try:
            subs = await self.bot.client.list_subscriptions()
        except MaxApiError as exc:
            log.warning("MAX: не удалось получить подписки webhook: %s", exc)
            return
        for sub in subs:
            url = sub.get("url")
            if url:
                log.warning(
                    "MAX: снимаю подписку webhook %s — в режиме polling события туда уходили бы мимо", url
                )
                with contextlib.suppress(MaxApiError):
                    await self.bot.client.unsubscribe(url)

    async def _run_polling(self) -> None:
        await self._drop_webhooks()
        marker: int | None = None
        backoff = 1.0
        while not self._stop.is_set():
            poll = asyncio.create_task(
                self.bot.client.get_updates(marker, poll_seconds=POLL_TIMEOUT, types=UPDATE_TYPES)
            )
            stopper = asyncio.create_task(self._stop.wait())
            try:
                done, _ = await asyncio.wait({poll, stopper}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                stopper.cancel()
                if not poll.done():  # остановка (или отмена задачи) посреди долгого запроса
                    poll.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await poll
            if poll not in done:
                break
            try:
                data = poll.result()
            except MaxApiError as exc:
                if exc.status == 401:
                    log.error("MAX: токен больше не принимается (%s) — опрос MAX остановлен", exc)
                    return
                log.warning("MAX: ошибка опроса (%s), повтор через %.0f с", exc, backoff)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._stop.wait(), timeout=backoff)
                backoff = min(backoff * 2, MAX_BACKOFF)
                continue
            backoff = 1.0
            for update in (data or {}).get("updates") or []:
                await self.bot.handle_update(update)
            if (data or {}).get("marker") is not None:
                marker = data["marker"]

    # -------------------------------------------------------------- webhook
    async def _run_webhook(self) -> None:
        from aiohttp import web  # aiohttp ставится вместе с aiogram

        secret = self.settings.max_webhook_secret
        path = urlsplit(self.settings.max_webhook_url).path or "/"

        async def handle(request: web.Request) -> web.Response:
            if not hmac.compare_digest(request.headers.get(SECRET_HEADER, ""), secret):
                return web.Response(status=401)
            try:
                update = await request.json()
            except ValueError:
                return web.Response(status=400)
            # Отвечаем сразу: MAX ждёт 200 не дольше 30 секунд, обработка идёт в фоне.
            self.bot.spawn(self.bot.handle_update(update))
            return web.Response(text="ok")

        app = web.Application()
        app.router.add_post(path, handle)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, self.settings.max_webhook_host, self.settings.max_webhook_port)
        await site.start()
        self._web_runner = runner
        log.info(
            "MAX: webhook слушает %s:%s%s",
            self.settings.max_webhook_host,
            self.settings.max_webhook_port,
            path,
        )
        await self.bot.client.subscribe(self.settings.max_webhook_url, secret, UPDATE_TYPES)
        await self._stop.wait()
