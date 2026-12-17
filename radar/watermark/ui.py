"""Экраны «Вотермарки»: тексты (HTML, подходит и Telegram, и MAX) и клавиатуры."""

from __future__ import annotations

from html import escape

from aiogram.types import InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from radar.bot.callbacks import MenuCb, WmCb
from radar.watermark.engine import (
    CROPS,
    MARKS,
    POSITION_LABELS,
    POSITIONS,
    SIZES,
    WmOptions,
    crop_box,
    is_tall,
    mark_size,
    placement,
    ratio_label,
)
from radar.watermark.prefs import WmPrefs
from radar.watermark.sessions import WmPhoto

TITLE = "<b>💧 Вотермарка</b>"
GRID_ICONS = {
    "tl": "↖️",
    "tc": "⬆️",
    "tr": "↗️",
    "ml": "⬅️",
    "mc": "⏺",
    "mr": "➡️",
    "bl": "↙️",
    "bc": "⬇️",
    "br": "↘️",
}
SELECTED = "🟢"


def _mb(size: int) -> str:
    return f"{size / 1024 / 1024:.0f} МБ"


def _limit(max_bytes: int, platform: str) -> str:
    tail = " (ограничение Telegram для ботов)" if platform == "tg" else ""
    return f"Файл — до {_mb(max_bytes)}{tail}."


def intro_text(prefs: WmPrefs, max_bytes: int, platform: str) -> str:
    return (
        f"{TITLE}\n\n"
        "Кидай фото, можно пачкой, — сразу поставлю <b>стандартный</b> знак: "
        f"<b>{prefs.base.summary()}</b>.\n"
        "Хочешь другой знак, место или размер — жми «⚙️ Настроить».\n\n"
        "Лучше присылать <b>файлом</b> (📎 → Файл): так мессенджер не сожмёт фото. Готовое придёт файлом "
        "в том же качестве. Вытянутые кадры с телефона бот предложит обрезать до 3:4 или 2:3.\n"
        f"{_limit(max_bytes, platform)}"
    )


def intro_markup() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Стандартное", callback_data=WmCb(a="std"), style="success")
    kb.button(text="⚙️ Настроить", callback_data=WmCb(a="cfg"))
    kb.button(text="🏠 Главное меню", callback_data=MenuCb(section="home"))
    kb.adjust(2, 1)
    return kb.as_markup()


def std_text(prefs: WmPrefs) -> str:
    return f"{TITLE} · <b>✅ Стандартное</b>\n\nКидай фото — на все поставлю: <b>{prefs.base.summary()}</b>."


def std_markup() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="⚙️ Настроить", callback_data=WmCb(a="cfg"))
    kb.button(text="⬅️ Назад", callback_data=WmCb(a="intro"))
    kb.adjust(2)
    return kb.as_markup()


def cfg_text(prefs: WmPrefs) -> str:
    same = prefs.custom.base_dict() == prefs.base.base_dict()
    note = " (совпадает со стандартом)" if same else ""
    return (
        f"{TITLE} · <b>⚙️ Настроить</b>\n\n"
        f"Сейчас: <b>{prefs.custom.summary()}</b>{note}.\n"
        f"Стандарт: {prefs.base.summary()}.\n\n"
        "Выбери знак, место и размер и жми «Сделать так» — потом кидай пачку фото, все получат эти "
        "настройки. «⭐ Сделать стандартом» — запомнить их как стандарт."
    )


def cfg_markup(prefs: WmPrefs) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    sizes = _choice_rows(kb, 0, prefs.custom)
    kb.button(text="⭐ Сделать стандартом", callback_data=WmCb(a="mkstd"))
    kb.button(text="⬅️ Назад", callback_data=WmCb(a="intro"))
    kb.button(text="✅ СДЕЛАТЬ ТАК", callback_data=WmCb(a="do"), style="success")
    kb.adjust(*sizes, 2, 1)
    return kb.as_markup()


def wait_text(prefs: WmPrefs) -> str:
    return (
        f"{TITLE} · <b>✅ Сделать так</b>\n\n"
        f"Кидай фото — на все поставлю: <b>{prefs.custom.summary()}</b>.\n"
        "Чтобы вернуться к стандарту, открой раздел заново или жми «✅ Стандартное»."
    )


def wait_markup() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="⚙️ Изменить", callback_data=WmCb(a="cfg"))
    kb.button(text="✅ Стандартное", callback_data=WmCb(a="std"))
    kb.adjust(2)
    return kb.as_markup()


def _choice_rows(kb: InlineKeyboardBuilder, no: int, opts: WmOptions) -> list[int]:
    """Ряды «знак», «место 3×3», «размер» — общие для панели одного фото и экрана «Настроить»."""
    for key, (label, _file) in MARKS.items():
        mark = "✅ " if key == opts.mark else ""
        kb.button(text=f"{mark}{label}", callback_data=WmCb(a="mk", p=no, v=key))
    for pos in POSITIONS:
        icon = SELECTED if pos == opts.pos else GRID_ICONS[pos]
        kb.button(text=icon, callback_data=WmCb(a="ps", p=no, v=pos))
    for key, (label, share) in SIZES.items():
        mark = "✅ " if key == opts.size else ""
        kb.button(
            text=f"{mark}{label} {share * 100:.1f}%".replace(".", ","),
            callback_data=WmCb(a="sz", p=no, v=key),
        )
    return [3, 3, 3, 3, 2]


def _photo_line(photo: WmPhoto) -> str:
    info = photo.info
    how = "фото, сжато мессенджером" if photo.compressed else "файл"
    return f"<code>{escape(photo.name)}</code>, {info.width}×{info.height} ({how})"


def _crop_label(photo: WmPhoto) -> str:
    opts = photo.opts
    if opts.crop == "keep":
        return "как есть"
    side = "выше" if photo.info.height >= photo.info.width else "левее"
    other = "ниже" if photo.info.height >= photo.info.width else "правее"
    where = (
        "по центру" if opts.shift == 0 else f"рамка {side if opts.shift < 0 else other} ({abs(opts.shift)}%)"
    )
    return f"до {CROPS[opts.crop][0]}, {where}"


def result_size(photo: WmPhoto) -> tuple[int, int, int, int]:
    """Размер итогового кадра и знака на нём (без Pillow — по геометрии)."""
    left, top, right, bottom = crop_box(
        photo.info.width, photo.info.height, photo.opts.crop, photo.opts.shift
    )
    width, height = right - left, bottom - top
    place = placement(width, height, mark_size(photo.opts.mark), photo.opts)
    return width, height, place.width, place.height


def panel_text(photo: WmPhoto, base: WmOptions, intro: str | None = None) -> str:
    opts = photo.opts
    width, height, mw, mh = result_size(photo)
    lines = [f"{TITLE} · фото {photo.no}", "", _photo_line(photo)]
    if photo.compressed:
        lines.append("⚠️ Мессенджер сжал фото. Для полного качества пришли его файлом.")
    if is_tall(photo.info.width, photo.info.height):
        ratio = ratio_label(photo.info.width, photo.info.height)
        lines.append(f"✂️ Кадр вытянутый ({ratio}): <b>{_crop_label(photo)}</b>")
    lines += [
        f"Знак: <b>{MARKS[opts.mark][0]}</b> · место: <b>{_pos(opts.pos)}</b> · размер: <b>{SIZES[opts.size][0].lower()}</b>",
        f"📏 Итог: {width}×{height}, знак {mw}×{mh} px",
        "",
        f"⭐ Стандарт: {base.summary()}",
    ]
    body = "\n".join(lines)
    return f"{intro}\n\n{body}" if intro else body


def _pos(pos: str) -> str:
    return POSITION_LABELS[pos]


def panel_markup(photo: WmPhoto) -> InlineKeyboardMarkup:
    no, opts = photo.no, photo.opts
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Стандартное", callback_data=WmCb(a="def", p=no), style="success")
    sizes = [1, *_choice_rows(kb, no, opts)]
    if is_tall(photo.info.width, photo.info.height):
        for key, (label, _ratio) in CROPS.items():
            mark = "✅ " if key == opts.crop else ""
            kb.button(text=f"{mark}{label}", callback_data=WmCb(a="cr", p=no, v=key))
        sizes.append(3)
        if opts.crop != "keep":
            portrait = photo.info.height >= photo.info.width
            back, fwd = ("⬆️ Выше", "⬇️ Ниже") if portrait else ("⬅️ Левее", "➡️ Правее")
            kb.button(text=back, callback_data=WmCb(a="sh", p=no, v="-50"))
            kb.button(text="⏺ Центр", callback_data=WmCb(a="sh", p=no, v="0"))
            kb.button(text=fwd, callback_data=WmCb(a="sh", p=no, v="+50"))
            sizes.append(3)
    kb.button(text="👁 Превью", callback_data=WmCb(a="prev", p=no))
    kb.button(text="🎯 Поставить так", callback_data=WmCb(a="go", p=no))
    kb.button(text="⭐ Сделать стандартом", callback_data=WmCb(a="save", p=no))
    kb.button(text="🏠 Главное меню", callback_data=MenuCb(section="home"))
    sizes += [2, 2]
    kb.adjust(*sizes)
    return kb.as_markup()


def ask_crop_text(photo: WmPhoto) -> str:
    info = photo.info
    portrait = info.height >= info.width
    move = "выше или ниже" if portrait else "левее или правее"
    return (
        f"{TITLE} · фото {photo.no}\n\n"
        f"{_photo_line(photo)}\n\n"
        f"Кадр вытянутый: <b>{ratio_label(info.width, info.height)}</b>. Обрезать края до камерного формата?\n"
        "3:4 — как у камеры телефона, 2:3 — как у фотоаппарата. Рамку потом можно сдвинуть "
        f"{move}."
    )


def ask_crop_markup(photo: WmPhoto) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="✂️ 3:4", callback_data=WmCb(a="ask", p=photo.no, v="34"))
    kb.button(text="✂️ 2:3", callback_data=WmCb(a="ask", p=photo.no, v="23"))
    kb.button(text="Оставить как есть", callback_data=WmCb(a="ask", p=photo.no, v="keep"))
    kb.adjust(2, 1)
    return kb.as_markup()


def result_caption(photo: WmPhoto, filename: str, width: int, height: int) -> str:
    crop = "" if photo.opts.crop == "keep" else f" · обрезано {_crop_label(photo)}"
    warn = "\n⚠️ Мессенджер сжал фото — для полного качества пришли его файлом." if photo.compressed else ""
    return f"💧 {filename} · {width}×{height}\n{photo.opts.summary()}{crop}{warn}"


def result_markup(photo: WmPhoto) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text=f"✏️ Изменить фото {photo.no}", callback_data=WmCb(a="edit", p=photo.no))
    return kb.as_markup()


def preview_caption(photo: WmPhoto) -> str:
    return f"👁 Превью фото {photo.no} (уменьшено). Готовое придёт файлом в полном размере."
