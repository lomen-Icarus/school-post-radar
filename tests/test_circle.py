"""«Кружочек»: геометрия и нарезка, разбор ffmpeg, настоящий рендер и сценарий в Telegram."""

from __future__ import annotations

import asyncio
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from aiogram.methods import EditMessageText, GetFile, SendMessage, SendPhoto, SendVideoNote
from aiogram.types import Chat, File, Message, Update, User, Video

from radar.bot.callbacks import CircleCb, MenuCb
from radar.circle import media, presets
from radar.circle.options import (
    CircleOptions,
    VideoInfo,
    crop_for,
    fmt_time,
    parse_range,
    plan_parts,
    total_parts,
)
from radar.circle.sessions import SessionStore
from radar.config import Settings
from tests.test_bot_dispatch import RecordingSession, _callback, _make, _update

H = VideoInfo(width=1920, height=1080, duration=30.0)
V = VideoInfo(width=1080, height=1920, duration=30.0)


# ------------------------------------------------------------------ геометрия и время
def test_crop_horizontal_moves_left_right_only():
    center = crop_for(H, CircleOptions())
    assert (center.side, center.x, center.y, center.diameter) == (1080, 420, 0, 640)
    assert center.can_move_x and not center.can_move_y
    assert crop_for(H, CircleOptions(pos_x=-100)).x == 0
    assert crop_for(H, CircleOptions(pos_x=100)).x == 840
    assert crop_for(H, CircleOptions(pos_x=50)).x == 630
    assert crop_for(H, CircleOptions(pos_y=100)).y == 0  # по вертикали ходу нет


def test_crop_vertical_moves_up_down_and_zoom_frees_both_axes():
    up = crop_for(V, CircleOptions(pos_y=-100))
    assert (up.x, up.y) == (0, 0) and up.can_move_y and not up.can_move_x
    assert crop_for(V, CircleOptions(pos_y=100)).y == 840
    zoomed = crop_for(V, CircleOptions(zoom=2.0, pos_x=100, pos_y=-100))
    assert zoomed.side == 540 and zoomed.diameter == 540
    assert (zoomed.x, zoomed.y) == (540, 0)
    assert zoomed.can_move_x and zoomed.can_move_y


def test_long_video_splits_into_equal_notes():
    long = VideoInfo(width=1280, height=720, duration=150.0)
    parts = plan_parts(long, CircleOptions())
    assert len(parts) == 3 and all(p.out_length == pytest.approx(50.0) for p in parts)
    assert [p.src_start for p in parts] == pytest.approx([0, 50, 100])
    only_first = plan_parts(long, CircleOptions(split=False))
    assert len(only_first) == 1 and only_first[0].out_length == pytest.approx(60.0)
    fast = plan_parts(long, CircleOptions(speed=2.0))
    assert len(fast) == 2 and fast[0].src_length == pytest.approx(75.0)
    assert fast[1].out_offset == pytest.approx(37.5)
    trimmed = plan_parts(long, CircleOptions(start=10, end=40))
    assert len(trimmed) == 1 and trimmed[0].src_start == 10 and trimmed[0].src_length == pytest.approx(30)
    assert total_parts(VideoInfo(1280, 720, 3600.0), CircleOptions()) == 60
    assert len(plan_parts(VideoInfo(1280, 720, 3600.0), CircleOptions())) == 10  # не больше 10 за раз


def test_notes_word():
    from radar.circle.ui import notes_word

    assert [notes_word(n) for n in (1, 2, 5, 11, 21, 22, 12)] == [
        "кружок", "кружка", "кружков", "кружков", "кружок", "кружка", "кружков",
    ]  # fmt: skip


def test_parse_range_and_time_format():
    assert parse_range("0:12-0:47") == (12, 47)
    assert parse_range("12 47") == (12, 47)
    assert parse_range("1:05-") == (65, None)
    assert parse_range("-30") == (0, 30)
    assert parse_range("1:02.5 – 1:30") == (62.5, 90)
    assert parse_range("47-12") is None
    assert parse_range("abc") is None
    assert fmt_time(65) == "1:05" and fmt_time(62.5) == "1:02.5"


def test_preset_roundtrip_skips_trim_and_foreign_audio():
    opts = CircleOptions(start=5, end=9, pos_x=30, zoom=1.5, speed=1.5, audio="replace", mirror=True)
    loaded = CircleOptions.from_preset_json(opts.to_preset_json())
    assert (loaded.start, loaded.end, loaded.audio) == (0.0, None, "keep")
    assert (loaded.pos_x, loaded.zoom, loaded.speed, loaded.mirror) == (30, 1.5, 1.5, True)
    broken = CircleOptions.from_preset_json('{"pos_x": 999, "speed": 7, "zoom": "x"}')
    assert broken == CircleOptions()  # мусор не роняет бота
    clamped = CircleOptions.from_preset_json('{"pos_x": 999, "speed": 7}')
    assert clamped.pos_x == 100 and clamped.speed == 2.0


# ------------------------------------------------------------------ разбор ffmpeg
PHONE_STDERR = """
Input #0, mov,mp4,m4a,3gp,3g2,mj2, from 'IMG_1234.MOV':
  Duration: 00:01:12.48, start: 0.000000, bitrate: 15925 kb/s
  Stream #0:0[0x1](und): Video: hevc (Main) (hvc1 / 0x31637668), yuv420p(tv, bt709), 1920x1080, 15705 kb/s, 29.97 fps, 29.97 tbr, 600 tbn (default)
      Side data:
        displaymatrix: rotation of -90.00 degrees
  Stream #0:1[0x2](und): Audio: aac (LC) (mp4a / 0x6134706D), 44100 Hz, stereo, fltp, 125 kb/s (default)
"""


def test_parse_probe_handles_phone_rotation_and_audio():
    info = media.parse_probe(PHONE_STDERR)
    assert (info.width, info.height) == (1080, 1920)
    assert info.duration == pytest.approx(72.48) and info.fps == pytest.approx(29.97) and info.has_audio
    silent = media.parse_probe(PHONE_STDERR.split("  Stream #0:1")[0].replace("rotation of -90.00", "x"))
    assert (silent.width, silent.height, silent.has_audio) == (1920, 1080, False)
    with pytest.raises(media.MediaError):
        media.parse_probe("Input #0, wav\n  Stream #0:0: Audio: pcm_s16le")


def test_render_command_audio_modes(tmp_path):
    part = plan_parts(H, CircleOptions())[0]
    job = media.RenderJob(tmp_path / "in.mp4", tmp_path / "out.mp4", part)
    keep = media.build_render_cmd("ffmpeg", H, CircleOptions(speed=1.5), job)
    assert "atempo=1.5" in keep and "0:a:0" in keep and "setpts=PTS/1.5" in " ".join(keep)
    mute = media.build_render_cmd("ffmpeg", H, CircleOptions(audio="mute"), job)
    assert "-an" in mute and "0:a:0" not in mute
    no_file = media.build_render_cmd("ffmpeg", H, CircleOptions(audio="replace"), job)
    assert "-an" in no_file  # аудио ещё не прислали — без звука, а не ошибка ffmpeg
    with_file = media.RenderJob(job.source, job.output, part, tmp_path / "song.mp3")
    repl = media.build_render_cmd("ffmpeg", H, CircleOptions(audio="replace"), with_file)
    assert "1:a:0" in repl and str(tmp_path / "song.mp3") in repl
    vf = keep[keep.index("-vf") + 1]
    assert vf.startswith("crop=1080:1080:420:0,scale=640:640")


# ------------------------------------------------------------------ настоящий ffmpeg
def _make_video(path: Path, size: str = "1280x720", seconds: int = 3, audio: bool = True) -> Path:
    ffmpeg = media.find_ffmpeg()
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi"]
    cmd += ["-i", f"testsrc2=size={size}:rate=30:duration={seconds}"]
    if audio:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}", "-c:a", "aac", "-shortest"]
    cmd += ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(path)]
    subprocess.run(cmd, check=True)
    return path


@pytest.fixture(scope="module")
def sample_video(tmp_path_factory) -> Path:
    return _make_video(tmp_path_factory.mktemp("circle") / "sample.mp4")


async def test_real_render_makes_square_note_with_speed(sample_video, tmp_path):
    ffmpeg = media.find_ffmpeg()
    info = await media.probe(sample_video, ffmpeg)
    assert (info.width, info.height, info.has_audio) == (1280, 720, True)
    opts = CircleOptions(pos_x=100, speed=2.0, mirror=True)
    part = plan_parts(info, opts)[0]
    out = tmp_path / "note.mp4"
    await media.render(ffmpeg, info, opts, media.RenderJob(sample_video, out, part))
    result = await media.probe(out, ffmpeg)
    assert (result.width, result.height) == (640, 640)
    assert result.duration == pytest.approx(1.5, abs=0.15) and result.has_audio
    preview = tmp_path / "p.jpg"
    await media.render_preview(ffmpeg, info, opts, sample_video, preview)
    assert preview.read_bytes()[:2] == b"\xff\xd8"


# ------------------------------------------------------------------ сценарий в Telegram
class VideoSession(RecordingSession):
    """Фиктивный Telegram, который умеет отдать файл (getFile + скачивание)."""

    def __init__(self, files: dict[str, Path]) -> None:
        super().__init__()
        self.files = files

    async def make_request(self, bot, method, timeout=None):  # noqa: ASYNC109
        if isinstance(method, GetFile):
            self.requests.append(method)
            return File(file_id=method.file_id, file_unique_id=method.file_id, file_path=method.file_id)
        return await super().make_request(bot, method, timeout)

    async def stream_content(self, url: str, *args: Any, **kwargs: Any):
        yield self.files[url.rsplit("/", 1)[-1]].read_bytes()


def _video_update(update_id: int, chat: Chat, user: User, file_id: str, size: int, **video: Any) -> Update:
    message = Message(
        message_id=update_id,
        date=datetime.now(),
        chat=chat,
        from_user=user,
        video=Video(
            file_id=file_id,
            file_unique_id=file_id,
            width=video.get("width", 1280),
            height=video.get("height", 720),
            duration=video.get("duration", 3),
            file_size=size,
        ),
    )
    return Update(update_id=update_id, message=message)


async def _make_circle(db, settings: Settings, files: dict[str, Path]):
    dp, bot, _ = await _make(db, settings)
    session = VideoSession(files)
    bot.session = session
    return dp, bot, session


def _texts(session) -> list[str]:
    return [m.text for m in session.requests if isinstance(m, SendMessage | EditMessageText)]


async def test_telegram_circle_flow(db, settings, sample_video, tmp_path, monkeypatch):
    monkeypatch.setattr("radar.circle.sessions.tempfile.gettempdir", lambda: str(tmp_path))
    dp, bot, session = await _make_circle(db, settings, {"vid1": sample_video})
    user, chat = User(id=7, is_bot=False, first_name="Аня"), Chat(id=7, type="private")
    await dp.feed_update(bot, _update(1, chat, user, "/start"))
    await dp.feed_update(bot, _callback(2, chat, user, MenuCb(section="t_circle").pack()))
    assert "Пришли видео" in _texts(session)[-1] and "до 20 МБ" in _texts(session)[-1]

    await dp.feed_update(bot, _video_update(3, chat, user, "vid1", sample_video.stat().st_size))
    panel = _texts(session)[-1]
    assert "Видео: 1280×720, 0:03" in panel and "1 кружок" in panel

    await dp.feed_update(bot, _callback(4, chat, user, CircleCb(a="pos").pack()))
    assert "влево и вправо" in _texts(session)[-1]
    await dp.feed_update(bot, _callback(5, chat, user, CircleCb(a="px", v="+50").pack()))
    assert "50% вправо" in _texts(session)[-1]

    await dp.feed_update(bot, _callback(6, chat, user, CircleCb(a="trim").pack()))
    await dp.feed_update(bot, _update(7, chat, user, "0:01-0:03"))
    assert "0:01–0:03" in _texts(session)[-1]

    await dp.feed_update(bot, _callback(8, chat, user, CircleCb(a="prev").pack()))
    assert any(isinstance(m, SendPhoto) for m in session.requests)

    await dp.feed_update(bot, _callback(9, chat, user, CircleCb(a="pd").pack()))
    saved = await presets.load(db, 7, presets.DEFAULT_SLOT)
    assert saved is not None and saved.pos_x == 50

    await dp.feed_update(bot, _callback(10, chat, user, CircleCb(a="go").pack()))
    notes = [m for m in session.requests if isinstance(m, SendVideoNote)]
    assert len(notes) == 1 and notes[0].length == 640 and notes[0].duration == 2
    assert "✅ Готово" in _texts(session)[-1]

    # Следующее видео сразу получает ⭐ основные настройки.
    await dp.feed_update(bot, _video_update(11, chat, user, "vid1", sample_video.stat().st_size))
    assert "основные настройки" in _texts(session)[-1] and "50% вправо" in _texts(session)[-1]


async def test_telegram_circle_rejects_too_big_video(db, settings, tmp_path, monkeypatch):
    monkeypatch.setattr("radar.circle.sessions.tempfile.gettempdir", lambda: str(tmp_path))
    dp, bot, session = await _make_circle(db, settings, {})
    user, chat = User(id=8, is_bot=False, first_name="Петя"), Chat(id=8, type="private")
    await dp.feed_update(bot, _video_update(1, chat, user, "big", 45 * 1024 * 1024))
    assert "больше 20 МБ" in _texts(session)[-1]
    assert not any(isinstance(m, GetFile) for m in session.requests)


async def test_videos_in_groups_ignored_unless_asked(db, settings, sample_video, tmp_path, monkeypatch):
    monkeypatch.setattr("radar.circle.sessions.tempfile.gettempdir", lambda: str(tmp_path))
    dp, bot, session = await _make_circle(db, settings, {"vid1": sample_video})
    user, group = User(id=9, is_bot=False, first_name="Оля"), Chat(id=-100, type="group", title="Команда")
    await dp.feed_update(bot, _video_update(1, group, user, "vid1", 1000))
    assert not any(isinstance(m, GetFile) for m in session.requests)
    await dp.feed_update(bot, _callback(2, group, user, MenuCb(section="t_circle").pack()))
    await dp.feed_update(bot, _video_update(3, group, user, "vid1", 1000))
    assert any(isinstance(m, GetFile) for m in session.requests)


def test_local_bot_api_raises_limit():
    assert Settings(bot_token="1:x").circle_max_bytes == 20 * 1024 * 1024
    local = Settings(bot_token="1:x", telegram_api_url="http://127.0.0.1:8081")
    assert local.circle_max_bytes == 2000 * 1024 * 1024
    assert Settings(bot_token="1:x", circle_max_mb=50).circle_max_bytes == 50 * 1024 * 1024


async def test_session_store_cleans_files(tmp_path):
    store = SessionStore(tmp_path / "c")
    s = store.get_or_create(1)
    (s.workdir / "source.mp4").write_bytes(b"x")
    store.reset_media(s)
    assert list(s.workdir.iterdir()) == []
    store.drop(1)
    assert not s.workdir.exists()
    await asyncio.sleep(0)
