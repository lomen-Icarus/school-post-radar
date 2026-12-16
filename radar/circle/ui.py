"""Экраны «Кружочка»: тексты (HTML Telegram) и клавиатуры."""

from __future__ import annotations

from html import escape

from aiogram.types import InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from radar.bot.callbacks import CircleCb, MenuCb
from radar.circle import presets
from radar.circle.options import (
    MAX_NOTE_SECONDS,
    MAX_PARTS,
    SPEEDS,
    ZOOM_MAX,
    ZOOM_MIN,
    CircleOptions,
    VideoInfo,
    crop_for,
    fmt_speed,
    fmt_time,
    plan_parts,
    total_parts,
    trim_range,
)
from radar.circle.sessions import CircleSession

AUDIO_LABELS = {"keep": "🔊 Оригинал", "mute": "🔇 Без звука", "replace": "🎵 Свой звук"}
TITLE = "<b>⭕ Кружочек</b>"


def notes_word(count: int) -> str:
    """1 кружок, 2 кружка, 5 кружков."""
    if count % 10 == 1 and count % 100 != 11:
        return "кружок"
    if 2 <= count % 10 <= 4 and not 12 <= count % 100 <= 14:
        return "кружка"
    return "кружков"


def _mb(size: int) -> str:
    return f"{size / 1024 / 1024:.0f} МБ"


def intro_text(max_bytes: int, local_api: bool) -> str:
    limit = _mb(max_bytes)
    note = (
        ""
        if local_api
        else "\nБольше 20 МБ Telegram боту не отдаёт: сожми видео или пришли его файлом поменьше."
    )
    return (
        f"{TITLE}\n\n"
        "Пришли видео (обычным видео или файлом) — сделаю из него круглое видеосообщение.\n\n"
        "Дальше кнопками можно: обрезать по времени, сдвинуть круг влево-вправо или вверх-вниз, "
        "приблизить, ускорить или замедлить, убрать или заменить звук, порезать длинное видео на "
        f"несколько кружков. Кружок — до {MAX_NOTE_SECONDS:.0f} секунд, до 640×640.\n\n"
        f"Размер видео — до {limit}.{note}"
    )


def intro_markup() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="💾 Пресеты", callback_data=CircleCb(a="pre"))
    kb.button(text="🏠 Главное меню", callback_data=MenuCb(section="home"))
    kb.adjust(2)
    return kb.as_markup()


def position_label(info: VideoInfo, opts: CircleOptions) -> str:
    def axis(value: int, neg: str, pos: str) -> str:
        if value == 0:
            return ""
        return f"{abs(value)}% {neg if value < 0 else pos}"

    crop = crop_for(info, opts)
    parts = []
    if crop.can_move_x:
        parts.append(axis(opts.pos_x, "влево", "вправо"))
    if crop.can_move_y:
        parts.append(axis(opts.pos_y, "вверх", "вниз"))
    shown = ", ".join(p for p in parts if p)
    return shown or "по центру"


def preset_summary(opts: CircleOptions) -> str:
    bits = []
    if opts.pos_x or opts.pos_y:
        bits.append(f"сдвиг {opts.pos_x:+d}/{opts.pos_y:+d}")
    if opts.zoom != 1.0:
        bits.append(f"зум {opts.zoom:g}×")
    if opts.speed != 1.0:
        bits.append(fmt_speed(opts.speed))
    if opts.audio == "mute":
        bits.append("без звука")
    if not opts.split:
        bits.append("только 1 мин")
    if opts.mirror:
        bits.append("зеркало")
    return ", ".join(bits) or "по умолчанию"


def result_label(info: VideoInfo, opts: CircleOptions) -> str:
    start, end = trim_range(info, opts)
    out_total = (end - start) / opts.speed
    count = total_parts(info, opts)
    parts = plan_parts(info, opts)
    if count == 1:
        length = parts[0].out_length
        cut = " (только первая минута)" if out_total > MAX_NOTE_SECONDS + 0.05 else ""
        return f"1 кружок, {fmt_time(length)}{cut}"
    each = fmt_time(parts[0].out_length)
    over = f", сделаю первые {MAX_PARTS}" if count > MAX_PARTS else ""
    return f"{count} {notes_word(count)} подряд по {each}{over}"


def panel_text(session: CircleSession, intro: str | None = None) -> str:
    info, opts = session.info, session.opts
    assert info is not None
    start, end = trim_range(info, opts)
    sound = AUDIO_LABELS[opts.audio]
    if opts.audio == "keep" and not info.has_audio:
        sound = "🔇 в видео нет звука"
    if opts.audio == "replace":
        sound = f"🎵 {escape(session.audio_name)}" if session.audio_source else "🎵 жду аудиофайл"
    crop = crop_for(info, opts)
    lines = [
        TITLE,
        "",
        f"Видео: {info.width}×{info.height}, {fmt_time(info.duration)}",
        f"✂️ Отрезок: <b>{fmt_time(start)}–{fmt_time(end)}</b> ({fmt_time(end - start)})",
        f"🎯 Круг: <b>{position_label(info, opts)}</b>, зум {opts.zoom:g}×, {crop.diameter}×{crop.diameter}",
        f"⏩ Скорость: <b>{fmt_speed(opts.speed)}</b>" + (" · 🪞 зеркало" if opts.mirror else ""),
        f"Звук: <b>{sound}</b>",
        f"📏 Итог: <b>{result_label(info, opts)}</b>",
    ]
    body = "\n".join(lines)
    return f"{intro}\n\n{body}" if intro else body


def panel_markup(session: CircleSession) -> InlineKeyboardMarkup:
    info, opts = session.info, session.opts
    assert info is not None
    count = min(total_parts(info, opts), MAX_PARTS)
    long_video = (
        trim_range(info, opts)[1] - trim_range(info, opts)[0]
    ) / opts.speed > MAX_NOTE_SECONDS + 0.05
    kb = InlineKeyboardBuilder()
    kb.button(text="✂️ Обрезка", callback_data=CircleCb(a="trim"))
    kb.button(text="🎯 Положение и зум", callback_data=CircleCb(a="pos"))
    kb.button(text=f"⏩ Скорость {fmt_speed(opts.speed)}", callback_data=CircleCb(a="spd"))
    kb.button(text=f"Звук: {AUDIO_LABELS[opts.audio]}", callback_data=CircleCb(a="snd"))
    sizes = [2, 2]
    row = 0
    if long_video:
        label = "📏 Длинное: нарезать" if opts.split else "📏 Длинное: 1-я минута"
        kb.button(text=label, callback_data=CircleCb(a="split"))
        row += 1
    kb.button(text="🪞 Зеркало: вкл" if opts.mirror else "🪞 Зеркало: выкл", callback_data=CircleCb(a="mir"))
    sizes.append(row + 1)
    kb.button(text="👁 Превью кадра", callback_data=CircleCb(a="prev"))
    kb.button(text="🎬 Проба 5 с", callback_data=CircleCb(a="try"))
    kb.button(text="💾 Пресеты", callback_data=CircleCb(a="pre"))
    sizes += [2, 1]
    go = "✅ Сделать кружок" if count == 1 else f"✅ Сделать {count} {notes_word(count)}"
    kb.button(text=go, callback_data=CircleCb(a="go"), style="success")
    kb.button(text="🆕 Другое видео", callback_data=CircleCb(a="new"))
    kb.button(text="🏠 Главное меню", callback_data=MenuCb(section="home"))
    sizes += [1, 2]
    kb.adjust(*sizes)
    return kb.as_markup()


def _back(kb: InlineKeyboardBuilder) -> None:
    kb.button(text="⬅️ К настройкам", callback_data=CircleCb(a="menu"))


def trim_text(session: CircleSession) -> str:
    info, opts = session.info, session.opts
    assert info is not None
    start, end = trim_range(info, opts)
    return (
        f"{TITLE} · <b>✂️ Обрезка</b>\n\n"
        f"Сейчас: <b>{fmt_time(start)}–{fmt_time(end)}</b> ({fmt_time(end - start)}) "
        f"из {fmt_time(info.duration)}.\n\n"
        "Двигай начало и конец кнопками или напиши отрезок сообщением, например "
        "<code>0:12-0:47</code>, <code>12 47</code> или <code>1:05-</code> (до конца)."
    )


def trim_markup() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for action, label in (("ts", "Начало"), ("te", "Конец")):
        for delta in ("-10", "-1", "+1", "+10"):
            kb.button(text=f"{label} {delta}", callback_data=CircleCb(a=action, v=delta))
    kb.button(text="↺ Всё видео", callback_data=CircleCb(a="tr"))
    kb.button(text="👁 Превью", callback_data=CircleCb(a="prev"))
    _back(kb)
    kb.adjust(4, 4, 2, 1)
    return kb.as_markup()


def position_text(session: CircleSession) -> str:
    info, opts = session.info, session.opts
    assert info is not None
    crop = crop_for(info, opts)
    if crop.can_move_x and crop.can_move_y:
        hint = "Круг можно двигать в обе стороны: при зуме он меньше кадра."
    elif crop.can_move_x:
        hint = "Видео горизонтальное: круг двигается влево и вправо."
    elif crop.can_move_y:
        hint = "Видео вертикальное: круг двигается вверх и вниз."
    else:
        hint = "Видео квадратное: чтобы двигать круг, сначала приблизь (зум)."
    return (
        f"{TITLE} · <b>🎯 Положение и зум</b>\n\n"
        f"{hint}\n"
        f"Сейчас: <b>{position_label(info, opts)}</b>, зум <b>{opts.zoom:g}×</b>. "
        "Шаги — 10% и 50%, 100% — до самого края кадра.\n\n"
        "«👁 Превью» пришлёт кадр, на котором видно, куда встанет круг."
    )


def position_markup(session: CircleSession) -> InlineKeyboardMarkup:
    info, opts = session.info, session.opts
    assert info is not None
    crop = crop_for(info, opts)
    kb = InlineKeyboardBuilder()
    sizes: list[int] = []
    if crop.can_move_x:
        for text, value in (("⏪", "-50"), ("◀️", "-10"), ("⏺", "0"), ("▶️", "+10"), ("⏩", "+50")):
            kb.button(text=text, callback_data=CircleCb(a="px", v=value))
        sizes.append(5)
    if crop.can_move_y:
        for text, value in (("⏫", "-50"), ("🔼", "-10"), ("⏺", "0"), ("🔽", "+10"), ("⏬", "+50")):
            kb.button(text=text, callback_data=CircleCb(a="py", v=value))
        sizes.append(5)
    if opts.zoom > ZOOM_MIN:
        kb.button(text="🔍 −", callback_data=CircleCb(a="z", v="-"))
    kb.button(text=f"Зум {opts.zoom:g}×", callback_data=CircleCb(a="pos"))
    if opts.zoom < ZOOM_MAX:
        kb.button(text="🔍 +", callback_data=CircleCb(a="z", v="+"))
    sizes.append(1 + (opts.zoom > ZOOM_MIN) + (opts.zoom < ZOOM_MAX))
    kb.button(text="👁 Превью", callback_data=CircleCb(a="prev"))
    _back(kb)
    sizes.append(2)
    kb.adjust(*sizes)
    return kb.as_markup()


def speed_text(session: CircleSession) -> str:
    return (
        f"{TITLE} · <b>⏩ Скорость</b>\n\n"
        f"Сейчас: <b>{fmt_speed(session.opts.speed)}</b>. Звук ускоряется вместе с видео без «бурундука».\n"
        "На 2× в один кружок помещаются две минуты исходника."
    )


def speed_markup(opts: CircleOptions) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for speed in SPEEDS:
        mark = "✅ " if speed == opts.speed else ""
        kb.button(text=f"{mark}{fmt_speed(speed)}", callback_data=CircleCb(a="sp", v=f"{speed:g}"))
    _back(kb)
    kb.adjust(3, 3, 1)
    return kb.as_markup()


def sound_text(session: CircleSession) -> str:
    info = session.info
    assert info is not None
    no_audio = "" if info.has_audio else "\n\nВ этом видео звуковой дорожки нет."
    waiting = ""
    if session.opts.audio == "replace":
        waiting = (
            f"\n\nСвой звук: <b>{escape(session.audio_name)}</b>."
            if session.audio_source
            else "\n\nПришли аудиофайл, голосовое или видео — возьму из него звук. Он начнётся с начала кружка."
        )
    return f"{TITLE} · <b>Звук</b>\n\nЧто сделать со звуком?{no_audio}{waiting}"


def sound_markup(opts: CircleOptions) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for mode, label in AUDIO_LABELS.items():
        mark = "✅ " if mode == opts.audio else ""
        kb.button(text=f"{mark}{label}", callback_data=CircleCb(a="sa", v=mode))
    _back(kb)
    kb.adjust(3, 1)
    return kb.as_markup()


def presets_text(saved: dict[int, CircleOptions], has_video: bool) -> str:
    default = saved.get(presets.DEFAULT_SLOT)
    lines = [
        f"{TITLE} · <b>💾 Пресеты</b>",
        "",
        "Пресет запоминает положение круга, зум, скорость, звук (оригинал или без звука), нарезку и зеркало. "
        "Обрезка по времени у каждого видео своя.",
        "",
        f"⭐ Основные (сами применяются к новому видео): <b>{preset_summary(default) if default else 'не заданы'}</b>",
    ]
    for slot in presets.SLOTS:
        opts = saved.get(slot)
        lines.append(f"{slot}️⃣ Пресет {slot}: {preset_summary(opts) if opts else '— пусто'}")
    if not has_video:
        lines += ["", "Чтобы сохранить или применить пресет, сначала пришли видео."]
    return "\n".join(lines)


def presets_markup(saved: dict[int, CircleOptions], has_video: bool) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    sizes: list[int] = []
    if has_video:
        kb.button(text="⭐ Текущие → основные", callback_data=CircleCb(a="pd"))
        sizes.append(1)
        for slot in presets.SLOTS:
            if slot in saved:
                kb.button(text=f"▶️ Применить {slot}", callback_data=CircleCb(a="pl", v=str(slot)))
            kb.button(text=f"💾 Сохранить в {slot}", callback_data=CircleCb(a="ps", v=str(slot)))
            sizes.append(2 if slot in saved else 1)
    if presets.DEFAULT_SLOT in saved:
        kb.button(text="🧹 Сбросить основные", callback_data=CircleCb(a="pdx"))
        sizes.append(1)
    if has_video:
        _back(kb)
    else:
        kb.button(text="⬅️ Назад", callback_data=MenuCb(section="t_circle"))
    sizes.append(1)
    kb.adjust(*sizes)
    return kb.as_markup()
