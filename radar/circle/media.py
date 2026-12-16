"""Работа с ffmpeg: найти бинарник, прочитать параметры видео, собрать кружок и кадр-превью.

ffmpeg берётся из FFMPEG_PATH, затем из PATH, затем из пакета imageio-ffmpeg (в его колёсах для Linux,
Windows и macOS лежит статическая сборка с libx264). Последний вариант нужен для Pterodactyl: в контейнер
яйца Python нельзя поставить системный пакет, а pip install -r requirements.txt там выполняется сам.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

from radar.circle.options import CircleOptions, Crop, Part, VideoInfo, crop_for, trim_range

log = logging.getLogger(__name__)

RENDER_TIMEOUT = 600.0  # секунд на один кружок; минута 640×640 на одном ядре кодируется за 1–2 минуты
PROBE_TIMEOUT = 60.0
PREVIEW_BOX = 720  # длинная сторона кадра-превью


class MediaError(RuntimeError):
    """Ошибка ffmpeg с понятным пользователю текстом."""


_ffmpeg_cache: str | None = None


def find_ffmpeg(configured: str = "") -> str:
    global _ffmpeg_cache
    if configured:
        return configured
    if _ffmpeg_cache:
        return _ffmpeg_cache
    found = shutil.which("ffmpeg")
    if not found:
        try:
            import imageio_ffmpeg

            found = imageio_ffmpeg.get_ffmpeg_exe()
        except Exception as exc:  # пакет не установлен или нет сборки под эту платформу
            raise MediaError(
                "На сервере нет ffmpeg: установите пакет imageio-ffmpeg (pip install -r requirements.txt) "
                "или задайте FFMPEG_PATH"
            ) from exc
    _ffmpeg_cache = found
    return found


async def _run(cmd: list[str], timeout: float) -> tuple[int, str]:  # noqa: ASYNC109
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, err = await asyncio.wait_for(proc.communicate(), timeout)
    except (TimeoutError, asyncio.CancelledError):
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(Exception):
            await proc.wait()
        raise
    return proc.returncode or 0, err.decode("utf-8", errors="replace")


# ------------------------------------------------------------------ чтение параметров
_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_VIDEO_RE = re.compile(r"Stream #\d+:\d+.*?: Video: (.*)")
_SIZE_RE = re.compile(r"[ ,](\d{2,5})x(\d{2,5})[ ,\[]")
_FPS_RE = re.compile(r"(\d+(?:\.\d+)?) fps")
_ROTATION_RE = re.compile(r"rotation of (-?\d+(?:\.\d+)?) degrees")
_AUDIO_RE = re.compile(r"Stream #\d+:\d+.*?: Audio: ")


def parse_probe(stderr: str) -> VideoInfo:
    """Разобрать вывод `ffmpeg -i файл` (ffprobe в сборке imageio-ffmpeg нет)."""
    video = _VIDEO_RE.search(stderr)
    if not video:
        raise MediaError("В файле не нашлось видеодорожки")
    size = _SIZE_RE.search(video.group(1) + " ")
    if not size:
        raise MediaError("Не удалось узнать размер кадра")
    width, height = int(size.group(1)), int(size.group(2))
    # Поворот из метаданных телефона: ffmpeg при кодировании разворачивает кадр сам, поэтому
    # «настоящие» ширина и высота меняются местами.
    tail = stderr[video.end() :]
    next_stream = tail.find("Stream #")
    rotation = _ROTATION_RE.search(tail if next_stream < 0 else tail[:next_stream])
    if rotation and round(abs(float(rotation.group(1)))) % 180 == 90:
        width, height = height, width
    duration_match = _DURATION_RE.search(stderr)
    duration = 0.0
    if duration_match:
        h, m, s = duration_match.groups()
        duration = int(h) * 3600 + int(m) * 60 + float(s)
    fps_match = _FPS_RE.search(video.group(1))
    fps = float(fps_match.group(1)) if fps_match else 30.0
    return VideoInfo(
        width=width,
        height=height,
        duration=duration,
        fps=fps if 1 <= fps <= 240 else 30.0,
        has_audio=bool(_AUDIO_RE.search(stderr)),
    )


async def probe(path: Path, ffmpeg: str) -> VideoInfo:
    try:
        _, err = await _run([ffmpeg, "-hide_banner", "-i", str(path)], PROBE_TIMEOUT)
    except TimeoutError:
        raise MediaError("ffmpeg слишком долго читал файл") from None
    if "Invalid data found" in err or "moov atom not found" in err:
        raise MediaError("Файл повреждён или это не видео")
    return parse_probe(err)


def has_audio_stream(stderr: str) -> bool:
    return bool(_AUDIO_RE.search(stderr))


async def probe_audio(path: Path, ffmpeg: str) -> bool:
    """Есть ли в файле звуковая дорожка (для «заменить звук своим»)."""
    try:
        _, err = await _run([ffmpeg, "-hide_banner", "-i", str(path)], PROBE_TIMEOUT)
    except TimeoutError:
        return False
    return has_audio_stream(err)


# ------------------------------------------------------------------ команды
def _video_filter(info: VideoInfo, opts: CircleOptions, crop: Crop) -> str:
    chain = [f"crop={crop.side}:{crop.side}:{crop.x}:{crop.y}"]
    if opts.mirror:
        chain.append("hflip")
    chain.append(f"scale={crop.diameter}:{crop.diameter}:flags=lanczos")
    if opts.speed != 1.0:
        chain.append(f"setpts=PTS/{opts.speed:g}")
    if info.fps * opts.speed > 30.5:
        chain.append("fps=30")  # кружки Telegram записывает в 30 к/с; больше — только лишний вес
    chain.extend(["setsar=1", "format=yuv420p"])
    return ",".join(chain)


@dataclass(frozen=True)
class RenderJob:
    source: Path
    output: Path
    part: Part
    audio_source: Path | None = None  # для режима replace


def build_render_cmd(ffmpeg: str, info: VideoInfo, opts: CircleOptions, job: RenderJob) -> list[str]:
    crop = crop_for(info, opts)
    part = job.part
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-y", "-loglevel", "error"]
    cmd += ["-ss", f"{part.src_start:.3f}", "-t", f"{part.src_length:.3f}", "-i", str(job.source)]
    audio = opts.audio
    if audio == "replace" and job.audio_source is None:
        audio = "mute"
    if audio == "replace":
        cmd += ["-ss", f"{part.out_offset:.3f}", "-i", str(job.audio_source)]
    cmd += ["-map", "0:v:0", "-vf", _video_filter(info, opts, crop)]
    if audio == "keep" and info.has_audio:
        cmd += ["-map", "0:a:0"]
        if opts.speed != 1.0:
            cmd += ["-af", f"atempo={opts.speed:g}"]
    elif audio == "replace":
        cmd += ["-map", "1:a:0"]
    else:
        cmd += ["-an"]
    if audio != "mute" and not (audio == "keep" and not info.has_audio):
        cmd += ["-c:a", "aac", "-b:a", "128k", "-ar", "48000"]
    cmd += [
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-crf", "20",
        # Потолок битрейта держит минутный кружок около 25 МБ: Bot API принимает файлы до 50 МБ.
        "-maxrate", "3500k",
        "-bufsize", "7000k",
        "-profile:v", "high",
        "-movflags", "+faststart",
        "-threads", "2",
        "-t", f"{part.out_length:.3f}",
        str(job.output),
    ]  # fmt: skip
    return cmd


def preview_time(info: VideoInfo, opts: CircleOptions) -> float:
    start, end = trim_range(info, opts)
    return start + min(1.0, max(0.0, (end - start) / 2))


def build_preview_cmd(
    ffmpeg: str, info: VideoInfo, opts: CircleOptions, source: Path, output: Path
) -> list[str]:
    """Кадр целиком, всё вне будущего круга затемнено и обесцвечено — видно, куда встанет кружок."""
    crop = crop_for(info, opts)
    scale = min(1.0, PREVIEW_BOX / max(info.width, info.height))
    out_w, out_h = max(2, int(info.width * scale) // 2 * 2), max(2, int(info.height * scale) // 2 * 2)
    sx, sy = out_w / info.width, out_h / info.height
    cx = (crop.x + crop.side / 2) * sx
    cy = (crop.y + crop.side / 2) * sy
    r = crop.side / 2 * sx
    inside = f"lte(hypot(X/SW-{cx:.1f},Y/SH-{cy:.1f}),{r:.1f})"
    geq = (
        f"geq=lum='if({inside},lum(X,Y),lum(X,Y)*0.3)'"
        f":cb='if({inside},cb(X,Y),128+(cb(X,Y)-128)*0.2)'"
        f":cr='if({inside},cr(X,Y),128+(cr(X,Y)-128)*0.2)'"
    )
    # Кадр показываем без зеркала: так круг стоит там же, куда его двигают кнопки.
    chain = [f"scale={out_w}:{out_h}", "format=yuv444p", geq, "format=yuvj420p"]
    return [
        ffmpeg, "-hide_banner", "-nostdin", "-y", "-loglevel", "error",
        "-ss", f"{preview_time(info, opts):.3f}", "-i", str(source),
        "-frames:v", "1", "-vf", ",".join(chain), "-q:v", "3", str(output),
    ]  # fmt: skip


def _produced(path: Path) -> bool:
    return path.exists() and path.stat().st_size > 0


async def render(ffmpeg: str, info: VideoInfo, opts: CircleOptions, job: RenderJob) -> None:
    cmd = build_render_cmd(ffmpeg, info, opts, job)
    try:
        code, err = await _run(cmd, RENDER_TIMEOUT)
    except TimeoutError:
        raise MediaError("Кодирование заняло слишком много времени") from None
    if code != 0 or not _produced(job.output):
        log.warning("ffmpeg завершился с кодом %s: %s", code, err[-800:])
        raise MediaError("ffmpeg не смог собрать кружок")


async def render_preview(
    ffmpeg: str, info: VideoInfo, opts: CircleOptions, source: Path, output: Path
) -> None:
    cmd = build_preview_cmd(ffmpeg, info, opts, source, output)
    try:
        code, err = await _run(cmd, PROBE_TIMEOUT)
    except TimeoutError:
        raise MediaError("Превью готовилось слишком долго") from None
    if code != 0 or not _produced(output):
        log.warning("ffmpeg (превью) завершился с кодом %s: %s", code, err[-800:])
        raise MediaError("ffmpeg не смог сделать превью")
