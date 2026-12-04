"""Перевод клавиатур бота (aiogram InlineKeyboardMarkup) в inline_keyboard мессенджера MAX.

Клавиатуры строятся один раз в radar.bot.keyboards. callback_data Telegram и payload кнопок MAX — обычные
строки, поэтому в MAX уходят те же значения («m:regions», «fb:done:12») и разбираются теми же классами
CallbackData.
"""

from __future__ import annotations

from typing import Any

from aiogram.types import InlineKeyboardMarkup

from radar.maxbot.client import inline_keyboard

# Оформление кнопок: style Telegram → intent MAX.
_INTENTS = {"success": "positive", "danger": "negative"}
MAX_ROW_BUTTONS = 7
MAX_ROW_LINK_BUTTONS = 3
MAX_TEXT = 128


def to_max_attachments(markup: InlineKeyboardMarkup | None) -> list[dict[str, Any]]:
    if markup is None:
        return []
    rows: list[list[dict[str, Any]]] = []
    for row in markup.inline_keyboard:
        out_row: list[dict[str, Any]] = []
        for btn in row:
            text = btn.text[:MAX_TEXT]
            if btn.url:
                out_row.append({"type": "link", "text": text, "url": btn.url})
            elif btn.callback_data is not None:
                item: dict[str, Any] = {"type": "callback", "text": text, "payload": btn.callback_data}
                intent = _INTENTS.get(getattr(btn, "style", None) or "")
                if intent:
                    item["intent"] = intent
                out_row.append(item)
        if not out_row:
            continue
        limit = MAX_ROW_LINK_BUTTONS if any(b["type"] == "link" for b in out_row) else MAX_ROW_BUTTONS
        rows.extend(out_row[i : i + limit] for i in range(0, len(out_row), limit))
    return [inline_keyboard(rows)] if rows else []
