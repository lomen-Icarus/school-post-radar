"""«Вотермарка»: геометрия по замерам образцов команды, рендер без лишних потерь, сценарии в Telegram и MAX."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import httpx
import numpy as np
import pytest
from aiogram.methods import EditMessageText, GetFile, SendDocument, SendMessage, SendPhoto
from aiogram.types import Chat, Document, Message, PhotoSize, Update, User
from PIL import Image, ImageCms

from radar.bot.callbacks import MenuCb, WmCb
from radar.watermark import engine, prefs
from radar.watermark.engine import WmOptions, crop_box, is_tall, placement, ratio_label
from tests.test_bot_dispatch import _callback, _make
from tests.test_circle import VideoSession
from tests.test_max import _bot, _user, client, fake  # noqa: F401
from tests.test_max import _callback as _max_callback

WHITE = engine.mark_size("white")


# ------------------------------------------------------------------ геометрия
@pytest.mark.parametrize(
    ("size", "expected"),
    [
        # Замеры образцов: Z63_7066 (6048×4032) — знак 705×238, отступы 60/59; DSC_2081 — 609×206, 52/51.
        ((6048, 4032), (5282, 3732, 706, 240, 60)),
        ((4032, 6048), (3266, 5748, 706, 240, 60)),
        ((3489, 5227), (2826, 4967, 611, 208, 52)),
        ((5928, 3957), (5177, 3663, 692, 235, 59)),
    ],
)
def test_standard_matches_team_samples(size, expected):
    p = placement(*size, WHITE, WmOptions())
    assert (p.x, p.y, p.width, p.height, p.margin) == expected


def test_size_counts_from_short_side_and_big_matches_summer_series():
    tall = placement(1080, 2340, WHITE, WmOptions())
    assert tall.width == round(1080 * 0.175)  # вытянутый кадр — от ширины, а не от высоты
    big = placement(3264, 4928, WHITE, WmOptions(size="big"))
    assert (big.width, big.margin) == (672, 57)  # D5100: 673×226, отступ 57


def test_all_positions_keep_equal_margins():
    w, h = 4000, 3000
    for pos in engine.POSITIONS:
        p = placement(w, h, WHITE, WmOptions(pos=pos))
        if pos[1] == "l":
            assert p.x == p.margin
        if pos[1] == "r":
            assert w - p.x - p.width == p.margin
        if pos[0] == "t":
            assert p.y == p.margin
        if pos[0] == "b":
            assert h - p.y - p.height == p.margin
    center = placement(w, h, WHITE, WmOptions(pos="mc"))
    assert abs((center.x + center.width / 2) - w / 2) <= 1


def test_tall_detection_crop_and_shift():
    assert is_tall(1080, 2340) and is_tall(1920, 1080) and not is_tall(3000, 4000) and not is_tall(4000, 6000)
    assert ratio_label(1080, 2340) == "9:19,5" and ratio_label(3000, 4000) == "3:4"
    assert crop_box(1080, 2340, "34") == (0, 450, 1080, 1890)
    assert crop_box(1080, 2340, "34", -100) == (0, 0, 1080, 1440)
    assert crop_box(1080, 2340, "23", 100) == (0, 720, 1080, 2340)
    assert crop_box(1920, 1080, "34") == (240, 0, 1680, 1080)  # горизонтальный — режем по бокам
    assert crop_box(3000, 4000, "23") == (0, 0, 3000, 4000)  # уже не длиннее 2:3 — не трогаем
    assert crop_box(1080, 2340, "keep") == (0, 0, 1080, 2340)


def test_base_json_roundtrip_ignores_garbage():
    opts = WmOptions(mark="color", pos="tl", size="big", crop="34", shift=50)
    restored = engine.base_from_json(engine.base_to_json(opts))
    assert (restored.mark, restored.pos, restored.size, restored.crop) == ("color", "tl", "big", "keep")
    assert engine.base_from_json('{"mark": "evil", "pos": 5}').base_dict() == WmOptions().base_dict()
    assert engine.base_from_json("not json") == WmOptions()


# ------------------------------------------------------------------ рендер
def _photo(path: Path, size=(1200, 800), *, orientation: int = 1, icc: bool = True) -> Path:
    # Плавный градиент, как небо или стена на фото: шум пережимается заметно хуже настоящих снимков.
    yy, xx = np.mgrid[0 : size[1], 0 : size[0]]
    pixels = np.dstack([xx * 255 // size[0], yy * 255 // size[1], (xx + yy) * 127 // sum(size)])
    im = Image.fromarray(pixels.astype(np.uint8), "RGB")
    exif = Image.Exif()
    exif[0x0112] = orientation
    exif[0x0110] = "TestCam"
    extra = {"icc_profile": ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()} if icc else {}
    im.save(path, "JPEG", quality=92, exif=exif.tobytes(), **extra)
    return path


def test_render_jpeg_keeps_size_profile_exif_and_pixels_outside_mark(tmp_path):
    src = _photo(tmp_path / "a.jpg")
    result = engine.render(src, tmp_path / "out", WmOptions())
    assert result.path.suffix == ".jpg" and (result.width, result.height) == (1200, 800)
    with Image.open(src) as a, Image.open(result.path) as b:
        assert b.info.get("icc_profile") == a.info.get("icc_profile")
        assert b.getexif().get(0x0110) == "TestCam"
        assert b.quantization == a.quantization  # то же качество, что у исходника
        diff = np.abs(np.asarray(a, dtype=np.int16) - np.asarray(b, dtype=np.int16))
    p = result.placement
    inside = diff[p.y : p.y + p.height, p.x : p.x + p.width].copy()
    diff[max(0, p.y - 16) : p.y + p.height + 16, max(0, p.x - 16) : p.x + p.width + 16] = 0
    assert diff.mean() < 1.0 and inside.mean() > 10


def test_render_applies_exif_rotation_and_crop(tmp_path):
    src = _photo(tmp_path / "r.jpg", size=(2340, 1080), orientation=6)  # на экране — вертикальное 1080×2340
    info = engine.probe(src)
    assert (info.width, info.height) == (1080, 2340)
    result = engine.render(src, tmp_path / "out", WmOptions(crop="34", shift=-100))
    assert (result.width, result.height) == (1080, 1440)
    with Image.open(result.path) as b:
        assert b.getexif().get(0x0112) == 1


def test_png_with_alpha_stays_png_and_exact_outside_mark(tmp_path):
    src = tmp_path / "t.png"
    base = np.zeros((600, 900, 4), dtype=np.uint8)
    base[..., 0], base[..., 3] = 200, 128
    Image.fromarray(base, "RGBA").save(src)
    result = engine.render(src, tmp_path / "out", WmOptions(pos="tl"))
    assert result.path.suffix == ".png"
    out = np.asarray(Image.open(result.path))
    p = result.placement
    mask = np.ones(out.shape[:2], bool)
    mask[p.y : p.y + p.height, p.x : p.x + p.width] = False
    assert (out[mask] == base[mask]).all()


def test_broken_file_gives_clear_error(tmp_path):
    bad = tmp_path / "x.jpg"
    bad.write_bytes(b"not an image")
    with pytest.raises(engine.WatermarkError):
        engine.probe(bad)


def test_preview_is_small_jpeg(tmp_path):
    src = _photo(tmp_path / "big.jpg", size=(3000, 2000))
    result = engine.render(src, tmp_path / "prev", WmOptions(), preview=True)
    assert max(result.width, result.height) == engine.PREVIEW_SIDE and result.path.suffix == ".jpg"


# ------------------------------------------------------------------ Telegram
def _doc_update(update_id: int, chat: Chat, user: User, file_id: str, name: str, size: int) -> Update:
    message = Message(
        message_id=update_id,
        date=datetime.now(),
        chat=chat,
        from_user=user,
        document=Document(
            file_id=file_id, file_unique_id=file_id, file_name=name, mime_type="image/jpeg", file_size=size
        ),
    )
    return Update(update_id=update_id, message=message)


def _photo_update(update_id: int, chat: Chat, user: User, file_id: str) -> Update:
    sizes = [PhotoSize(file_id=file_id, file_unique_id=file_id, width=1280, height=853, file_size=1000)]
    message = Message(message_id=update_id, date=datetime.now(), chat=chat, from_user=user, photo=sizes)
    return Update(update_id=update_id, message=message)


def _texts(session) -> list[str]:
    return [m.text for m in session.requests if isinstance(m, SendMessage | EditMessageText)]


@pytest.fixture
def photos(tmp_path) -> dict[str, Path]:
    return {
        "wide": _photo(tmp_path / "wide.jpg", size=(1500, 1000)),
        "tall": _photo(tmp_path / "tall.jpg", size=(1080, 2340)),
    }


async def _tg(db, settings, files, tmp_path, monkeypatch):
    monkeypatch.setattr("radar.watermark.sessions.tempfile.gettempdir", lambda: str(tmp_path))
    dp, bot, _ = await _make(db, settings)
    session = VideoSession(files)
    bot.session = session
    return dp, bot, session


async def test_telegram_standard_batch_and_custom(db, settings, photos, tmp_path, monkeypatch):
    dp, bot, session = await _tg(db, settings, photos, tmp_path, monkeypatch)
    user, chat = User(id=11, is_bot=False, first_name="Аня"), Chat(id=11, type="private")
    await dp.feed_update(bot, _callback(1, chat, user, MenuCb(section="t_wmark").pack()))
    intro = _texts(session)[-1]
    assert "Кидай фото" in intro and "до 20 МБ" in intro
    shown = [m for m in session.requests if isinstance(m, SendMessage | EditMessageText)][-1]
    buttons = [b.text for row in shown.reply_markup.inline_keyboard for b in row]
    assert buttons[:2] == ["✅ Стандартное", "⚙️ Настроить"]

    # После главного экрана пачка сразу получает стандартный знак, без панелей.
    await dp.feed_update(bot, _doc_update(2, chat, user, "wide", "DSC_0001.JPG", 5000))
    await dp.feed_update(bot, _doc_update(3, chat, user, "wide", "DSC_0002.JPG", 5000))
    docs = [m for m in session.requests if isinstance(m, SendDocument)]
    assert [d.document.filename for d in docs] == ["VISH_01_DSC_0001.jpg", "VISH_02_DSC_0002.jpg"]
    assert all("Белый, правый низ, обычный" in d.caption for d in docs)

    # «Настроить» → выбор → «Сделать так» → пачка в своих настройках.
    await dp.feed_update(bot, _callback(4, chat, user, WmCb(a="cfg").pack()))
    await dp.feed_update(bot, _callback(5, chat, user, WmCb(a="mk", v="color").pack()))
    await dp.feed_update(bot, _callback(6, chat, user, WmCb(a="ps", v="tl").pack()))
    assert "Цветной, левый верх" in _texts(session)[-1]
    await dp.feed_update(bot, _callback(7, chat, user, WmCb(a="do").pack()))
    assert "Кидай фото" in _texts(session)[-1]
    await dp.feed_update(bot, _doc_update(8, chat, user, "wide", "c.jpg", 5000))
    docs = [m for m in session.requests if isinstance(m, SendDocument)]
    assert "Цветной, левый верх" in docs[-1].caption

    # «Стандартное» снова ставит стандарт; «Сделать стандартом» его меняет.
    await dp.feed_update(bot, _callback(9, chat, user, WmCb(a="std").pack()))
    await dp.feed_update(bot, _doc_update(10, chat, user, "wide", "s.jpg", 5000))
    assert "Белый, правый низ" in [m for m in session.requests if isinstance(m, SendDocument)][-1].caption
    await dp.feed_update(bot, _callback(11, chat, user, WmCb(a="cfg").pack()))
    await dp.feed_update(bot, _callback(12, chat, user, WmCb(a="mkstd").pack()))
    assert (await prefs.load(db, 11)).base.mark == "color"
    await dp.feed_update(bot, _callback(13, chat, user, MenuCb(section="t_wmark").pack()))
    await dp.feed_update(bot, _doc_update(14, chat, user, "wide", "n.jpg", 5000))
    assert "Цветной, левый верх" in [m for m in session.requests if isinstance(m, SendDocument)][-1].caption


async def test_telegram_edit_single_photo_panel(db, settings, photos, tmp_path, monkeypatch):
    dp, bot, session = await _tg(db, settings, photos, tmp_path, monkeypatch)
    user, chat = User(id=15, is_bot=False, first_name="Аня"), Chat(id=15, type="private")
    await dp.feed_update(bot, _doc_update(1, chat, user, "wide", "one.jpg", 5000))
    await dp.feed_update(bot, _callback(2, chat, user, WmCb(a="edit", p=1).pack()))
    assert "фото 1" in _texts(session)[-1] and "1500×1000 (файл)" in _texts(session)[-1]
    await dp.feed_update(bot, _callback(3, chat, user, WmCb(a="sz", p=1, v="big").pack()))
    await dp.feed_update(bot, _callback(4, chat, user, WmCb(a="prev", p=1).pack()))
    assert any(isinstance(m, SendPhoto) for m in session.requests)
    await dp.feed_update(bot, _callback(5, chat, user, WmCb(a="go", p=1).pack()))
    docs = [m for m in session.requests if isinstance(m, SendDocument)]
    assert len(docs) == 2 and "крупный" in docs[-1].caption
    await dp.feed_update(bot, _callback(6, chat, user, WmCb(a="def", p=1).pack()))
    assert "Белый, правый низ" in [m for m in session.requests if isinstance(m, SendDocument)][-1].caption


async def test_telegram_tall_photo_marked_at_once_with_crop_buttons(
    db, settings, photos, tmp_path, monkeypatch
):
    dp, bot, session = await _tg(db, settings, photos, tmp_path, monkeypatch)
    user, chat = User(id=12, is_bot=False, first_name="Петя"), Chat(id=12, type="private")
    await dp.feed_update(bot, _doc_update(1, chat, user, "tall", "phone.jpg", 5000))
    docs = [m for m in session.requests if isinstance(m, SendDocument)]
    assert len(docs) == 1 and "1080×2340" in docs[0].caption and "вытянутый (9:19,5)" in docs[0].caption
    buttons = [b.text for row in docs[0].reply_markup.inline_keyboard for b in row]
    assert buttons == ["✂️ Обрезать 3:4", "✂️ Обрезать 2:3", "✏️ Изменить фото 1"]

    await dp.feed_update(bot, _callback(2, chat, user, WmCb(a="ask", p=1, v="34").pack()))
    docs = [m for m in session.requests if isinstance(m, SendDocument)]
    assert len(docs) == 2 and "1080×1440" in docs[-1].caption and "до 3:4" in docs[-1].caption
    buttons = [b.text for row in docs[-1].reply_markup.inline_keyboard for b in row]
    assert buttons == ["✂️ Обрезать 2:3", "↩️ Без обрезки", "✏️ Изменить фото 1"]

    # Рамку можно сдвинуть из панели фото.
    await dp.feed_update(bot, _callback(3, chat, user, WmCb(a="edit", p=1).pack()))
    await dp.feed_update(bot, _callback(4, chat, user, WmCb(a="sh", p=1, v="-50").pack()))
    assert "выше (50%)" in _texts(session)[-1]

    # Обычный кадр кнопок обрезки не получает.
    await dp.feed_update(bot, _doc_update(5, chat, user, "wide", "wide.jpg", 5000))
    docs = [m for m in session.requests if isinstance(m, SendDocument)]
    assert [b.text for row in docs[-1].reply_markup.inline_keyboard for b in row] == ["✏️ Изменить фото 2"]


def test_telegram_and_max_stores_do_not_wipe_each_other(tmp_path, monkeypatch):
    monkeypatch.setattr("radar.watermark.sessions.tempfile.gettempdir", lambda: str(tmp_path))
    from radar.watermark.flow import WatermarkFlow

    tg = WatermarkFlow(None, max_bytes=1, platform="tg")
    mx = WatermarkFlow(None, max_bytes=1, platform="max")
    _, path = mx.reserve(1, "a.jpg")
    path.write_bytes(b"x")
    tg.reserve(2, "b.jpg")  # первый запуск Telegram-хранилища чистит только свою папку
    assert path.exists()
    import shutil

    shutil.rmtree(path.parent)  # папку удалили снаружи — следующее фото всё равно сохранится
    _, again = mx.reserve(1, "c.jpg")
    assert again.parent.is_dir()


async def test_telegram_compressed_raw_big_and_groups(db, settings, photos, tmp_path, monkeypatch):
    dp, bot, session = await _tg(db, settings, photos, tmp_path, monkeypatch)
    user, chat = User(id=13, is_bot=False, first_name="Оля"), Chat(id=13, type="private")
    await dp.feed_update(bot, _photo_update(1, chat, user, "wide"))
    docs = [m for m in session.requests if isinstance(m, SendDocument)]
    assert "сжал фото" in docs[-1].caption  # сжатое фото обработано, но с предупреждением
    await dp.feed_update(bot, _callback(2, chat, user, WmCb(a="edit", p=1).pack()))
    assert "сжал фото" in _texts(session)[-1]
    await dp.feed_update(bot, _doc_update(3, chat, user, "x", "DSC_1.NEF", 5000))
    assert "RAW" in _texts(session)[-1]
    await dp.feed_update(bot, _doc_update(4, chat, user, "x", "huge.jpg", 30 * 1024 * 1024))
    assert "больше 20 МБ" in _texts(session)[-1]
    await dp.feed_update(bot, _callback(5, chat, user, WmCb(a="go", p=99).pack()))
    assert session.requests[-1].text == "Фото уже забыто — пришли его ещё раз"

    group = Chat(id=-200, type="group", title="Команда")
    before = sum(isinstance(m, GetFile) for m in session.requests)
    await dp.feed_update(bot, _doc_update(6, group, user, "wide", "g.jpg", 5000))
    assert sum(isinstance(m, GetFile) for m in session.requests) == before
    await dp.feed_update(bot, _callback(7, group, user, MenuCb(section="t_wmark").pack()))
    await dp.feed_update(bot, _doc_update(8, group, user, "wide", "g.jpg", 5000))
    assert sum(isinstance(m, GetFile) for m in session.requests) == before + 1


async def test_prefs_roundtrip_and_old_rows(db):
    await db.execute(
        "INSERT INTO watermark_settings (chat_id, base, auto, updated_at) VALUES (1, '{\"pos\": \"tl\"}', 1, 'x')"
    )
    old = await prefs.load(db, 1)
    assert old.base.pos == "tl" and old.custom == WmOptions()
    await prefs.save(db, 2, prefs.WmPrefs(custom=WmOptions(size="big")))
    assert (await prefs.load(db, 2)).custom.size == "big"


# ------------------------------------------------------------------ MAX
def _max_file_message(uid: int, url: str, name: str) -> dict:
    return {
        "update_type": "message_created",
        "timestamp": 1,
        "message": {
            "sender": _user(uid),
            "recipient": {"chat_type": "dialog", "user_id": 1},
            "timestamp": 1,
            "body": {
                "mid": "m",
                "text": "",
                "attachments": [
                    {"type": "file", "payload": {"url": url, "token": "t"}, "filename": name, "size": 10}
                ],
            },
        },
    }


async def test_max_watermark_download_and_file_upload(
    db,
    settings,
    fake,  # noqa: F811
    client,  # noqa: F811
    photos,
    tmp_path,
    monkeypatch,
):
    monkeypatch.setattr("radar.watermark.sessions.tempfile.gettempdir", lambda: str(tmp_path))
    bot = _bot(db, settings, client)
    fake.queue("GET", "/files/wide.jpg", httpx.Response(200, content=photos["wide"].read_bytes()))
    fake.queue("POST", "/uploads", httpx.Response(200, json={"url": "https://up.max.test/upload/1"}))
    fake.queue("POST", "/upload/1", httpx.Response(200, json={"token": "file-token"}))
    not_ready = {"code": "attachment.not.ready", "message": "errors.process.attachment.file.not.processed"}
    fake.queue("POST", "/messages", httpx.Response(400, json=not_ready))
    monkeypatch.setattr("radar.maxbot.client.ATTACHMENT_RETRY_DELAYS", (0.0,))
    await bot.handle_update(_max_file_message(70, "https://files.max.test/files/wide.jpg", "IMG_1.jpg"))
    await bot.wait_background(5)
    download = next(c for c in fake.calls if c["path"] == "/files/wide.jpg")
    assert download["auth"] is None  # токен бота на хранилище файлов не уходит
    sent = fake.sent()[-1]["json"]
    assert sent["attachments"][0] == {"type": "file", "payload": {"token": "file-token"}}
    assert sent["attachments"][1]["type"] == "inline_keyboard"
    assert "VISH_01_IMG_1.jpg" in sent["text"] and "Белый, правый низ" in sent["text"]
    assert next(c for c in fake.calls if c["path"] == "/uploads")["params"] == {"type": "file"}

    await bot.handle_update(_max_callback(70, WmCb(a="cfg").pack()))
    assert "Настроить" in fake.answers()[-1]["json"]["message"]["text"]


def test_image_attachment_parsing():
    from radar.maxbot.watermark import image_attachment

    photo = {"body": {"attachments": [{"type": "image", "payload": {"url": "https://x/p", "photo_id": 5}}]}}
    assert image_attachment(photo) == ("https://x/p", None, "photo_5.jpg", True)
    doc = {
        "body": {"attachments": [{"type": "file", "payload": {"url": "https://x/f"}, "filename": "a.txt"}]}
    }
    assert image_attachment(doc) is None
    assert image_attachment({"body": {"text": "hi"}}) is None


def test_pil_reads_saved_assets():
    for key in engine.MARKS:
        im = engine._mark(key)
        assert im.mode == "RGBA" and im.getchannel("A").getbbox() == (0, 0, *im.size)
