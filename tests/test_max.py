"""Бот в MAX: клиент API, клавиатуры, подписчики, обработка событий и рассылка — на поддельном сервере MAX."""

from __future__ import annotations

import asyncio
import json
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from radar.bot.callbacks import SchedCb
from radar.bot.keyboards import card_keyboard, regions_menu
from radar.classify.service import Classifier
from radar.config import Settings
from radar.db import repo
from radar.maxbot.bot import MaxBot
from radar.maxbot.client import MaxApiError, MaxClient
from radar.maxbot.markup import to_max_attachments
from radar.maxbot.runner import MaxRunner
from radar.pipeline.notifier import Notifier
from radar.pipeline.scanner import Scanner
from tests.test_notifier import _candidate


class FakeMax:
    """Поддельный platform-api2.max.ru: записывает запросы, отвечает по сценарию."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.responses: dict[tuple[str, str], list[httpx.Response]] = {}
        self.mid = 0

    def queue(self, method: str, path: str, *responses: httpx.Response) -> None:
        self.responses.setdefault((method, path), []).extend(responses)

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = urlsplit(str(request.url))
        params = {k: v[0] for k, v in parse_qs(url.query).items()}
        try:
            body = json.loads(request.content) if request.content else None
        except ValueError:  # загрузка файла: multipart, не JSON
            body = None
        self.calls.append(
            {
                "method": request.method,
                "path": url.path,
                "params": params,
                "json": body,
                "auth": request.headers.get("Authorization"),
            }
        )
        queued = self.responses.get((request.method, url.path))
        if queued:
            return queued.pop(0)
        if request.method == "POST" and url.path == "/messages":
            self.mid += 1
            return httpx.Response(200, json={"message": {"body": {"mid": f"mid.{self.mid}", "seq": 1}}})
        if url.path == "/me":
            return httpx.Response(200, json={"user_id": 1, "first_name": "Победы", "username": "radar_bot"})
        if url.path == "/updates":
            return httpx.Response(200, json={"updates": [], "marker": params.get("marker")})
        if url.path == "/subscriptions" and request.method == "GET":
            return httpx.Response(200, json={"subscriptions": []})
        return httpx.Response(200, json={"success": True})

    def sent(self) -> list[dict[str, Any]]:
        return [c for c in self.calls if c["method"] == "POST" and c["path"] == "/messages"]

    def answers(self) -> list[dict[str, Any]]:
        return [c for c in self.calls if c["path"] == "/answers"]


@pytest.fixture
def fake() -> FakeMax:
    return FakeMax()


@pytest.fixture
async def client(fake: FakeMax):
    c = MaxClient("max-token", per_chat_interval=0, rps=1000, transport=httpx.MockTransport(fake.handler))
    yield c
    await c.close()


def _bot(db, settings: Settings, client: MaxClient) -> MaxBot:
    scanner = Scanner(db, None, Classifier(None), settings)
    notifier = Notifier(None, db, settings, max_client=client)
    return MaxBot(client, db, settings, scanner=scanner, notifier=notifier, classifier=scanner.classifier)


def _user(uid: int, name: str = "Оля") -> dict[str, Any]:
    return {"user_id": uid, "first_name": name, "is_bot": False}


def _message(uid: int, text: str, *, chat_id: int | None = None) -> dict[str, Any]:
    recipient = (
        {"chat_type": "chat", "chat_id": chat_id} if chat_id else {"chat_type": "dialog", "user_id": 1}
    )
    return {
        "update_type": "message_created",
        "timestamp": 1,
        "message": {
            "sender": _user(uid),
            "recipient": recipient,
            "timestamp": 1,
            "body": {"mid": "m", "text": text},
        },
    }


def _callback(uid: int, payload: str, *, chat_id: int | None = None) -> dict[str, Any]:
    recipient = (
        {"chat_type": "chat", "chat_id": chat_id} if chat_id else {"chat_type": "dialog", "user_id": uid}
    )
    return {
        "update_type": "message_callback",
        "timestamp": 1,
        "callback": {"callback_id": f"cb-{payload}", "payload": payload, "user": _user(uid), "timestamp": 1},
        "message": {"recipient": recipient, "timestamp": 1, "body": {"mid": "menu", "text": "menu"}},
    }


# ------------------------------------------------------------------ клиент
async def test_client_sends_html_with_keyboard_and_token_header(fake, client):
    mid = await client.send_message(
        "<b>Привет</b>",
        user_id=5,
        attachments=to_max_attachments(card_keyboard(7, "https://vk.com/wall-1_2")),
    )
    call = fake.sent()[0]
    assert mid == "mid.1"
    assert call["auth"] == "max-token"  # токен — в заголовке, не в query
    assert call["params"] == {"user_id": "5", "disable_link_preview": "true"}
    assert call["json"]["format"] == "html" and call["json"]["text"] == "<b>Привет</b>"
    rows = call["json"]["attachments"][0]["payload"]["buttons"]
    assert rows[0] == [{"type": "link", "text": "🔗 Открыть пост", "url": "https://vk.com/wall-1_2"}]
    assert rows[1][0] == {"type": "callback", "text": "🙈 Не достижение", "payload": "fb:reject:7"}
    assert rows[1][1]["intent"] == "positive"


async def test_client_errors_and_retries(fake, client):
    fake.queue(
        "PUT", "/messages", httpx.Response(200, json={"success": False, "code": "not.found", "message": "x"})
    )
    with pytest.raises(MaxApiError) as exc:
        await client.edit_message("mid.1", "t")
    assert exc.value.code == "not.found" and exc.value.chat_unavailable

    fake.queue(
        "POST",
        "/messages",
        httpx.Response(
            429, headers={"Retry-After": "0"}, json={"code": "too.many.requests", "message": "slow"}
        ),
    )
    assert await client.send_message("t", chat_id=-77) == "mid.1"  # повтор после 429 удался
    assert [c["params"].get("chat_id") for c in fake.sent()] == ["-77", "-77"]

    fake.queue("POST", "/messages", httpx.Response(403, json={"code": "chat.denied", "message": "stopped"}))
    with pytest.raises(MaxApiError) as exc:
        await client.send_message("t", user_id=1)
    assert exc.value.status == 403 and exc.value.chat_unavailable

    with pytest.raises(ValueError):
        await client.send_message("t")


def test_regions_keyboard_fits_max_limits():
    regions = [
        repo.RegionState(f"m{i}", f"Округ {i}", f"Округ {i}", "okrug" if i > 1 else "city", i, True)
        for i in range(23)
    ]
    rows = to_max_attachments(regions_menu(regions))[0]["payload"]["buttons"]
    assert len(rows) <= 30 and sum(len(r) for r in rows) <= 210 and all(len(r) <= 7 for r in rows)
    assert rows[0][0]["payload"].startswith("rg:toggle:")


# -------------------------------------------------------------- подписчики
async def test_max_subscribers_do_not_collide_with_telegram(db):
    tg, _ = await repo.upsert_subscriber(db, 555, "tg", "TG", "13:00,21:00", "Europe/Moscow")
    assert (tg.platform, tg.platform_chat_id) == ("telegram", 555)
    a, created_a = await repo.upsert_platform_subscriber(
        db, "max", 555, "dialog", None, "Оля", "13:00", "Europe/Moscow"
    )
    b, created_b = await repo.upsert_platform_subscriber(
        db, "max", -900, "chat", None, "Чат", "13:00", "Europe/Moscow"
    )
    again, created_again = await repo.upsert_platform_subscriber(
        db, "max", 555, "dialog", None, "Оля Н.", "13:00", "Europe/Moscow"
    )
    assert created_a and created_b and not created_again
    assert a.chat_id < repo.FOREIGN_CHAT_ID_BASE and b.chat_id == a.chat_id - 1 and again.chat_id == a.chat_id
    assert a.profile_id == "max:chat:555" and tg.profile_id == "telegram:chat:555"
    assert again.first_name == "Оля Н." and again.platform_chat_type == "dialog"
    counts = await repo.count_subscribers(db)
    assert counts["telegram"] == 1 and counts["max"] == 2


# ------------------------------------------------------------------- бот
async def test_start_creates_dialog_subscriber_and_sends_menu(db, settings, fake, client):
    bot = _bot(db, settings, client)
    await bot.handle_update({"update_type": "bot_started", "timestamp": 1, "chat_id": 99, "user": _user(42)})
    sub = await repo.get_platform_subscriber(db, "max", 42)
    assert sub is not None and sub.platform_chat_type == "dialog" and sub.next_digest_at is not None
    msg = fake.sent()[0]
    assert msg["params"]["user_id"] == "42"
    assert "медиа-бот команды" in msg["json"]["text"] and "Оля" in msg["json"]["text"]
    payloads = [b["payload"] for row in msg["json"]["attachments"][0]["payload"]["buttons"] for b in row]
    assert payloads[0] == "m:main" and "m:t_circle" in payloads


async def test_callbacks_edit_menu_and_change_settings(db, settings, fake, client):
    bot = _bot(db, settings, client)
    await bot.handle_update(_message(42, "/start"))
    await bot.handle_update(_callback(42, "m:regions"))
    answer = fake.answers()[-1]
    assert answer["params"]["callback_id"] == "cb-m:regions"
    assert "Территории" in answer["json"]["message"]["text"]

    await bot.handle_update(_callback(42, "rg:toggle:ru21-city-cheboksary"))
    sub = await repo.get_platform_subscriber(db, "max", 42)
    assert "ru21-city-cheboksary" not in await repo.enabled_region_ids(db, sub.profile_id)
    assert fake.answers()[-1]["json"]["notification"].startswith("Выключено")

    await bot.handle_update(_callback(42, "sc:preset:1x21"))
    sub = await repo.get_platform_subscriber(db, "max", 42)
    assert (
        sub.digest_times == "21:00" and fake.answers()[-1]["json"]["notification"] == "Расписание сохранено"
    )

    await bot.handle_update(_callback(42, "mode:instant"))
    assert (await repo.get_platform_subscriber(db, "max", 42)).mode == "instant"

    await bot.handle_update(_callback(42, "garbage"))
    assert "устарела" in fake.answers()[-1]["json"]["notification"]


async def test_custom_times_input_and_no_timezone(db, settings, fake, client):
    bot = _bot(db, settings, client)
    await bot.handle_update(_message(7, "/start"))
    await bot.handle_update(_callback(7, SchedCb(action="custom").pack()))
    assert "Введите время" in fake.sent()[-1]["json"]["text"]
    await bot.handle_update(_message(7, "25:00"))
    assert "⚠️" in fake.sent()[-1]["json"]["text"]
    await bot.handle_update(_message(7, "9:30, 18:00"))
    sub = await repo.get_platform_subscriber(db, "max", 7)
    assert sub.digest_times == "09:30,18:00" and sub.mode == "digest"
    assert "Europe/Moscow" not in fake.sent()[-1]["json"]["text"]
    await bot.handle_update(_message(7, "/tz Asia/Yekaterinburg"))
    assert (await repo.get_platform_subscriber(db, "max", 7)).timezone == settings.timezone
    await bot.handle_update(_callback(7, SchedCb(action="tz").pack()))  # кнопка из старого сообщения
    assert "больше не настраивается" in fake.answers()[-1]["json"]["notification"]


async def test_group_chat_is_one_subscriber_and_ignores_chatter(db, settings, fake, client):
    bot = _bot(db, settings, client)
    await bot.handle_update({"update_type": "bot_added", "timestamp": 1, "chat_id": -500, "user": _user(8)})
    sub = await repo.get_platform_subscriber(db, "max", -500)
    assert sub is not None and sub.platform_chat_type == "chat"
    assert fake.sent()[-1]["params"] == {"chat_id": "-500", "disable_link_preview": "true"}
    before = len(fake.calls)
    await bot.handle_update(_message(8, "всем привет", chat_id=-500))
    assert len(fake.calls) == before  # обычная переписка в группе не трогает бота
    await bot.handle_update(_message(9, "/regions", chat_id=-500))
    assert "Территории" in fake.sent()[-1]["json"]["text"]
    assert await repo.get_platform_subscriber(db, "max", 9) is None  # участник подписчиком не стал
    await bot.handle_update({"update_type": "bot_removed", "timestamp": 1, "chat_id": -500, "user": _user(8)})
    assert not (await repo.get_platform_subscriber(db, "max", -500)).is_active


async def test_feedback_button_updates_card_and_hides_post(db, settings, fake, client):
    cid = await _candidate(db, -1, 10, ["ru21-city-cheboksary"])
    bot = _bot(db, settings, client)
    await bot.handle_update(_message(3, "/start"))
    await bot.handle_update(_callback(3, f"fb:reject:{cid}"))
    answer = fake.answers()[-1]["json"]
    assert "Победа" in answer["message"]["text"]
    rows = answer["message"]["attachments"][0]["payload"]["buttons"]
    assert rows[1][0]["payload"] == f"fb:why_ann:{cid}"  # после «🙈» — выбор причины
    assert rows[-1][0]["payload"] == f"fb:undo:{cid}"
    assert (await repo.get_candidate(db, cid)).review_status == "rejected"
    await bot.handle_update(_callback(3, f"fb:why_oth:{cid}"))
    rows = fake.answers()[-1]["json"]["message"]["attachments"][0]["payload"]["buttons"]
    assert rows[1][0]["text"] == "🙈 Причина: 🏫 Чужая школа"
    assert (await repo.get_candidate(db, cid)).reject_reason == "oth"


async def test_access_restriction_and_admin_commands(db, tmp_path, fake, client):
    settings = Settings(
        _env_file=None,
        DB_PATH=str(tmp_path / "x.sqlite"),
        MAX_ALLOWED_USER_IDS="11",
        MAX_ADMIN_IDS="12",
    )
    bot = _bot(db, settings, client)
    await bot.handle_update(_message(13, "/start"))
    assert "Доступ к боту ограничен" in fake.sent()[-1]["json"]["text"]
    assert await repo.get_platform_subscriber(db, "max", 13) is None
    await bot.handle_update(_message(11, "/stats"))
    assert not any("Статистика" in c["json"]["text"] for c in fake.sent())  # не админ
    await bot.handle_update(_message(12, "/stats"))
    assert "Статистика" in fake.sent()[-1]["json"]["text"] and "MAX 2" in fake.sent()[-1]["json"]["text"]


async def test_bot_stopped_pauses_and_restart_resumes(db, settings, fake, client):
    bot = _bot(db, settings, client)
    await bot.handle_update({"update_type": "bot_started", "timestamp": 1, "chat_id": 1, "user": _user(21)})
    await bot.handle_update({"update_type": "bot_stopped", "timestamp": 1, "chat_id": 1, "user": _user(21)})
    assert not (await repo.get_platform_subscriber(db, "max", 21)).is_active
    await bot.handle_update({"update_type": "bot_started", "timestamp": 1, "chat_id": 1, "user": _user(21)})
    assert (await repo.get_platform_subscriber(db, "max", 21)).is_active


# ---------------------------------------------------------------- рассылка
async def test_notifier_routes_digest_to_max_and_pauses_unreachable(db, settings, fake, client):
    await _candidate(db, -1, 10, ["ru21-city-cheboksary"])
    sub, _ = await repo.upsert_platform_subscriber(
        db, "max", 31, "dialog", None, "A", "13:00", "Europe/Moscow"
    )
    notifier = Notifier(None, db, settings, max_client=client)
    assert await notifier.deliver_digest(sub, manual=True) == 1
    texts = [c["json"]["text"] for c in fake.sent()]
    assert "Дайджест" in texts[0] and "Победа" in texts[1]
    assert all(c["params"]["user_id"] == "31" for c in fake.sent())
    row = await db.fetchone("SELECT message_id FROM deliveries WHERE chat_id = ?", (sub.chat_id,))
    assert row["message_id"] is None  # mid у MAX строковый — в INTEGER-колонку не пишем
    assert await notifier.deliver_digest(sub, manual=True) == 0  # уже доставлено

    other, _ = await repo.upsert_platform_subscriber(
        db, "max", 32, "dialog", None, "B", "13:00", "Europe/Moscow"
    )
    fake.queue(
        "POST", "/messages", httpx.Response(403, json={"code": "chat.denied", "message": "bot stopped"})
    )
    assert await notifier.deliver_digest(other, manual=True) == 0
    assert not (await repo.get_subscriber(db, other.chat_id)).is_active


async def test_telegram_subscribers_skipped_when_telegram_disabled(db, settings, fake, client):
    await _candidate(db, -1, 10, ["ru21-city-cheboksary"])
    tg, _ = await repo.upsert_subscriber(db, 77, None, None, "13:00", "Europe/Moscow")
    notifier = Notifier(None, db, settings, max_client=client)
    assert await notifier.deliver_digest(tg, manual=True) == 0
    assert (await repo.get_subscriber(db, 77)).is_active  # не отключаем: просто Telegram сейчас не настроен


# ------------------------------------------------------------------ polling
async def test_polling_processes_updates_and_advances_marker(db, settings, fake, client):
    fake.queue(
        "GET",
        "/subscriptions",
        httpx.Response(200, json={"subscriptions": [{"url": "https://old.example/hook", "time": 1}]}),
    )
    fake.queue(
        "GET",
        "/updates",
        httpx.Response(200, json={"updates": [_message(5, "/start")], "marker": 101}),
    )
    bot = _bot(db, settings, client)
    runner = MaxRunner(bot, settings)
    task = asyncio.create_task(runner.run())
    for _ in range(200):
        await asyncio.sleep(0.01)
        polls = [c for c in fake.calls if c["path"] == "/updates"]
        if len(polls) >= 2:
            break
    await runner.stop()
    await asyncio.wait_for(task, 2)
    assert any(c["method"] == "DELETE" and c["path"] == "/subscriptions" for c in fake.calls)
    assert any(c["path"] == "/me/commands" for c in fake.calls)
    assert polls[0]["params"].get("marker") is None and polls[1]["params"]["marker"] == "101"
    assert await repo.get_platform_subscriber(db, "max", 5) is not None


async def test_rejected_telegram_token_exits_with_clear_message(settings, monkeypatch):
    from aiogram.exceptions import TelegramUnauthorizedError
    from aiogram.methods import SetMyCommands

    import radar.app as app_module

    async def unauthorized(bot, settings):
        raise TelegramUnauthorizedError(method=SetMyCommands(commands=[]), message="Unauthorized")

    monkeypatch.setattr(app_module, "setup_bot_commands", unauthorized)
    settings.bot_token = "токен_от_BotFather"  # aiogram отвергает такой ещё при создании бота
    with pytest.raises(app_module.StartupError) as exc:
        await app_module.run(settings)
    assert "не похож на токен Telegram" in str(exc.value) and "токен_от_BotFather" not in str(exc.value)

    settings.bot_token = "1234567890:AAH" + "x" * 32  # правильный вид, но Telegram отвечает Unauthorized
    with pytest.raises(app_module.StartupError) as exc:
        await app_module.run(settings)
    assert "токен отозван или от другого бота" in str(exc.value)


async def test_max_feed_sport_and_region_buttons(db, settings, fake, client):
    from radar.bot.callbacks import KindCb, RegionPostsCb
    from tests.test_feed import KANASH, _cand

    await _cand(db, 1, mids=[KANASH])
    await _cand(db, 2, mids=[KANASH], kind="sport")
    bot = _bot(db, settings, client)
    await bot.handle_update(_message(61, "/start"))
    await bot.handle_update(_callback(61, KindCb(value="sport").pack()))
    assert "Отключено: 🏅 Спорт" in fake.answers()[-1]["json"]["notification"]
    await bot.handle_update(_callback(61, RegionPostsCb().pack()))
    assert "Достижения по территории" in fake.answers()[-1]["json"]["message"]["text"]
    await bot.handle_update(_callback(61, RegionPostsCb(m=KANASH).pack()))
    page = fake.answers()[-1]["json"]["message"]["text"]
    assert "Победа 1" in page and "Победа 2" not in page  # спорт выключен
    await bot.handle_update(_message(61, "/posts"))
    await bot.wait_background(5)
    texts = [c["json"]["text"] for c in fake.sent()]
    assert any("Победа 1" in t for t in texts) and "Это всё" in texts[-1]
