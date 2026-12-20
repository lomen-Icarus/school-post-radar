from __future__ import annotations

from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def _parse_int_list(raw: str) -> list[int]:
    out: list[int] = []
    for chunk in raw.replace(";", ",").split(","):
        chunk = chunk.strip()
        if chunk:
            out.append(int(chunk))
    return out


class Settings(BaseSettings):
    """Все настройки читаются из окружения / .env (см. .env.example)."""

    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", populate_by_name=True
    )

    # Telegram (пусто — бот работает только в MAX)
    bot_token: str = ""
    admin_ids_raw: str = Field(default="", alias="ADMIN_IDS")
    allowed_user_ids_raw: str = Field(default="", alias="ALLOWED_USER_IDS")
    # Свой Bot API сервер (telegram-bot-api): снимает лимит 20 МБ на скачивание видео для «Кружочка».
    # Пусто — официальный api.telegram.org. Пример: http://127.0.0.1:8081
    telegram_api_url: str = ""
    # Сервер запущен с --local: файлы он отдаёт путями на диске, бот читает их напрямую.
    telegram_api_local: bool = True

    # «Кружочек»: предельный размер присланного видео (МБ); 0 — по возможностям сервера Bot API
    # (официальный — 20 МБ, свой — 2000 МБ). FFMPEG_PATH — пусто: ffmpeg из PATH или из imageio-ffmpeg.
    circle_max_mb: int = Field(default=0, ge=0, le=2000)
    ffmpeg_path: str = ""

    # MAX (пусто — только Telegram). Токен выдаёт платформа business.max.ru → «Чат-боты».
    max_bot_token: str = ""
    max_api_base: str = "https://platform-api2.max.ru"
    max_admin_ids_raw: str = Field(default="", alias="MAX_ADMIN_IDS")
    max_allowed_user_ids_raw: str = Field(default="", alias="MAX_ALLOWED_USER_IDS")
    # polling — бот сам опрашивает MAX (работает на любом хостинге без домена);
    # webhook — MAX присылает события на MAX_WEBHOOK_URL (нужен HTTPS-домен на 443 порту).
    max_mode: Literal["polling", "webhook"] = "polling"
    max_webhook_url: str = ""
    max_webhook_secret: str = Field(default="", pattern=r"^([A-Za-z0-9_-]{5,256})?$")
    max_webhook_host: str = "0.0.0.0"
    max_webhook_port: int = Field(default=8080, ge=1, le=65535)

    # VK
    vk_access_token: str = ""
    vk_api_version: str = "5.199"
    vk_api_base: str = "https://api.vk.ru/method/"
    vk_rps: float = Field(default=3.0, gt=0, le=20)
    # execute (пакет до 25 вызовов) доступен только пользовательскому/групповому токену, но не сервисному ключу.
    vk_use_execute: bool = False
    vk_execute_batch: int = Field(default=10, ge=1, le=25)

    # Claude
    anthropic_api_key: str = ""
    # Имена CLASSIFIER_* выбраны, чтобы не пересекаться с переменными окружения CLAUDE_* других инструментов.
    claude_model: str = Field(default="claude-haiku-5-5", alias="CLASSIFIER_MODEL")
    claude_effort: Literal["low", "medium", "high", "xhigh", "max"] = Field(
        default="medium", alias="CLASSIFIER_EFFORT"
    )
    claude_fallbacks: bool = Field(default=True, alias="CLASSIFIER_FALLBACKS")
    classifier_concurrency: int = Field(default=3, ge=1, le=10)
    # Свой адрес API в формате Anthropic (прокси/шлюз, например для тестов). Пусто — api.anthropic.com.
    # ANTHROPIC_BASE_URL принимается тоже: так адрес обычно называют в инструкциях к прокси.
    classifier_base_url: str = Field(
        default="",
        validation_alias=AliasChoices("CLASSIFIER_BASE_URL", "ANTHROPIC_BASE_URL", "classifier_base_url"),
    )
    # Ключ для CLASSIFIER_BASE_URL (или ANTHROPIC_AUTH_TOKEN); пусто — берётся ANTHROPIC_API_KEY.
    # True, если CLASSIFIER_BASE_URL и CLASSIFIER_API_KEY были перепутаны и бот поменял их местами.
    classifier_values_swapped: bool = Field(default=False, exclude=True)
    classifier_api_key: str = Field(
        default="",
        validation_alias=AliasChoices("CLASSIFIER_API_KEY", "ANTHROPIC_AUTH_TOKEN", "classifier_api_key"),
    )

    # Расписание
    timezone: str = "Europe/Moscow"
    scan_windows: str = "08:00-12:45,17:00-20:45"
    scan_tick_seconds: int = Field(default=300, ge=30, le=3600)
    lookback_hours: int = Field(default=48, ge=1, le=24 * 14)
    # Перепроверка моделью отложенных постов не берёт посты, опубликованные раньше этой даты
    # (ГГГГ-ММ-ДД, полночь в TIMEZONE); они помечаются как пропущенные. Пусто — без ограничения.
    classify_not_before: date | None = None
    monitor_scope: Literal["all", "official"] = "all"
    wall_count: int = Field(default=20, ge=5, le=100)
    min_confidence: float = Field(default=0.6, ge=0.0, le=1.0)
    default_digest_times: str = "13:00,21:00"
    catchup_max_per_tick: int = Field(default=60, ge=1, le=500)

    # Хранилище
    db_path: Path = Path("data/radar.sqlite")
    registry_seed_path: Path = Path("data/registry_seed.sqlite")
    log_level: str = "INFO"

    @field_validator("classify_not_before", mode="before")
    @classmethod
    def _empty_date(cls, value: object) -> object:
        if isinstance(value, str) and (not value.strip() or value.strip().startswith("#")):
            return None
        return value

    @field_validator("anthropic_api_key", "classifier_base_url", "classifier_api_key", mode="before")
    @classmethod
    def _drop_comment_value(cls, value: object) -> object:
        """`KEY=   # пояснение` (как в .env.example) python-dotenv отдаёт как «# пояснение» — это пустое значение."""
        if isinstance(value, str) and value.strip().startswith("#"):
            return ""
        return value

    @field_validator("timezone")
    @classmethod
    def _check_tz(cls, value: str) -> str:
        from zoneinfo import ZoneInfo

        ZoneInfo(value)  # бросит исключение, если зона неизвестна
        return value

    @model_validator(mode="after")
    def _fix_swapped_classifier_values(self) -> Settings:
        """Адрес и ключ своего эндпоинта перепутаны местами (в адресе ключ, в ключе адрес) — меняем обратно."""
        url, key = self.classifier_base_url.strip(), self.classifier_api_key.strip()
        is_addr = lambda v: v.lower().startswith(("http://", "https://"))  # noqa: E731
        if url and key and not is_addr(url) and is_addr(key):
            self.classifier_base_url, self.classifier_api_key = key, url
            self.classifier_values_swapped = True
        return self

    @model_validator(mode="after")
    def _check_max_webhook(self) -> Settings:
        if self.max_enabled and self.max_mode == "webhook":
            if not self.max_webhook_url.startswith("https://"):
                raise ValueError("MAX_MODE=webhook: MAX_WEBHOOK_URL должен начинаться с https://")
            if not self.max_webhook_secret:
                raise ValueError(
                    "MAX_MODE=webhook: задайте MAX_WEBHOOK_SECRET (5–256 символов A-Z a-z 0-9 _ -)"
                )
        return self

    @property
    def admin_ids(self) -> list[int]:
        return _parse_int_list(self.admin_ids_raw)

    @property
    def allowed_user_ids(self) -> list[int]:
        return _parse_int_list(self.allowed_user_ids_raw)

    @property
    def max_admin_ids(self) -> list[int]:
        return _parse_int_list(self.max_admin_ids_raw)

    @property
    def max_allowed_user_ids(self) -> list[int]:
        return _parse_int_list(self.max_allowed_user_ids_raw)

    @property
    def circle_max_bytes(self) -> int:
        if self.circle_max_mb:
            return self.circle_max_mb * 1024 * 1024
        return (2000 if self.telegram_api_url.strip() else 20) * 1024 * 1024

    @property
    def telegram_enabled(self) -> bool:
        return bool(self.bot_token.strip())

    @property
    def max_enabled(self) -> bool:
        return bool(self.max_bot_token.strip())

    @property
    def llm_enabled(self) -> bool:
        return bool(self.anthropic_api_key.strip() or self.classifier_base_url.strip())

    @property
    def llm_api_key(self) -> str:
        """Ключ, с которым идём в модель: для своего адреса — CLASSIFIER_API_KEY, если он задан."""
        if self.classifier_base_url.strip() and self.classifier_api_key.strip():
            return self.classifier_api_key.strip()
        return self.anthropic_api_key.strip()

    @property
    def vk_enabled(self) -> bool:
        return bool(self.vk_access_token.strip())


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
