"""Экран «Статус»: строка про обработчик и предупреждение о связи — постоянные тексты без технических подробностей."""

from __future__ import annotations

from radar.bot import services
from radar.classify.service import Classifier
from radar.db import repo
from radar.pipeline.scanner import Scanner


async def test_status_shows_processor_and_link_warning(db, settings):
    sub, _ = await repo.upsert_subscriber(db, 555, "tg", "TG", "13:00,21:00", "Europe/Moscow")
    classifier = Classifier(None)
    scanner = Scanner(db, None, classifier, settings)  # type: ignore[arg-type]

    text = await services.build_status(db, settings, scanner, sub)
    assert "Обработчик: ВИШ AI" in text
    assert "Связь с ВИШ AI" not in text
    assert "Классификатор" not in text

    classifier.auth_error = "Anthropic не принял ANTHROPIC_API_KEY (HTTP 401)."
    text = await services.build_status(db, settings, scanner, sub)
    assert (
        "⚠️ Связь с ВИШ AI повреждена, посты подождут и повторят запрос через 10 минут, исправьте связь"
        in text
    )
    assert "ANTHROPIC_API_KEY" not in text
