"""Минимальный асинхронный клиент Bot API мессенджера MAX (https://dev.max.ru/docs-api).

Только то, что нужно радару: сообщения с inline-клавиатурой, ответы на нажатия кнопок, команды,
long polling, подписка на webhook и файлы (скачать вложение, загрузить и отправить файл). Особенности API, которые здесь учтены:

* сервер ``platform-api2.max.ru``; токен передаётся заголовком ``Authorization`` (query больше не принимается);
* сертификат сервера выдан удостоверяющим центром Минцифры — корневой сертификат лежит рядом
  (``russian_trusted_root_ca.pem``, взят с gu-st.ru) и добавляется к стандартному набору certifi;
* общий лимит 30 запросов в секунду, и не больше 2 сообщений / правок / ответов в секунду в один чат;
* часть методов сообщает об ошибке ответом 200 с ``{"success": false, "code": ...}``.
"""

from __future__ import annotations

import asyncio
import logging
import ssl
import time
from pathlib import Path
from typing import Any

import certifi
import httpx

log = logging.getLogger(__name__)

DEFAULT_API_BASE = "https://platform-api2.max.ru"
RUSSIAN_TRUSTED_ROOT_CA = Path(__file__).with_name("russian_trusted_root_ca.pem")

TEXT_LIMIT = 4000
PER_CHAT_INTERVAL = 0.55  # «не более двух сообщений в секунду в один диалог, групповой чат или канал»
RETRY_STATUSES = {429, 500, 502, 503, 504}
ATTACHMENT_RETRY_DELAYS = (0.5, 1.0, 2.0, 4.0, 8.0)


class MaxApiError(Exception):
    def __init__(self, status: int, code: str, message: str, method: str = "") -> None:
        super().__init__(f"MAX API {method} HTTP {status} {code}: {message}")
        self.status = status
        self.code = code
        self.message = message
        self.method = method

    @property
    def chat_unavailable(self) -> bool:
        """Бот остановлен пользователем, удалён из чата или чата больше нет: писать туда бессмысленно."""
        return self.status in (403, 404) or self.code in {"chat.denied", "chat.not.found", "not.found"}


def build_ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context(cafile=certifi.where())
    ctx.load_verify_locations(cafile=str(RUSSIAN_TRUSTED_ROOT_CA))
    return ctx


class _Pacer:
    """Глобальный лимит частоты и пауза между запросами в один и тот же чат."""

    def __init__(self, rps: float, per_chat_interval: float = PER_CHAT_INTERVAL) -> None:
        self._interval = 1.0 / rps
        self._per_chat_interval = per_chat_interval
        self._lock = asyncio.Lock()
        self._last = 0.0
        self._per_chat: dict[str, float] = {}
        self._chat_locks: dict[str, asyncio.Lock] = {}

    async def wait(self, chat_key: str | None) -> None:
        if chat_key is not None:
            lock = self._chat_locks.setdefault(chat_key, asyncio.Lock())
            async with lock:
                delay = self._per_chat.get(chat_key, 0.0) + self._per_chat_interval - time.monotonic()
                if delay > 0:
                    await asyncio.sleep(delay)
                self._per_chat[chat_key] = time.monotonic()
            if len(self._per_chat) > 5000:  # не копим память на тысячах чатов
                cutoff = time.monotonic() - 60
                for key in [k for k, t in self._per_chat.items() if t < cutoff]:
                    self._per_chat.pop(key, None)
                    self._chat_locks.pop(key, None)
        async with self._lock:
            delay = self._last + self._interval - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            self._last = time.monotonic()


def inline_keyboard(rows: list[list[dict[str, Any]]]) -> dict[str, Any]:
    return {"type": "inline_keyboard", "payload": {"buttons": rows}}


class MaxClient:
    def __init__(
        self,
        token: str,
        *,
        api_base: str = DEFAULT_API_BASE,
        rps: float = 20.0,
        per_chat_interval: float = PER_CHAT_INTERVAL,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.api_base = api_base.rstrip("/")
        self._pacer = _Pacer(rps, per_chat_interval)
        kwargs: dict[str, Any] = {
            "headers": {"Authorization": token, "User-Agent": "school-post-radar"},
            "timeout": httpx.Timeout(30.0, connect=10.0),
        }
        self._transport = transport
        self._verify: ssl.SSLContext | None = None
        if transport is not None:
            kwargs["transport"] = transport
        else:
            self._verify = build_ssl_context()
            kwargs["verify"] = self._verify
        self._http = httpx.AsyncClient(**kwargs)

    async def close(self) -> None:
        await self._http.aclose()

    # ------------------------------------------------------------------ core
    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
        chat_key: str | None = None,
        http_timeout: float | None = None,
        retries: int = 3,
    ) -> Any:
        clean = {k: v for k, v in (params or {}).items() if v is not None}
        for attempt in range(1, retries + 1):
            await self._pacer.wait(chat_key)
            try:
                resp = await self._http.request(
                    method,
                    self.api_base + path,
                    params=clean,
                    json=json,
                    timeout=http_timeout if http_timeout is not None else httpx.USE_CLIENT_DEFAULT,
                )
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                if attempt == retries:
                    raise MaxApiError(-1, "network", str(exc), f"{method} {path}") from exc
                await asyncio.sleep(attempt)
                continue
            if resp.status_code in RETRY_STATUSES and attempt < retries:
                delay = _retry_after(resp)
                delay = float(attempt) if delay is None else delay
                log.warning("MAX %s %s → HTTP %s, повтор через %.1f с", method, path, resp.status_code, delay)
                await asyncio.sleep(delay)
                continue
            data = _json_or_none(resp)
            if resp.status_code >= 400:
                code = str(data.get("code", "")) if isinstance(data, dict) else ""
                message = str(data.get("message", "")) if isinstance(data, dict) else resp.text[:300]
                raise MaxApiError(resp.status_code, code, message, f"{method} {path}")
            if isinstance(data, dict) and data.get("success") is False:
                raise MaxApiError(
                    resp.status_code,
                    str(data.get("code", "")),
                    str(data.get("message", "")),
                    f"{method} {path}",
                )
            return data
        raise AssertionError("unreachable")

    # ---------------------------------------------------------------- методы
    async def get_me(self) -> dict[str, Any]:
        return await self.request("GET", "/me")

    async def set_commands(self, commands: list[tuple[str, str]]) -> None:
        await self.request(
            "PATCH",
            "/me/commands",
            json={"commands": [{"name": name, "description": desc} for name, desc in commands]},
        )

    async def get_updates(
        self, marker: int | None, *, poll_seconds: int = 30, limit: int = 100, types: list[str] | None = None
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"timeout": poll_seconds, "limit": limit, "marker": marker}
        if types:
            params["types"] = ",".join(types)
        return await self.request("GET", "/updates", params=params, http_timeout=poll_seconds + 15, retries=1)

    async def send_message(
        self,
        text: str,
        *,
        user_id: int | None = None,
        chat_id: int | None = None,
        attachments: list[dict[str, Any]] | None = None,
        fmt: str = "html",
    ) -> str | None:
        """Отправить сообщение; возвращает его mid."""
        if (user_id is None) == (chat_id is None):
            raise ValueError("нужен ровно один адресат: user_id или chat_id")
        body: dict[str, Any] = {"text": text[:TEXT_LIMIT], "format": fmt}
        if attachments:
            body["attachments"] = attachments
        data = await self.request(
            "POST",
            "/messages",
            params={"user_id": user_id, "chat_id": chat_id, "disable_link_preview": "true"},
            json=body,
            chat_key=f"u{user_id}" if user_id is not None else f"c{chat_id}",
        )
        message = (data or {}).get("message") or {}
        return (message.get("body") or {}).get("mid")

    async def edit_message(
        self,
        mid: str,
        text: str,
        *,
        attachments: list[dict[str, Any]] | None = None,
        fmt: str = "html",
        chat_key: str | None = None,
    ) -> None:
        body: dict[str, Any] = {"text": text[:TEXT_LIMIT], "format": fmt, "attachments": attachments or []}
        await self.request("PUT", "/messages", params={"message_id": mid}, json=body, chat_key=chat_key)

    async def answer_callback(
        self,
        callback_id: str,
        *,
        text: str | None = None,
        attachments: list[dict[str, Any]] | None = None,
        notification: str | None = None,
        chat_key: str | None = None,
    ) -> None:
        """Ответ на нажатие кнопки: заменить сообщение с кнопкой и/или показать всплывающее уведомление."""
        body: dict[str, Any] = {}
        if text is not None:
            body["message"] = {"text": text[:TEXT_LIMIT], "format": "html", "attachments": attachments or []}
        if notification:
            body["notification"] = notification
        if not body:
            body["notification"] = "✓"
        await self.request(
            "POST",
            "/answers",
            params={"callback_id": callback_id, "disable_link_preview": "true" if text is not None else None},
            json=body,
            chat_key=chat_key,
        )

    # ------------------------------------------------------------- файлы
    async def download(self, url: str, dest: Path, *, max_bytes: int) -> int:
        """Скачать вложение по ссылке из события. Ссылка ведёт на хранилище MAX; токен бота туда не шлём."""
        size = 0
        try:
            async with (
                httpx.AsyncClient(
                    timeout=httpx.Timeout(120.0, connect=10.0),
                    follow_redirects=True,
                    **({"transport": self._transport} if self._transport else {"verify": self._verify}),
                ) as http,
                http.stream("GET", url) as resp,
            ):
                if resp.status_code >= 400:
                    raise MaxApiError(resp.status_code, "download", "файл не скачался", "GET file")
                with dest.open("wb") as fh:
                    async for chunk in resp.aiter_bytes(1 << 16):
                        size += len(chunk)
                        if size > max_bytes:
                            raise MaxApiError(413, "too.big", "файл больше лимита", "GET file")
                        fh.write(chunk)
        except (httpx.TransportError, httpx.TimeoutException) as exc:
            raise MaxApiError(-1, "network", str(exc), "GET file") from exc
        return size

    async def upload(self, path: Path, filename: str, kind: str = "file") -> dict[str, Any]:
        """Загрузить файл (POST /uploads → POST на выданный url) и вернуть вложение для POST /messages.

        Токен файла и картинки приходит в ответе на саму загрузку (у картинки — в словаре photos); токен
        из ответа /uploads — запасной вариант, он бывает у видео и аудио.
        """
        endpoint = await self.request("POST", "/uploads", params={"type": kind})
        url = (endpoint or {}).get("url")
        if not url:
            raise MaxApiError(200, "upload", "MAX не выдал адрес для загрузки", "POST /uploads")
        await self._pacer.wait(None)
        try:
            with path.open("rb") as fh:
                resp = await self._http.post(
                    url, files={"data": (filename, fh)}, timeout=httpx.Timeout(300.0, connect=10.0)
                )
        except (httpx.TransportError, httpx.TimeoutException) as exc:
            raise MaxApiError(-1, "network", str(exc), "POST upload") from exc
        if resp.status_code >= 400:
            raise MaxApiError(resp.status_code, "upload", resp.text[:300], "POST upload")
        data = _json_or_none(resp) or {}
        if kind == "image" and isinstance(data.get("photos"), dict) and data["photos"]:
            return {"type": "image", "payload": {"photos": data["photos"]}}
        token = data.get("token") or (endpoint or {}).get("token")
        if not token:
            raise MaxApiError(200, "upload", "MAX не вернул токен файла", "POST upload")
        return {"type": kind, "payload": {"token": token}}

    async def send_with_file(
        self,
        text: str,
        attachment: dict[str, Any],
        *,
        keyboard: list[dict[str, Any]] | None = None,
        user_id: int | None = None,
        chat_id: int | None = None,
    ) -> str | None:
        """Сообщение с файлом. Пока MAX обрабатывает загрузку, он отвечает attachment.not.ready — ждём и повторяем."""
        attachments = [attachment, *(keyboard or [])]
        for delay in (*ATTACHMENT_RETRY_DELAYS, None):
            try:
                return await self.send_message(
                    text, user_id=user_id, chat_id=chat_id, attachments=attachments
                )
            except MaxApiError as exc:
                not_ready = "not.ready" in exc.code or "not.processed" in exc.message
                if not not_ready or delay is None:
                    raise
                await asyncio.sleep(delay)
        return None

    async def list_subscriptions(self) -> list[dict[str, Any]]:
        data = await self.request("GET", "/subscriptions")
        return list((data or {}).get("subscriptions") or [])

    async def subscribe(self, url: str, secret: str, update_types: list[str]) -> None:
        await self.request(
            "POST", "/subscriptions", json={"url": url, "secret": secret, "update_types": update_types}
        )

    async def unsubscribe(self, url: str) -> None:
        await self.request("DELETE", "/subscriptions", params={"url": url})


def _json_or_none(resp: httpx.Response) -> Any:
    try:
        return resp.json()
    except ValueError:
        return None


def _retry_after(resp: httpx.Response) -> float | None:
    raw = resp.headers.get("Retry-After")
    try:
        return min(float(raw), 60.0) if raw else None
    except ValueError:
        return None
