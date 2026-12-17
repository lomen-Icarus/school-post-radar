"""Доустановка зависимостей на хостинге, где pip упирается в маленький /tmp.

На Pterodactyl каталог /tmp контейнера — tmpfs в памяти, по умолчанию 100 МБ (настройка Wings
``docker.tmpfs_size``). Яйцо Python Generic перед запуском делает ``pip install -r requirements.txt``, pip
распаковывает колёса во временную папку, и большое колесо (imageio-ffmpeg — 68 МБ) падает с
«No space left on device», хотя на диске сервера гигабайты свободны. pip ставит всё разом, поэтому при
такой ошибке не встаёт ни один новый пакет. Яйцо всё равно запускает бота, и тогда bot.py вызывает
ensure_installed(): если чего-то не хватает, тот же pip запускается ещё раз с TMPDIR на диске сервера.
"""

from __future__ import annotations

import importlib
import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

# Модуль для import → кому нужен (для сообщения в консоли).
OPTIONAL_MODULES = {
    "imageio_ffmpeg": "Кружочек",
    "PIL": "Вотермарка",
    "pillow_heif": "Вотермарка (HEIC)",
}
PIP_TIMEOUT = 20 * 60


def missing_modules() -> list[str]:
    return [name for name in OPTIONAL_MODULES if importlib.util.find_spec(name) is None]


def pip_command(root: Path, requirements: Path) -> list[str]:
    cmd = [sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "-r", str(requirements)]
    local = root / ".local"
    # Яйцо Python Generic ставит пакеты в /home/container/.local через --prefix; повторяем его выбор.
    cmd += ["--prefix", str(local)] if local.is_dir() else ["--user"]
    return cmd


def ensure_installed(root: Path, *, run=subprocess.run) -> list[str]:
    """Доставить недостающие пакеты из requirements.txt. Возвращает то, чего всё ещё нет."""
    missing = missing_modules()
    requirements = root / "requirements.txt"
    if not missing or not requirements.is_file():
        return missing
    tmp = root / ".tmp-pip"
    tmp.mkdir(exist_ok=True)
    env = {**os.environ, "TMPDIR": str(tmp), "PIP_CACHE_DIR": str(root / ".cache" / "pip")}
    what = ", ".join(sorted({OPTIONAL_MODULES[m] for m in missing}))
    print(f"Не установлены пакеты для: {what}. Доустанавливаю с временной папкой на диске…", flush=True)
    try:
        result = run(
            pip_command(root, requirements), env=env, cwd=str(root), timeout=PIP_TIMEOUT, check=False
        )
        if result.returncode != 0:
            print(
                f"pip завершился с кодом {result.returncode}: эти разделы бота работать не будут.", flush=True
            )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"Не удалось запустить pip: {exc}", flush=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    importlib.invalidate_caches()
    still = missing_modules()
    if not still:
        print("Пакеты установлены.", flush=True)
    return still
