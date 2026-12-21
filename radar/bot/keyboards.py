from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from radar.bot import picker
from radar.bot.callbacks import (
    FeedbackCb,
    FormatCb,
    GradeCb,
    KindCb,
    MenuCb,
    ModeCb,
    NoopCb,
    PickCb,
    RegionCb,
    RegionPostsCb,
    SchedCb,
)
from radar.bot.texts import (
    FORMAT_LABELS,
    KIND_LABELS,
    MODE_BUTTONS,
    MODE_LABELS,
    RADAR_LABEL,
    TOOLS,
    soon_button,
)
from radar.classify import grades
from radar.classify.hints import BY_CODE, REASONS
from radar.db.repo import RegionState, Subscriber
from radar.registry.municipalities import BY_ID


def home_menu(platform: str = "telegram") -> InlineKeyboardMarkup:
    """Главное меню бота: сверху «Победы Абитуриента», под ним остальные разделы по два в ряд."""
    kb = InlineKeyboardBuilder()
    kb.button(text=RADAR_LABEL, callback_data=MenuCb(section="main"), style="primary")
    for section in TOOLS:
        kb.button(text=soon_button(section, platform), callback_data=MenuCb(section=section))
    kb.adjust(1, 2)
    return kb.as_markup()


def main_menu(
    sub: Subscriber, enabled_regions: int, total_regions: int, pending: int | None = None
) -> InlineKeyboardMarkup:
    """Меню «Победы Абитуриента» (section «main»): сверху — настройки по две в ряд (Режим | Статус,
    Расписание | Формат, Территории | Типы постов, Пауза | Помощь), ниже — накопленное и уже
    отправленное, в самом низу — возврат в главное меню бота."""
    kb = InlineKeyboardBuilder()
    kb.button(text=MODE_BUTTONS.get(sub.mode, MODE_BUTTONS["digest"]), callback_data=MenuCb(section="mode"))
    kb.button(text="📊 Статус", callback_data=MenuCb(section="status"))
    kb.button(text="🕐 Расписание", callback_data=MenuCb(section="sched"))
    kb.button(text="📇 Формат", callback_data=MenuCb(section="format"))
    kb.button(text=f"🗺 Территории {enabled_regions}/{total_regions}", callback_data=MenuCb(section="regions"))
    kinds_on = len(KIND_LABELS) - len(sub.excluded_kinds & set(KIND_LABELS))
    kb.button(text=f"🏷 Типы постов {kinds_on}/{len(KIND_LABELS)}", callback_data=MenuCb(section="kinds"))
    if sub.is_active:
        kb.button(text="⏸ Пауза", callback_data=MenuCb(section="pause"), style="danger")
    else:
        kb.button(text="▶️ Возобновить", callback_data=MenuCb(section="resume"), style="success")
    kb.button(text="❓ Помощь", callback_data=MenuCb(section="help"))
    count = f" ({pending})" if pending else ""
    pending_label = "📦 Открыть коробку" if sub.is_box else "📤 Прислать накопленное"
    kb.button(text=f"{pending_label}{count}", callback_data=MenuCb(section="pending"), style="primary")
    kb.button(text="🗂 Уже отправленное", callback_data=MenuCb(section="history"))
    kb.button(text="🏠 Главное меню", callback_data=MenuCb(section="home"))
    kb.adjust(2, 2, 2, 2, 1, 1, 1)
    return kb.as_markup()


def kinds_menu(sub: Subscriber) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for kind, label in KIND_LABELS.items():
        on = kind not in sub.excluded_kinds
        kb.button(text=f"{'✅' if on else '⬜'} {label}", callback_data=KindCb(value=kind))
    grades_on = len(grades.ALL_GRADES - sub.excluded_grades)
    kb.button(text=f"🔢 Классы {grades_on}/{len(grades.GRADES)}", callback_data=MenuCb(section="grades"))
    kb.adjust(2)
    kb.row(InlineKeyboardButton(text="✅ Включить все", callback_data=KindCb(value="all").pack()))
    back_row(kb)
    return kb.as_markup()


def grades_menu(sub: Subscriber) -> InlineKeyboardMarkup:
    """Классы 1–11 (по 4 в ряд), «Включить все» и возврат к типам постов."""
    kb = InlineKeyboardBuilder()
    for grade in grades.GRADES:
        on = grade not in sub.excluded_grades
        kb.button(text=f"{'✅' if on else '⬜'} {grade}", callback_data=GradeCb(value=str(grade)))
    kb.adjust(4)
    kb.row(InlineKeyboardButton(text="✅ Все классы", callback_data=GradeCb(value="all").pack()))
    back_row(kb, "kinds")
    return kb.as_markup()


def pending_menu(mine: int) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text=f"✅ Всё по моим настройкам ({mine})", callback_data=MenuCb(section="digest_now"))
    kb.button(text="🎛 Выбрать параметры", callback_data=MenuCb(section="pick"))
    kb.button(text="📥 Только 5", callback_data=MenuCb(section="feed"))
    kb.button(text="📥 Только 10", callback_data=MenuCb(section="feed10"))
    kb.adjust(1, 1, 2)
    back_row(kb)
    return kb.as_markup()


def pick_menu(pick: PickCb, count: int) -> InlineKeyboardMarkup:
    """Экран подборки: параметры, «Отправить» и «Назад»."""

    def to(view: str) -> str:
        return picker.with_(pick, v=view).pack()

    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="🏷 Тип", callback_data=to("k")),
        InlineKeyboardButton(text="📅 Период", callback_data=to("p")),
    )
    kb.row(
        InlineKeyboardButton(text="📇 Формат", callback_data=to("o")),
        InlineKeyboardButton(text="🗺 Территории", callback_data=to("r")),
    )
    kb.row(
        InlineKeyboardButton(text="↕️ Порядок", callback_data=to("s")),
        InlineKeyboardButton(text="🔢 Сколько", callback_data=to("n")),
    )
    if count:
        label = f"📤 Отправить {pick.n} из {count}" if 0 < pick.n < count else f"📤 Отправить ({count})"
        kb.row(
            InlineKeyboardButton(
                text=label, callback_data=picker.with_(pick, a=0, v="go").pack(), style="success"
            )
        )
    back_row(kb, "pending" if pick.f == "n" else "main")
    return kb.as_markup()


def pick_menu_param(pick: PickCb) -> InlineKeyboardMarkup:
    """Выбор одного параметра подборки. Типы и территории — переключатели, остальное — выбор с возвратом."""
    kb = InlineKeyboardBuilder()
    done = picker.with_(pick, v="").pack()
    if pick.v == "k":
        for i, (_kind, label) in enumerate(KIND_LABELS.items()):
            on = bool(pick.k >> i & 1)
            kb.button(
                text=f"{'✅' if on else '⬜'} {label}", callback_data=picker.with_(pick, k=pick.k ^ (1 << i))
            )
        kb.adjust(2)
        kb.row(
            InlineKeyboardButton(text="✅ Все", callback_data=picker.with_(pick, k=picker.ALL_KINDS).pack()),
            InlineKeyboardButton(text="⬜ Ни одного", callback_data=picker.with_(pick, k=0).pack()),
        )
    elif pick.v == "r":
        regions = picker.REGION_IDS
        for i, mid in enumerate(regions):
            m = BY_ID[mid]
            on = bool(pick.r >> i & 1)
            kb.button(
                text=f"{'✅' if on else '⬜'} {m.short_name}",
                callback_data=picker.with_(pick, r=pick.r ^ (1 << i)),
            )
        kb.adjust(*([1] * sum(1 for m in regions if BY_ID[m].municipality_type == "city")), 2)
        kb.row(
            InlineKeyboardButton(
                text="✅ Все", callback_data=picker.with_(pick, r=picker.ALL_REGIONS).pack()
            ),
            InlineKeyboardButton(text="⬜ Ни одной", callback_data=picker.with_(pick, r=0).pack()),
        )
    elif pick.v == "p":
        for days, label in picker.PERIODS:
            mark = "✅ " if pick.p == days else ""
            kb.button(text=f"{mark}{label.capitalize()}", callback_data=picker.with_(pick, p=days, v=""))
        kb.adjust(2)
    elif pick.v == "o":
        for code, value in picker.FORMATS.items():
            mark = "✅ " if pick.o == code else ""
            kb.button(text=f"{mark}{FORMAT_LABELS[value]}", callback_data=picker.with_(pick, o=code, v=""))
        kb.adjust(1)
    elif pick.v == "n":
        for size, label in picker.SIZES:
            mark = "✅ " if pick.n == size else ""
            kb.button(text=f"{mark}{label}", callback_data=picker.with_(pick, n=size, v=""))
        kb.adjust(3)
    elif pick.v == "s":
        for code, label in picker.SORTS:
            mark = "✅ " if pick.s == code else ""
            kb.button(text=f"{mark}{label.capitalize()}", callback_data=picker.with_(pick, s=code, v=""))
        kb.adjust(2)
    kb.row(InlineKeyboardButton(text="✔️ Готово", callback_data=done))
    return kb.as_markup()


def pick_done_keyboard(pick: PickCb, more: PickCb | None = None, rest: int = 0) -> InlineKeyboardMarkup:
    """После отправки подборки: «Ещё N» (следующая пачка), «Изменить подборку», «Меню»."""
    kb = InlineKeyboardBuilder()
    if more is not None and rest:
        cap = picker.CARDS_LIMIT if more.o == "c" else picker.LIST_LIMIT
        size = min(more.n or cap, rest)
        kb.row(InlineKeyboardButton(text=f"📥 Ещё {size}", callback_data=more.pack(), style="primary"))
    kb.row(
        InlineKeyboardButton(text="🎛 Изменить подборку", callback_data=pick.pack()),
        InlineKeyboardButton(text="⚙️ Меню", callback_data=MenuCb(section="main").pack()),
    )
    return kb.as_markup()


def back_row(kb: InlineKeyboardBuilder, section: str = "main") -> None:
    kb.row(InlineKeyboardButton(text="◀️ Назад", callback_data=MenuCb(section=section).pack()))


def mode_menu(sub: Subscriber) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for value, label in MODE_LABELS.items():
        mark = "✅ " if sub.mode == value else ""
        kb.button(
            text=f"{mark}{label}",
            callback_data=ModeCb(value=value),
            style="primary" if sub.mode == value else None,
        )
    kb.adjust(1)
    back_row(kb)
    return kb.as_markup()


SCHEDULE_PRESETS: dict[str, tuple[str, str]] = {
    "1x13": ("1 раз в день · 13:00", "13:00"),
    "1x21": ("1 раз в день · 21:00", "21:00"),
    "2x": ("2 раза в день · 13:00 и 21:00", "13:00,21:00"),
    "3x": ("3 раза в день · 09:00, 13:00, 21:00", "09:00,13:00,21:00"),
}


def schedule_menu(sub: Subscriber) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for key, (label, times) in SCHEDULE_PRESETS.items():
        active = sub.digest_times == times
        kb.button(text=("✅ " if active else "") + label, callback_data=SchedCb(action="preset", value=key))
    kb.adjust(1)
    interval_row = []
    for days, label in ((1, "Каждый день"), (2, "Раз в 2 дня"), (3, "Раз в 3 дня"), (7, "Раз в неделю")):
        mark = "✅ " if sub.interval_days == days else ""
        interval_row.append(
            InlineKeyboardButton(
                text=f"{mark}{label}", callback_data=SchedCb(action="interval", value=str(days)).pack()
            )
        )
    kb.row(*interval_row[:2])
    kb.row(*interval_row[2:])
    kb.row(
        InlineKeyboardButton(text="✏️ Своё время", callback_data=SchedCb(action="custom").pack()),
        InlineKeyboardButton(text="🌍 Часовой пояс", callback_data=SchedCb(action="tz").pack()),
    )
    back_row(kb)
    return kb.as_markup()


def regions_menu(regions: list[RegionState]) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    cities = [r for r in regions if r.municipality_type == "city"]
    okrugs = [r for r in regions if r.municipality_type == "okrug"]
    for r in cities:
        kb.row(
            InlineKeyboardButton(
                text=f"{'✅' if r.enabled else '⬜'} {r.short_name}",
                callback_data=RegionCb(action="toggle", value=r.municipality_id).pack(),
            )
        )
    buttons = [
        InlineKeyboardButton(
            text=f"{'✅' if r.enabled else '⬜'} {r.short_name}",
            callback_data=RegionCb(action="toggle", value=r.municipality_id).pack(),
        )
        for r in okrugs
    ]
    for i in range(0, len(buttons), 2):
        kb.row(*buttons[i : i + 2])
    kb.row(
        InlineKeyboardButton(text="✅ Включить все", callback_data=RegionCb(action="all").pack()),
        InlineKeyboardButton(text="⬜ Выключить все", callback_data=RegionCb(action="none").pack()),
    )
    back_row(kb)
    return kb.as_markup()


def format_menu(sub: Subscriber) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for value, label in (
        ("cards", "📇 Карточки — по одной на достижение, с кнопками"),
        ("list", "📋 Список — заголовки одним сообщением"),
        ("links", "🔗 Школа: ссылка — одним сообщением"),
    ):
        mark = "✅ " if sub.feed_format == value else ""
        kb.button(text=f"{mark}{label}", callback_data=FormatCb(value=value))
    kb.adjust(1)
    kb.row(
        InlineKeyboardButton(
            text=("🔕 Не присылать пустые" if sub.notify_empty else "🔔 Сообщать, если пусто"),
            callback_data=MenuCb(section="empty").pack(),
        )
    )
    back_row(kb)
    return kb.as_markup()


def status_menu() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="🔄 Обновить", callback_data=MenuCb(section="status"))
    back_row(kb)
    return kb.as_markup()


def help_menu() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    back_row(kb)
    return kb.as_markup()


def card_keyboard(
    candidate_id: int,
    url: str,
    done: bool = False,
    rejected: bool = False,
    reason: str | None = None,
    choose_reason: bool = False,
) -> InlineKeyboardMarkup:
    """Кнопки карточки. После «🙈 Не достижение» — выбор причины (она учит ВИШ AI), затем «↩️ Вернуть»."""
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text="🔗 Открыть пост", url=url))
    if rejected:
        known = BY_CODE.get(reason or "")
        if known is None or choose_reason:
            buttons = [
                InlineKeyboardButton(
                    text=("• " if r.code == reason else "") + r.button,
                    callback_data=FeedbackCb(action=f"why_{r.code}", cid=candidate_id).pack(),
                )
                for r in REASONS
            ]
            for i in range(0, len(buttons), 2):
                kb.row(*buttons[i : i + 2])
        else:
            kb.row(
                InlineKeyboardButton(
                    text=f"🙈 Причина: {known.button}",
                    callback_data=FeedbackCb(action="reject", cid=candidate_id).pack(),
                )
            )
        kb.row(
            InlineKeyboardButton(
                text="↩️ Вернуть", callback_data=FeedbackCb(action="undo", cid=candidate_id).pack()
            )
        )
    elif done:
        kb.row(InlineKeyboardButton(text="✅ Поздравили", callback_data=NoopCb().pack(), style="success"))
    else:
        kb.row(
            InlineKeyboardButton(
                text="🙈 Не достижение", callback_data=FeedbackCb(action="reject", cid=candidate_id).pack()
            ),
            InlineKeyboardButton(
                text="🎉 Поздравили",
                callback_data=FeedbackCb(action="done", cid=candidate_id).pack(),
                style="success",
            ),
        )
    return kb.as_markup()


def more_keyboard(rest: int, size: int = 5) -> InlineKeyboardMarkup | None:
    """Под выдачей по 5 или 10: «Ещё 5» / «Ещё 10», пока есть что показать."""
    if rest <= 0:
        return None
    kb = InlineKeyboardBuilder()
    section = "feed10" if size == 10 else "feed"
    kb.button(text=f"📥 Ещё {min(size, rest)}", callback_data=MenuCb(section=section))
    kb.button(text="⚙️ Меню", callback_data=MenuCb(section="main"))
    kb.adjust(2)
    return kb.as_markup()


def region_pick_menu(regions: list[RegionState]) -> InlineKeyboardMarkup:
    """Все 23 территории (города сверху) — для просмотра достижений одной из них."""
    kb = InlineKeyboardBuilder()
    cities = [r for r in regions if r.municipality_type == "city"]
    okrugs = [r for r in regions if r.municipality_type == "okrug"]
    for r in cities:
        kb.row(
            InlineKeyboardButton(
                text=f"🏙 {r.short_name}", callback_data=RegionPostsCb(m=r.municipality_id).pack()
            )
        )
    buttons = [
        InlineKeyboardButton(text=r.short_name, callback_data=RegionPostsCb(m=r.municipality_id).pack())
        for r in okrugs
    ]
    for i in range(0, len(buttons), 2):
        kb.row(*buttons[i : i + 2])
    back_row(kb)
    return kb.as_markup()


def region_posts_menu(municipality_id: str, page: int, has_more: bool) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(
            InlineKeyboardButton(
                text="◀️ Новее", callback_data=RegionPostsCb(m=municipality_id, p=page - 1).pack()
            )
        )
    if has_more:
        nav.append(
            InlineKeyboardButton(
                text="Старее ▶️", callback_data=RegionPostsCb(m=municipality_id, p=page + 1).pack()
            )
        )
    if nav:
        kb.row(*nav)
    kb.row(
        InlineKeyboardButton(text="📍 Другая территория", callback_data=RegionPostsCb().pack()),
        InlineKeyboardButton(text="⚙️ Меню", callback_data=MenuCb(section="main").pack()),
    )
    return kb.as_markup()
