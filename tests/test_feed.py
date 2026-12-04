"""Выдача по 5, формат «Школа: ссылка», отключение спорта и просмотр достижений одной территории."""

from __future__ import annotations

from radar.bot import formatting, services
from radar.bot.callbacks import FormatCb, KindCb, MenuCb, RegionPostsCb
from radar.db import repo
from radar.pipeline.notifier import Notifier
from radar.utils.timeutil import now_utc, to_iso
from tests.test_bot_dispatch import _callback, _make, _update
from tests.test_notifier import FakeBot

CHEB = "ru21-city-cheboksary"
KANASH = "ru21-mo-kanash"


async def _cand(
    db, post_id: int, *, kind: str = "olympiad", mids: list[str] | None = None, school: str = "Школа №1"
) -> int:
    owner = -1000
    url = f"https://vk.com/wall{owner}_{post_id}"
    await repo.insert_post(
        db,
        owner_id=owner,
        post_id=post_id,
        community_key="vk:10812563",
        published_at=to_iso(now_utc()),
        url=url,
        text="t",
        content_hash=f"h{post_id}",
        is_repost=False,
        attachments=[],
    )
    cid = await repo.upsert_candidate(
        db,
        owner_id=owner,
        post_id=post_id,
        community_key="vk:10812563",
        kind=kind,
        headline=f"Победа {post_id}",
        summary="s",
        students=[],
        confidence=0.9,
        municipality_ids=mids or [CHEB],
        unit_ids=["u"],
        school_names=[school],
        published_at=to_iso(now_utc()),
        url=url,
        classifier_version="test",
    )
    await db.commit()
    return cid


async def _sub(db, chat_id: int = 1) -> repo.Subscriber:
    sub, _ = await repo.upsert_subscriber(db, chat_id, None, "Тест", "13:00,21:00", "Europe/Moscow")
    return sub


async def test_posts_come_five_at_a_time_and_skip_digest(db, settings):
    for i in range(7):
        await _cand(db, 100 + i)
    sub = await _sub(db)
    bot = FakeBot()
    notifier = Notifier(bot, db, settings)  # type: ignore[arg-type]

    assert await notifier.deliver_batch(sub) == (5, 2)
    cards = [t for _, t, _ in bot.sent if "Победа" in t]
    assert len(cards) == 5
    footer = bot.sent[-1]
    assert "Ещё не показано: <b>2</b>" in footer[1]
    buttons = [b.callback_data for row in footer[2]["reply_markup"].inline_keyboard for b in row]
    assert MenuCb(section="feed").pack() in buttons

    assert await notifier.deliver_batch(sub) == (2, 0)
    assert "Это всё" in bot.sent[-1][1] and "reply_markup" not in bot.sent[-1][2]
    assert await notifier.deliver_batch(sub) == (0, 0)
    assert "пока нет" in bot.sent[-1][1]
    assert await notifier.deliver_digest(sub, manual=True) == 0  # выданное по 5 в дайджест не попадает


async def test_links_format_one_message_school_colon_link(db, settings):
    await _cand(db, 1, school="Школа №1")
    await _cand(db, 2, school="Гимназия №5", mids=[KANASH])
    sub = await services.set_feed_format(db, await _sub(db), "links")
    assert sub.feed_format == "links" and sub.digest_format == "list"
    bot = FakeBot()
    assert await Notifier(bot, db, settings).deliver_digest(sub, manual=True) == 2  # type: ignore[arg-type]
    assert len(bot.sent) == 1
    text = bot.sent[0][1]
    assert '🏫 Школа №1: <a href="https://vk.com/wall-1000_1">vk.com/wall-1000_1</a>' in text
    assert "🏫 Гимназия №5:" in text and "📍" in text
    back = await services.set_feed_format(db, sub, "list")
    assert back.feed_format == "list" and back.list_style == "titles"


async def test_sport_can_be_switched_off(db, settings):
    await _cand(db, 1, kind="sport")
    await _cand(db, 2, kind="olympiad")
    sub, toast = await services.toggle_sport(db, await _sub(db))
    assert not sub.include_sport and "отключены" in toast
    bot = FakeBot()
    notifier = Notifier(bot, db, settings)  # type: ignore[arg-type]
    assert await notifier.deliver_batch(sub) == (1, 0)
    assert not any("Победа 1" in t for _, t, _ in bot.sent)
    sub, _ = await services.toggle_sport(db, sub)
    assert sub.include_sport
    assert await notifier.deliver_batch(sub) == (1, 0)  # спорт снова приходит


async def test_region_screen_pages_and_filters(db, settings):
    for i in range(7):
        await _cand(db, 10 + i, mids=[KANASH])
    await _cand(db, 50, mids=[CHEB])
    await _cand(db, 51, mids=[KANASH], kind="sport")
    sub = await _sub(db)
    first = await services.region_posts_screen(db, settings, sub, KANASH, 0)
    assert "Канашский муниципальный округ" in first.text and "за 7 дн.: 8" in first.text
    assert first.text.count("🏫") == 5 and "Победа 50" not in first.text
    nav = [b.callback_data for row in first.markup.inline_keyboard for b in row]
    assert RegionPostsCb(m=KANASH, p=1).pack() in nav
    second = await services.region_posts_screen(db, settings, sub, KANASH, 1)
    assert second.text.count("🏫") == 3
    assert RegionPostsCb(m=KANASH, p=0).pack() in [
        b.callback_data for r in second.markup.inline_keyboard for b in r
    ]
    sub, _ = await services.toggle_sport(db, sub)
    assert "за 7 дн.: 7" in (await services.region_posts_screen(db, settings, sub, KANASH)).text
    empty = await services.region_posts_screen(db, settings, sub, "ru21-mo-yalchiki")
    assert "не найдено" in empty.text
    picker = await services.region_posts_screen(db, settings, sub, "nope")
    assert len([b for r in picker.markup.inline_keyboard for b in r]) == 24  # 23 территории + «Назад»
    assert all(len(b.callback_data.encode()) <= 64 for r in picker.markup.inline_keyboard for b in r)


def test_find_municipality_by_name():
    assert services.find_municipality("Канаш") == KANASH
    assert services.find_municipality("чебоксары") == CHEB
    assert services.find_municipality("Чебоксарский округ") == "ru21-mo-cheboksary-okrug"
    assert services.find_municipality("ядрин") == "ru21-mo-yadrin"
    assert services.find_municipality("чебоксар") is None  # город или округ — неоднозначно
    assert services.find_municipality("марс") is None


async def test_telegram_buttons_and_commands(db, tmp_path):
    from aiogram.types import Chat, User

    from radar.config import Settings

    settings = Settings(bot_token="1:test", DB_PATH=str(tmp_path / "x.sqlite"))
    await _cand(db, 1, mids=[KANASH])
    dp, bot, session = await _make(db, settings)
    user, chat = User(id=5, is_bot=False, first_name="Оля"), Chat(id=5, type="private")
    await dp.feed_update(bot, _update(1, chat, user, "/start"))
    assert "Типы постов: все" in session.sent_texts()[-1]
    await dp.feed_update(bot, _callback(2, chat, user, KindCb(value="sport").pack()))
    assert not (await repo.get_subscriber(db, 5)).include_sport
    await dp.feed_update(bot, _callback(3, chat, user, FormatCb(value="links").pack()))
    assert (await repo.get_subscriber(db, 5)).feed_format == "links"
    await dp.feed_update(bot, _update(4, chat, user, "/region Канаш"))
    assert "Канашский" in session.sent_texts()[-1] and "🏫 Школа №1:" in session.sent_texts()[-1]
    await dp.feed_update(bot, _update(5, chat, user, "/posts"))
    assert any("🏫 Школа №1:" in t and "📥 1 из 1" in t for t in session.sent_texts())


def test_region_page_is_compact():
    c = repo.Candidate(
        candidate_id=1,
        owner_id=-1,
        post_id=2,
        community_key=None,
        category=None,
        kind="sport",
        headline="Первое место по волейболу",
        summary="",
        students=[],
        confidence=0.9,
        municipality_ids=[KANASH],
        unit_ids=[],
        school_names=["СОШ №3"],
        published_at=to_iso(now_utc()),
        url="https://vk.com/wall-1_2",
        review_status="pending",
        created_at=to_iso(now_utc()),
    )
    text = formatting.region_page([c], "Europe/Moscow", "H")
    assert '🏫 СОШ №3: <a href="https://vk.com/wall-1_2">vk.com/wall-1_2</a>' in text and "🏅 Спорт" in text
