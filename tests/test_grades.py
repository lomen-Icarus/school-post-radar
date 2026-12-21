"""Фильтр «Классы»: распознавание классов в тексте, настройка в «Типах постов», доставка, Telegram и MAX."""

from __future__ import annotations

import pytest
from aiogram.methods import EditMessageText
from aiogram.types import Chat, User

from radar.bot import keyboards, picker, services
from radar.bot.callbacks import GradeCb, MenuCb
from radar.classify import grades
from radar.config import Settings
from radar.db import repo
from radar.maxbot.markup import to_max_attachments
from radar.pipeline.notifier import Notifier, pending_for
from tests.test_bot_dispatch import _callback, _make, _update
from tests.test_feed import _cand, _sub
from tests.test_max import _bot, client, fake  # noqa: F401  (фикстуры MAX)
from tests.test_max import _callback as _max_callback
from tests.test_max import _message as _max_message
from tests.test_notifier import FakeBot

ONLY_9 = grades.ALL_GRADES - {9}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Иванова Мария, ученица 9 класса", {9}),
        ("учащиеся 10-11 классов", {10, 11}),
        ("среди 5–9 классов", {5, 6, 7, 8, 9}),
        ("ученики 7, 8 и 9 классов", {7, 8, 9}),
        ("с 5 по 9 класс", {5, 6, 7, 8, 9}),
        ("ученица 9 «А» класса", {9}),
        ("ученик 10Б класса", {10}),
        ("ученик 9-го класса", {9}),
        ("9-х, 10-х классов", {9, 10}),
        ("5-х, 9-х классов", {5, 9}),
        ("2 место, 11 кл.", {11}),
        ("МБОУ СОШ №5 9 класс", {9}),
        ("ученица десятого класса", {10}),
        ("девятиклассница Анна", {9}),
        ("11-классник", {11}),
        ("первоклассники пришли", {1}),
        ("старшеклассники школы", {9, 10, 11}),
        ("наши выпускники поступили", {9, 10, 11}),
        ("ученики среднего звена", {5, 6, 7, 8, 9}),
        ("ребята средней школы победили", {5, 6, 7, 8, 9}),
        ("младшеклассники", {1, 2, 3, 4}),
        ("ученики начальных классов", {1, 2, 3, 4}),
        # не классы
        ("первоклассное выступление", set()),
        ("провели 5 мастер-классов", set()),
        ("классный руководитель", set()),
        ("МБОУ «Средняя школа № 3»", set()),
        ("Средняя школа №1 г. Канаш", set()),
        ("Средняя общеобразовательная школа №5", set()),
        ("Начальная школа – детский сад №5", set()),
        ("в 2025 году", set()),
    ],
)
def test_grades_in_text(text, expected):
    assert set(grades.grades_in(text)) == expected


def test_passes_rules():
    assert grades.passes("ученик 10 класса", set())  # фильтр выключен
    assert grades.passes("пост без класса", ONLY_9)  # класс не указан — пропускаем
    assert grades.passes("ученик 9 класса", ONLY_9)
    assert not grades.passes("ученик 10 класса", ONLY_9)
    assert grades.passes("старшеклассники", ONLY_9)  # 9 входит в 9–11
    assert grades.passes("выпускники", ONLY_9)
    assert grades.passes("среднее звено", ONLY_9)  # 9 входит и в 5–9
    assert not grades.passes("младшеклассники", ONLY_9)
    assert grades.passes("ученики 8 и 10 классов", grades.ALL_GRADES - {10})  # хоть один включён


def test_summary():
    assert grades.summary(set()) == "все"
    assert grades.summary({5, 6, 7, 8}) == "1–4, 9–11"
    assert grades.summary(ONLY_9) == "9"
    assert grades.summary(grades.ALL_GRADES).startswith("ни одного")


async def _set_text(db, post_id: int, summary: str) -> None:
    await db.execute("UPDATE achievement_candidates SET summary = ? WHERE post_id = ?", (summary, post_id))
    await db.commit()


async def test_grade_filter_applies_to_digest_and_pick(db, settings):
    for pid, text in [
        (1, "ученица 9 класса"),
        (2, "ученик 10 класса"),
        (3, "старшеклассники"),
        (4, "без класса"),
    ]:
        await _cand(db, pid)
        await _set_text(db, pid, text)
    sub = await _sub(db)
    for g in sorted(ONLY_9):
        sub, _ = await services.toggle_grade(db, sub, str(g))
    assert sub.excluded_grades == ONLY_9
    assert "Классы: 9" in services.kinds_screen(sub).text
    assert {c.post_id for c in await pending_for(db, settings, sub)} == {1, 3, 4}
    pick = await picker.default_pick(db, sub, "n")
    assert {c.post_id for c in await picker.fetch(db, settings, sub, pick)} == {1, 3, 4}
    bot = FakeBot()
    assert await Notifier(bot, db, settings).deliver_digest(sub, manual=True) == 3  # type: ignore[arg-type]
    sub, toast = await services.toggle_grade(db, sub, "all")
    assert not sub.excluded_grades and toast == "Все классы включены"
    sub, toast = await services.toggle_grade(db, sub, "12")
    assert toast == "Кнопка устарела"


async def test_kinds_menu_has_eighth_grades_button(db):
    sub = await _sub(db)
    kinds = keyboards.kinds_menu(sub)
    rows = [[b.text for b in row] for row in kinds.inline_keyboard]
    assert rows[3][1] == "🔢 Классы 11/11"  # 8-я кнопка — пара к «Достижению»
    markup = keyboards.grades_menu(sub)
    labels = [b.text for row in markup.inline_keyboard for b in row]
    assert labels[:11] == [f"✅ {g}" for g in range(1, 12)]
    assert [len(r) for r in markup.inline_keyboard] == [4, 4, 3, 1, 1]
    to_max_attachments(markup)
    assert all(len(b.callback_data.encode()) <= 64 for row in markup.inline_keyboard for b in row)


async def test_telegram_grades_flow(db, tmp_path):
    settings = Settings(bot_token="1:test", DB_PATH=str(tmp_path / "x.sqlite"))
    dp, bot, session = await _make(db, settings)
    user, chat = User(id=7, is_bot=False, first_name="Оля"), Chat(id=7, type="private")
    await dp.feed_update(bot, _update(1, chat, user, "/start"))
    await dp.feed_update(bot, _callback(2, chat, user, MenuCb(section="grades").pack()))
    edits = [m for m in session.requests if isinstance(m, EditMessageText)]
    assert "🔢 Классы" in edits[-1].text
    await dp.feed_update(bot, _callback(3, chat, user, GradeCb(value="10").pack()))
    assert (await repo.get_subscriber(db, 7)).excluded_grades == {10}


async def test_max_grades_flow(db, settings, fake, client):  # noqa: F811
    bot = _bot(db, settings, client)
    await bot.handle_update(_max_message(62, "/radar"))
    await bot.handle_update(_max_callback(62, MenuCb(section="grades").pack()))
    assert "🔢 Классы" in fake.answers()[-1]["json"]["message"]["text"]
    await bot.handle_update(_max_callback(62, GradeCb(value="3").pack()))
    assert "1, 2, 4–11" in fake.answers()[-1]["json"]["message"]["text"]
