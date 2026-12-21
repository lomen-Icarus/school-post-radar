#!/usr/bin/env python3
"""Точка входа для панелей вроде Pterodactyl, где запускается один файл.

Эквивалент `python -m radar` / команды `radar`. Аргументы передаются как есть:
`python bot.py run`, `python bot.py init-db`, `python bot.py check-token`.
По умолчанию (без аргументов) запускается бот.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from radar.cli import main  # noqa: E402 — путь к пакету добавляется выше
from radar.utils.deps import ensure_installed  # noqa: E402

if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] == "run":
        # На Pterodactyl pip яйца падает на маленьком /tmp; доставляем пакеты сами (см. radar/utils/deps.py).
        ensure_installed(ROOT)
    main()
