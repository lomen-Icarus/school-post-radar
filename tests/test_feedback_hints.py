"""Причины «🙈 Не достижение» и поправки ВИШ AI."""

from radar.bot import services
from radar.classify import hints
from radar.classify.llm import ClaudeClassifier, _plain_request
from radar.classify.service import Classifier
from radar.db import repo
from radar.pipeline.feedback_hints import refresh_hints
from tests.test_notifier import _candidate


def test_build_hints_needs_min_count_and_quotes_examples():
    assert hints.build_hints([hints.Rejection("ann", "Приглашаем на конкурс")]) == ""
    rows = [
        hints.Rejection("ann", "Приглашаем   всех на  конкурс чтецов " + "х" * 400),
        hints.Rejection("ann", "Положение о муниципальной олимпиаде"),
        hints.Rejection("ann", "Ещё один анонс"),
        hints.Rejection("oth", "Итоги района: победители из школы №5"),
        hints.Rejection("bad", "неизвестная причина"),
    ]
    text = hints.build_hints(rows)
    assert "Анонсы, приглашения" in text and "(отмечено 3 раз)" in text
    assert "чужих" not in text and "Репосты и новости" not in text  # «чужая школа» выбрана 1 раз
    assert text.count("[анонс или объявление]") == hints.EXAMPLES_PER_REASON  # только 2 самых свежих
    assert "«Приглашаем всех на конкурс чтецов" in text and "…»" in text  # пробелы сжаты, длинное обрезано
    assert "Ещё один анонс" not in text
    assert hints.summary_line(hints.reason_counts(rows)) == "анонс или объявление 3 · чужая школа 1"


def test_request_adds_hints_as_separate_cached_block():
    llm = ClaudeClassifier(api_key="k")
    assert len(llm.build_request("т", ["Школа"])["system"]) == 1
    llm.hints = "Поправки редакции"
    system = llm.build_request("т", ["Школа"])["system"]
    assert [b["text"] for b in system][1] == "Поправки редакции"
    assert all(b["cache_control"] == {"type": "ephemeral"} for b in system)
    plain = _plain_request(llm.build_request("т", ["Школа"]))
    assert "Поправки редакции" in plain["system"] and plain["system"].endswith("""\
"reason": "Кратко (до 200 символов), почему принято решение"}""")


async def test_reason_flow_and_refresh(db):
    cids = [await _candidate(db, -1, n, ["ru21-city-cheboksary"]) for n in (1, 2, 3)]
    for cid in cids[:2]:
        c = await repo.get_candidate(db, cid)
        await services.apply_feedback(db, c, "reject", 5)
        markup, toast = await services.apply_feedback(db, c, "why_low", 5)
        assert "слишком мелко" in toast
        assert markup.inline_keyboard[1][0].text == "🙈 Причина: 🤏 Мелочь"
    # нажатие на причину снова открывает выбор, текущая отмечена точкой
    c = await repo.get_candidate(db, cids[0])
    markup, _ = await services.apply_feedback(db, c, "reject", 5)
    assert "• 🤏 Мелочь" in [b.text for row in markup.inline_keyboard for b in row]
    assert (await repo.get_candidate(db, cids[0])).reject_reason == "low"  # причина не сбросилась
    # «Вернуть» снимает и причину
    await services.apply_feedback(db, await repo.get_candidate(db, cids[1]), "undo", 5)
    assert (await repo.get_candidate(db, cids[1])).reject_reason is None

    llm = ClaudeClassifier(api_key="k")
    classifier = Classifier(llm)
    assert await refresh_hints(db, classifier) == ""  # осталась одна причина — мало
    await services.apply_feedback(db, await repo.get_candidate(db, cids[2]), "why_low", 5)
    text = await refresh_hints(db, classifier)
    assert "внутришкольные мероприятия" in text and llm.hints == text
    assert (await repo.get_candidate(db, cids[2])).review_status == "rejected"
    shown = await services.hints_text(db, classifier)
    assert "слишком мелко 2" in shown and "Поправки редакции" in shown


async def test_hints_without_model(db):
    classifier = Classifier(None)
    classifier.set_hints("x")  # некуда применить — не падает
    assert classifier.hints == ""
    assert "Поправок пока нет" in await services.hints_text(db, classifier)
