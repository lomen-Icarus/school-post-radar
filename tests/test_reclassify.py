"""Неверный ключ модели не превращается в тысячи ошибок, а /reclassify догоняет отложенные посты."""

from __future__ import annotations

import anthropic
import httpx
import pytest

from radar.classify.llm import Verdict
from radar.classify.service import Classifier, LlmUnavailable
from radar.db import repo
from radar.pipeline.scanner import Scanner
from radar.utils.timeutil import now_utc, to_iso


class FakeLlm:
    version = "llm-test"

    def __init__(self) -> None:
        self.calls = 0
        self.broken_key = True

    async def classify(self, text, school_names, municipality):
        self.calls += 1
        if self.broken_key:
            request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
            raise anthropic.AuthenticationError(
                "invalid x-api-key", response=httpx.Response(401, request=request), body=None
            )
        return Verdict(
            is_achievement=True,
            confidence=0.9,
            about_students=True,
            kind="olympiad",
            headline="Победа на олимпиаде",
            summary="Ученики заняли первое место",
        )


async def _posts(db, n: int) -> None:
    targets = await repo.list_scan_targets(db, "all")
    for i in range(n):
        t = targets[i % len(targets)]
        await repo.insert_post(
            db,
            owner_id=t.owner_id,
            post_id=1000 + i,
            community_key=t.community_key,
            published_at=to_iso(now_utc()),
            url=f"https://vk.com/wall{t.owner_id}_{1000 + i}",
            text="Поздравляем победителей олимпиады по математике!",
            content_hash=f"h{i}",
            is_repost=False,
            attachments=[],
        )
    await db.commit()


async def test_queued_requests_do_not_call_model_after_rejection():
    import asyncio

    llm = FakeLlm()
    classifier = Classifier(llm, concurrency=1)  # type: ignore[arg-type]
    results = await asyncio.gather(
        *(classifier.classify("Поздравляем победителей олимпиады!", [], None) for _ in range(20)),
        return_exceptions=True,
    )
    assert all(isinstance(r, LlmUnavailable) for r in results)
    assert llm.calls == 1  # остальные 19 ждали в очереди и отказались без запроса


async def test_rejected_key_is_reported_once_and_not_hammered(caplog):
    llm = FakeLlm()
    classifier = Classifier(llm)  # type: ignore[arg-type]
    for _ in range(5):
        with pytest.raises(LlmUnavailable):
            await classifier.classify("Поздравляем победителей олимпиады!", [], None)
    assert llm.calls == 1  # после первого 401 модель не дёргаем
    assert classifier.auth_blocked and "ANTHROPIC_API_KEY" in (classifier.auth_error or "")
    assert caplog.text.count("Anthropic не принял ANTHROPIC_API_KEY") == 1


async def test_reclassify_all_processes_backlog_and_finds_achievements(db, settings):
    await _posts(db, 230)
    llm = FakeLlm()
    found: list[int] = []

    async def hook(ids):
        found.extend(ids)

    scanner = Scanner(db, None, Classifier(llm), settings, on_new_candidates=hook)  # type: ignore[arg-type]
    stats, left = await scanner.reclassify_all(batch=100)
    assert stats.achievements == 0 and left == 230  # ключ не принят — посты ждут, а не теряются

    llm.broken_key = False
    scanner.classifier._auth_failed_at = None  # ключ заменили и перезапустили бота
    progress: list[int] = []

    async def on_progress(done, total, st):
        progress.append(done)

    stats, left = await scanner.reclassify_all(on_progress, batch=100)
    assert left == 0 and stats.processed == 230 and stats.achievements == 230
    assert progress == [100, 200, 230] and len(found) == 230
    assert await repo.count_unclassified_posts(db, now_utc().replace(year=2000)) == 0
