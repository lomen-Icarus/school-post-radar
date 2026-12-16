"""Новое главное меню: типы постов, «Прислать накопленное» и подборка «Уже отправленное»."""

from __future__ import annotations

from aiogram.methods import EditMessageText
from aiogram.types import Chat, User

from radar.bot import formatting, keyboards, picker, services
from radar.bot.callbacks import KindCb, MenuCb, PickCb
from radar.config import Settings
from radar.db import repo
from radar.maxbot.markup import to_max_attachments
from radar.pipeline.notifier import Notifier
from tests.test_bot_dispatch import _callback, _make, _update
from tests.test_feed import CHEB, KANASH, _cand, _sub
from tests.test_max import _bot, client, fake  # noqa: F401  (фикстуры MAX)
from tests.test_max import _callback as _max_callback
from tests.test_max import _message as _max_message
from tests.test_notifier import FakeBot


def _buttons(markup) -> list:
    return [b for row in markup.inline_keyboard for b in row]


def _all_callbacks_fit(markup) -> bool:
    return all(len(b.callback_data.encode()) <= 64 for b in _buttons(markup) if b.callback_data)


async def test_main_menu_settings_on_top_actions_below(db, settings):
    await _cand(db, 1)
    sub = await _sub(db)
    screen = await services.main_screen(db, sub, settings=settings)
    rows = [[b.text for b in row] for row in screen.markup.inline_keyboard]
    assert rows[0] == ["📦 Режим: дайджест", "🕐 Расписание"]
    assert rows[1] == ["🗺 Территории 23/23", "📇 Формат"]
    assert rows[2] == ["🏷 Типы постов 7/7", "📊 Статус"]
    assert rows[3] == ["⏸ Пауза", "❓ Помощь"]
    assert rows[4] == ["📤 Прислать накопленное (1)"]
    assert rows[5] == ["🗂 Уже отправленное"]
    assert "Типы постов: все" in screen.text
    to_max_attachments(screen.markup)  # укладывается в ограничения MAX


async def test_post_kinds_setting_filters_digest(db, settings):
    await _cand(db, 1, kind="trip")
    await _cand(db, 2, kind="olympiad")
    await _cand(db, 3, kind=None)  # без типа считается «Достижение»
    sub = await _sub(db)
    sub, toast = await services.toggle_kind(db, sub, "trip")
    assert toast == "Отключено: 🚌 Поездка" and sub.excluded_kinds == {"trip"}
    sub, _ = await services.toggle_kind(db, sub, "other")
    assert "кроме 🚌 Поездка, ✨ Достижение" in services.kinds_screen(sub).text
    assert "Типы постов 5/7" in str(keyboards.main_menu(sub, 23, 23))
    bot = FakeBot()
    assert await Notifier(bot, db, settings).deliver_digest(sub, manual=True) == 1  # type: ignore[arg-type]
    sub, toast = await services.toggle_kind(db, sub, "all")
    assert not sub.excluded_kinds and toast == "Все типы включены"


async def test_old_sport_setting_migrates_to_kinds(db):
    from radar.db.migrations import apply_migrations

    await _sub(db, 8)
    await _sub(db, 9)
    await db.execute("ALTER TABLE subscribers DROP COLUMN excluded_kinds")
    await db.execute("DELETE FROM schema_migrations WHERE version = 4")
    await db.execute("UPDATE subscribers SET include_sport = 0 WHERE chat_id = 9")
    await db.commit()
    assert (await repo.get_subscriber(db, 9)).excluded_kinds == {"sport"}  # до миграции — по include_sport
    assert await apply_migrations(db) == [4]
    assert (await repo.get_subscriber(db, 9)).excluded_kinds == {"sport"}
    assert (await repo.get_subscriber(db, 8)).excluded_kinds == frozenset()


async def test_pending_screen_and_custom_pick_marks_delivered(db, settings):
    await _cand(db, 1, mids=[KANASH], kind="sport")
    await _cand(db, 2, mids=[KANASH], kind="olympiad")
    await _cand(db, 3, mids=[CHEB], kind="olympiad")
    sub = await _sub(db)
    pending = await services.pending_screen(db, settings, sub)
    assert "<b>3</b>" in pending.text
    rows = [[b.text for b in row] for row in pending.markup.inline_keyboard]
    assert rows[:3] == [
        ["✅ Всё по моим настройкам (3)"],
        ["🎛 Выбрать параметры"],
        ["📥 Только 5", "📥 Только 10"],
    ]

    pick = await picker.default_pick(db, sub, "n")
    assert pick.k == picker.ALL_KINDS and pick.r == picker.ALL_REGIONS and pick.o == "c"
    screen = await services.pick_screen(db, settings, sub, pick)
    assert "Подходит: <b>3</b>" in screen.text and "📤 Отправить (3)" in str(screen.markup)
    assert _all_callbacks_fit(screen.markup)

    # Только олимпиады Канашского округа, списком
    only_olymp = picker.with_(pick, k=picker.kinds_mask({"olympiad"}), r=picker.regions_mask({KANASH}), o="l")
    for view in ("k", "p", "o", "r", "s", "n"):
        param = await services.pick_screen(db, settings, sub, picker.with_(only_olymp, v=view))
        assert _all_callbacks_fit(param.markup)
        to_max_attachments(param.markup)
    screen = await services.pick_screen(db, settings, sub, only_olymp)
    assert "Подходит: <b>1</b>" in screen.text and "Канашский" in screen.text

    bot = FakeBot()
    notifier = Notifier(bot, db, settings)  # type: ignore[arg-type]
    assert await notifier.deliver_pick(sub, picker.with_(only_olymp, v="go")) == 1
    assert "Победа 2" in bot.sent[0][1] and "Победа 3" not in bot.sent[0][1]
    assert "Готово: 1" in bot.sent[-1][1]
    # Отправленное отмечено доставленным: в обычный «накопленное» оно уже не попадёт
    assert "<b>2</b>" in (await services.pending_screen(db, settings, sub)).text


async def test_history_resends_without_touching_deliveries(db, settings):
    for i, (kind, mid) in enumerate([("olympiad", KANASH), ("sport", CHEB), ("award", KANASH)]):
        await _cand(db, 10 + i, kind=kind, mids=[mid])
    sub = await _sub(db)
    bot = FakeBot()
    notifier = Notifier(bot, db, settings)  # type: ignore[arg-type]
    assert await notifier.deliver_digest(sub, manual=True) == 3
    delivered = await db.scalar("SELECT COUNT(*) FROM deliveries")

    pick = await picker.default_pick(db, sub, "h")
    assert pick.f == "h" and pick.s == "n"
    screen = await services.pick_screen(db, settings, sub, pick)
    assert "Уже отправленное" in screen.text and "Подходит: <b>3</b>" in screen.text
    back = _buttons(screen.markup)[-1]
    assert back.callback_data == MenuCb(section="main").pack()

    bot.sent.clear()
    by_type = picker.with_(pick, o="l", s="t", v="go")
    assert await notifier.deliver_pick(sub, by_type) == 3
    text = bot.sent[0][1]
    assert text.index("Олимпиада") < text.index("Спорт") < text.index("Награда")
    assert await db.scalar("SELECT COUNT(*) FROM deliveries") == delivered

    bot.sent.clear()
    no_sport = picker.with_(pick, k=picker.ALL_KINDS & ~picker.kinds_mask({"sport"}), v="go")
    assert await notifier.deliver_pick(sub, no_sport) == 2
    cards = [t for _, t, _ in bot.sent if "Победа" in t]
    assert len(cards) == 2 and not any("Победа 11" in t for t in cards)


async def test_pick_sends_in_batches_with_more_button(db, settings):
    for i in range(12):
        await _cand(db, 100 + i)
    sub = await _sub(db)
    bot = FakeBot()
    notifier = Notifier(bot, db, settings)  # type: ignore[arg-type]

    # Накопленное по 5: каждая пачка отмечается доставленной, «Ещё 5» берёт следующие
    pick = picker.with_(await picker.default_pick(db, sub, "n"), n=5)
    screen = await services.pick_screen(db, settings, sub, pick)
    assert "📤 Отправить 5 из 12" in str(screen.markup) and "Сколько: по 5" in screen.text
    assert await notifier.deliver_pick(sub, picker.with_(pick, v="go")) == 5
    footer = bot.sent[-1]
    assert "Осталось: <b>7</b>" in footer[1]
    more = _buttons(footer[2]["reply_markup"])[0]
    assert more.text == "📥 Ещё 5"
    assert await notifier.deliver_pick(sub, PickCb.unpack(more.callback_data)) == 5
    more = _buttons(bot.sent[-1][2]["reply_markup"])[0]
    assert more.text == "📥 Ещё 2"
    assert await notifier.deliver_pick(sub, PickCb.unpack(more.callback_data)) == 2
    assert "Готово: 2" in bot.sent[-1][1]
    assert "Ещё" not in str(bot.sent[-1][2]["reply_markup"])

    # Уже отправленное по 10 списком: вторая пачка — со сдвигом, без повторов
    bot.sent.clear()
    hist = picker.with_(await picker.default_pick(db, sub, "h"), n=10, o="l", s="o")
    assert await notifier.deliver_pick(sub, picker.with_(hist, v="go")) == 10
    first = bot.sent[0][1]
    assert "1–10 из 12" in first
    more = _buttons(bot.sent[-1][2]["reply_markup"])[0]
    assert more.text == "📥 Ещё 2"
    assert await notifier.deliver_pick(sub, PickCb.unpack(more.callback_data)) == 2
    second = bot.sent[-2][1]
    assert "11–12 из 12" in second
    seen = [f"Победа {100 + i}<" for i in range(12)]
    assert all((t in first) != (t in second) for t in seen)  # каждая — ровно в одной пачке


async def test_feed_by_ten(db, settings):
    for i in range(12):
        await _cand(db, 200 + i)
    sub = await _sub(db)
    bot = FakeBot()
    assert await Notifier(bot, db, settings).deliver_batch(sub, 10) == (10, 2)  # type: ignore[arg-type]
    assert _buttons(bot.sent[-1][2]["reply_markup"])[0].callback_data == MenuCb(section="feed10").pack()


async def test_empty_pick_says_so(db, settings):
    sub = await _sub(db)
    bot = FakeBot()
    pick = await picker.default_pick(db, sub, "h")
    assert await Notifier(bot, db, settings).deliver_pick(sub, picker.with_(pick, v="go")) == 0  # type: ignore[arg-type]
    assert "ничего не нашлось" in bot.sent[-1][1]
    screen = await services.pick_screen(db, settings, sub, pick)
    assert "Отправить" not in str(screen.markup)


def test_list_without_groups_keeps_order():
    def cand(i: int, mid: str) -> repo.Candidate:
        return repo.Candidate(
            candidate_id=i,
            owner_id=-1,
            post_id=i,
            community_key=None,
            category=None,
            kind="award",
            headline=f"H{i}",
            summary="",
            students=[],
            confidence=0.9,
            municipality_ids=[mid],
            unit_ids=[],
            school_names=["Школа"],
            published_at=f"2026-12-0{i}T10:00:00+00:00",
            url=f"https://vk.com/wall-1_{i}",
            review_status="pending",
            created_at="2026-12-04T10:00:00+00:00",
        )

    items = [cand(3, KANASH), cand(1, CHEB), cand(2, KANASH)]
    [(text, chunk)] = formatting.format_digest_list(items, "Europe/Moscow", "<b>H</b>", group_by=None)
    assert "📍" not in text and text.index("H3") < text.index("H1") < text.index("H2")
    assert len(chunk) == 3
    newest = picker.sort_items(items, "n")
    assert [c.post_id for c in newest] == [3, 2, 1]
    assert [c.post_id for c in picker.sort_items(items, "o")] == [1, 2, 3]
    by_region = picker.sort_items(items, "r")
    assert [formatting.municipality_label(c) for c in by_region] == [
        "Канашский",
        "Канашский",
        "Чебоксары (город)",
    ]
    assert [c.post_id for c in by_region] == [3, 2, 1]


async def test_telegram_menu_flows(db, tmp_path):
    settings = Settings(bot_token="1:test", DB_PATH=str(tmp_path / "x.sqlite"))
    await _cand(db, 1, mids=[KANASH])
    dp, bot, session = await _make(db, settings)
    user, chat = User(id=5, is_bot=False, first_name="Оля"), Chat(id=5, type="private")
    await dp.feed_update(bot, _update(1, chat, user, "/start"))
    await dp.feed_update(bot, _callback(2, chat, user, MenuCb(section="kinds").pack()))
    edits = [m for m in session.requests if isinstance(m, EditMessageText)]
    assert "Типы постов" in edits[-1].text
    await dp.feed_update(bot, _callback(3, chat, user, KindCb(value="trip").pack()))
    assert (await repo.get_subscriber(db, 5)).excluded_kinds == {"trip"}
    await dp.feed_update(bot, _callback(4, chat, user, MenuCb(section="pending").pack()))
    edits = [m for m in session.requests if isinstance(m, EditMessageText)]
    assert "Прислать накопленное" in edits[-1].text
    await dp.feed_update(bot, _callback(5, chat, user, MenuCb(section="pick").pack()))
    edits = [m for m in session.requests if isinstance(m, EditMessageText)]
    assert "Накопленное · подборка" in edits[-1].text
    sub = await repo.get_subscriber(db, 5)
    pick = await picker.default_pick(db, sub, "n")
    await dp.feed_update(bot, _callback(6, chat, user, picker.with_(pick, v="go").pack()))
    assert any("Победа 1" in t for t in session.sent_texts())
    await dp.feed_update(bot, _update(7, chat, user, "/sent"))
    assert "Уже отправленное · подборка" in session.sent_texts()[-1]
    assert "Подходит: <b>1</b>" in session.sent_texts()[-1]


async def test_max_menu_flows(db, settings, fake, client):  # noqa: F811
    await _cand(db, 1, mids=[KANASH])
    bot = _bot(db, settings, client)
    await bot.handle_update(_max_message(61, "/radar"))
    main = fake.sent()[-1]["json"]
    assert "Прислать накопленное (1)" in str(main["attachments"])
    await bot.handle_update(_max_callback(61, MenuCb(section="kinds").pack()))
    assert "Типы постов" in fake.answers()[-1]["json"]["message"]["text"]
    await bot.handle_update(_max_callback(61, MenuCb(section="history").pack()))
    assert "Уже отправленное · подборка" in fake.answers()[-1]["json"]["message"]["text"]
    await bot.handle_update(_max_callback(61, MenuCb(section="digest_now").pack()))
    await bot.wait_background(5)
    assert any("Победа 1" in c["json"]["text"] for c in fake.sent())
    sub = await repo.get_platform_subscriber(db, "max", 61)
    pick = await picker.default_pick(db, sub, "h")
    await bot.handle_update(_max_callback(61, picker.with_(pick, o="k", v="go").pack()))
    await bot.wait_background(5)
    texts = [c["json"]["text"] for c in fake.sent()]
    assert "Уже отправленное: 1" in texts[-2] and "Готово: 1" in texts[-1]
    await bot.handle_update(_max_callback(61, PickCb(f="h", k=0, p=7, o="c", r=1, s="n", v="go").pack()))
    assert "хотя бы один тип" in fake.answers()[-1]["json"]["notification"]


async def test_home_menu_radar_on_top_and_soon_tools_below():
    screen = services.home_screen()
    rows = [[b.text for b in row] for row in screen.markup.inline_keyboard]
    assert rows == [
        ["🛰 Радар школ"],
        ["⭕ Кружочек", "💧 Вотермарка"],
        ["🎬 Монтаж · с 12.01.27", "✨ Виш AI · с 01.03.27"],
        ["🖼 Обр. фото · с 01.01.28", "🎨 Рисовать · с 01.01.27"],
    ]
    assert screen.markup.inline_keyboard[0][0].callback_data == MenuCb(section="main").pack()
    assert _all_callbacks_fit(screen.markup)
    to_max_attachments(screen.markup)


async def test_radar_menu_has_way_back_home(db, settings):
    sub = await _sub(db)
    screen = await services.main_screen(db, sub, settings=settings)
    last = screen.markup.inline_keyboard[-1]
    assert [b.text for b in last] == ["🏠 Главное меню"]
    assert last[0].callback_data == MenuCb(section="home").pack()
    assert screen.text.startswith("<b>🛰 Радар школ")


async def test_telegram_home_radar_and_soon_buttons(db, settings):
    dp, bot, session = await _make(db, settings)
    user, chat = User(id=5, is_bot=False, first_name="Оля"), Chat(id=5, type="private")
    await dp.feed_update(bot, _update(1, chat, user, "/start"))
    assert "Главное меню" in session.sent_texts()[-1]
    await dp.feed_update(bot, _callback(2, chat, user, MenuCb(section="main").pack()))
    edits = [r for r in session.requests if isinstance(r, EditMessageText)]
    assert "Типы постов: все" in edits[-1].text
    await dp.feed_update(bot, _callback(3, chat, user, MenuCb(section="home").pack()))
    edits = [r for r in session.requests if isinstance(r, EditMessageText)]
    assert "Главное меню" in edits[-1].text
    await dp.feed_update(bot, _callback(4, chat, user, MenuCb(section="t_edit").pack()))
    answer = session.requests[-1]
    assert answer.text == "🎬 Монтаж — появится с 12.01.2027. Пока раздел пустой." and answer.show_alert


async def test_max_home_and_soon_buttons(db, settings, fake, client):  # noqa: F811
    bot = _bot(db, settings, client)
    await bot.handle_update(_max_message(62, "/menu"))
    home = fake.sent()[-1]["json"]
    assert "Главное меню" in home["text"] and "видеосообщение Telegram" not in home["text"]
    assert "⭕ Кружочек · с 01.01.28" in str(home["attachments"])
    await bot.handle_update(_max_callback(62, MenuCb(section="t_circle").pack()))
    assert fake.answers()[-1]["json"]["notification"] == (
        "⭕ Кружочек — появится с 01.01.2028. Пока раздел пустой. В Telegram уже работает."
    )
    await bot.handle_update(_max_callback(62, MenuCb(section="t_wmark").pack()))
    assert fake.answers()[-1]["json"]["notification"] == "💧 Вотермарка — в разработке. Пока раздел пустой."
    await bot.handle_update(_max_callback(62, MenuCb(section="main").pack()))
    assert "Радар школ" in fake.answers()[-1]["json"]["message"]["text"]
    await bot.handle_update(_max_callback(62, MenuCb(section="home").pack()))
    assert "Главное меню" in fake.answers()[-1]["json"]["message"]["text"]
