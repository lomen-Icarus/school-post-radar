"""Еженедельное обновление поправок ВИШ AI по причинам отметки «🙈 Не достижение»."""

from __future__ import annotations

import logging
from datetime import timedelta

from radar.classify import hints
from radar.classify.service import Classifier
from radar.db import repo
from radar.db.connection import Database
from radar.utils.timeutil import now_utc

log = logging.getLogger(__name__)


async def load_rejections(db: Database) -> list[hints.Rejection]:
    since = now_utc() - timedelta(days=hints.WINDOW_DAYS)
    return [hints.Rejection(reason, text) for reason, text in await repo.list_rejections(db, since)]


async def refresh_hints(db: Database, classifier: Classifier) -> str:
    """Пересобрать поправки и передать их модели. Возвращает новый текст поправок ("" — их нет)."""
    rows = await load_rejections(db)
    text = hints.build_hints(rows)
    if text != classifier.hints:
        classifier.set_hints(text)
        counts = hints.reason_counts(rows)
        log.info("Поправки ВИШ AI обновлены: %s", hints.summary_line(counts) if text else "нет")
    return text
