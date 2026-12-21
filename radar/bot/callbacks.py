"""Фабрики callback_data (лимит Telegram — 64 байта, поэтому значения короткие)."""

from __future__ import annotations

from aiogram.filters.callback_data import CallbackData


class MenuCb(CallbackData, prefix="m"):
    section: (
        str  # home (главное меню бота) | main (меню «Победы Абитуриента») | t_* (разделы в разработке) | mode | sched | regions | status | help | pause | resume | format | empty | feed | kinds
        # | feed10 | grades (классы) | pending (накопленное) | digest_now | history (уже отправленное) | sport (устар., → kinds)
    )


class ModeCb(CallbackData, prefix="mode"):
    value: str  # box | digest | instant


class SchedCb(CallbackData, prefix="sc"):
    action: str  # preset | interval | custom | tz
    value: str = ""


class RegionCb(CallbackData, prefix="rg"):
    action: str  # toggle | all | none | page
    value: str = ""


class FormatCb(CallbackData, prefix="fmt"):
    value: str  # cards | list | links


class FeedbackCb(CallbackData, prefix="fb"):
    action: str  # reject | done | undo
    cid: int


class NoopCb(CallbackData, prefix="noop"):
    pass


class RegionPostsCb(CallbackData, prefix="rp"):
    """Достижения одной территории: m — municipality_id (пусто — выбор территории), p — страница."""

    m: str = ""
    p: int = 0


class KindCb(CallbackData, prefix="kd"):
    """Настройка «Типы постов»: value — kind для переключения, «all» — включить все."""

    value: str


class GradeCb(CallbackData, prefix="gr"):
    """Фильтр «Классы» в «Типах постов»: value — номер класса 1–11 для переключения, «all» — включить все."""

    value: str


class PickCb(CallbackData, prefix="pk"):
    """Подборка постов. Всё состояние — в самой кнопке, поэтому экран переживает перезапуск бота.

    f — сценарий: n (накопленное, ещё не отправленное) | h (уже отправленное);
    k — битовая маска типов (порядок radar.bot.picker.KINDS); p — период в днях (0 — всё время);
    o — формат: c (карточки) | l (список) | k («Школа: ссылка»); r — битовая маска территорий
    (порядок MUNICIPALITIES); s — сортировка: n (новые) | o (старые) | r (по территориям) | t (по типу);
    n — сколько отправлять за раз: 0 (все) | 5 | 10; a — сдвиг следующей пачки (для уже отправленного);
    v — экран: «» (подборка) | k | p | o | r | s | n (выбор параметра) | go (отправить).
    """

    f: str
    k: int
    p: int
    o: str
    r: int
    s: str
    n: int = 0
    a: int = 0
    v: str = ""


class CircleCb(CallbackData, prefix="ci"):
    """«Кружочек». a — действие, v — значение. Состояние (видео и настройки) хранится в сессии чата.

    a: menu (панель) | trim (экран обрезки) | ts / te (сдвиг начала / конца на v секунд) | tr (сброс обрезки)
    | pos (экран положения) | px / py (сдвиг круга на v %, «0» — по центру) | z (зум ±v) | spd (экран
    скорости) | sp (скорость v) | snd (экран звука) | sa (режим звука v) | split | mir (переключатели)
    | prev (кадр-превью) | try (проба 5 с) | go (сделать) | pre (пресеты) | pd (сделать основными)
    | pdx (сбросить основные) | ps / pl (сохранить в слот v / загрузить слот v) | new (другое видео).
    """

    a: str
    v: str = ""


class WmCb(CallbackData, prefix="wm"):
    """«Вотермарка». a — действие, p — номер фото в сессии (0 — экран «Настроить»), v — значение.

    a: intro (экран раздела) | std (режим «стандартное») | cfg (экран «Настроить») | do («Сделать так»: фото
    получают свои настройки) | mkstd (свои настройки → стандарт) | mk / ps / sz (знак, место, размер v)
    | ask (ответ про обрезку вытянутого кадра v) | edit (панель одного фото) | cr (обрезка v: keep | 34 | 23)
    | sh (сдвиг рамки на v %, «0» — по центру) | menu | prev (превью) | go (поставить как на панели)
    | def (поставить стандарт) | save (настройки фото → стандарт).
    """

    a: str
    p: int = 0
    v: str = ""
