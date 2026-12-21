"""Тексты интерфейса (HTML-разметка Telegram)."""

from __future__ import annotations

from html import escape

from radar.classify import grades
from radar.config import Settings
from radar.db.repo import Subscriber
from radar.utils.timeutil import from_iso, humanize_local

# Порядок важен: так режимы идут в меню выбора (сверху — режим по умолчанию).
MODE_LABELS = {
    "box": "📦 Коробка, без уведомлений",
    "digest": "🕐 Дайджест по расписанию",
    "instant": "⚡ Сразу, как найдём",
}
MODE_BUTTONS = {"box": "📦 Режим: коробка", "digest": "🕐 Режим: дайджест", "instant": "⚡ Режим: сразу"}
FORMAT_LABELS = {"cards": "📇 Карточки", "list": "📋 Список", "links": "🔗 Школа: ссылка"}
KIND_LABELS = {
    "olympiad": "🧠 Олимпиада",
    "competition": "🎭 Конкурс",
    "sport": "🏅 Спорт",
    "award": "🏆 Награда",
    "admission": "🎓 Поступление",
    "trip": "🚌 Поездка",
    "other": "✨ Достижение",
}


# Разделы главного меню под «Победами Абитуриента»: section кнопки → (подпись, дата запуска или "").
TOOLS: dict[str, tuple[str, str]] = {
    "t_circle": ("⭕ Кружочек", ""),
    "t_wmark": ("💧 Вотермарка", ""),
    "t_edit": ("🎬 Монтаж", "12.01.27"),
    "t_wish": ("✨ Виш AI", "01.03.27"),
    "t_photo": ("🖼 Обр. фото", "01.01.28"),
    "t_draw": ("🎨 Рисовать", "01.01.27"),
}
# Готовые разделы; остальные кнопки уже видны, но при нажатии бот только сообщает, когда раздел появится.
LIVE_TOOLS = frozenset({"t_circle", "t_wmark"})
SOON_TOOLS: dict[str, tuple[str, str]] = {k: v for k, v in TOOLS.items() if k not in LIVE_TOOLS}
# В MAX бот не может отправить настоящий кружок (в Bot API MAX нет такого вложения), поэтому там
# «Кружочек» пока заглушка со своей датой запуска; в Telegram он уже работает.
MAX_TOOL_DATES: dict[str, str] = {"t_circle": "01.01.28"}


def tool_since(section: str, platform: str = "telegram") -> str:
    if platform == "max" and section in MAX_TOOL_DATES:
        return MAX_TOOL_DATES[section]
    return TOOLS[section][1]


def is_soon(section: str, platform: str = "telegram") -> bool:
    return section in SOON_TOOLS or (platform == "max" and section in MAX_TOOL_DATES)


RADAR_LABEL = "🎓 Победы Абитуриента"


def soon_button(section: str, platform: str = "telegram") -> str:
    label, since = TOOLS[section][0], tool_since(section, platform)
    return f"{label} · с {since}" if since else label


def soon_toast(section: str, platform: str = "telegram") -> str:
    label, since = TOOLS[section][0], tool_since(section, platform)
    day, month, year = since.split(".") if since else ("", "", "")
    when = f"появится с {day}.{month}.20{year}" if since else "в разработке"
    tail = " В Telegram уже работает." if section in LIVE_TOOLS else ""
    return f"{label} — {when}. Пока раздел пустой.{tail}"


def home_text(intro: str | None = None, platform: str = "telegram") -> str:
    circle = (
        "⭕ Кружочек — пришли видео, получишь круглое видеосообщение Telegram.\n" if platform != "max" else ""
    )
    body = (
        "<b>🏠 Главное меню</b>\n\n"
        f"{RADAR_LABEL} — достижения учеников из ВК-сообществ школ: настройки, накопленное и уже "
        "отправленное.\n"
        f"{circle}"
        "💧 Вотермарка — пришли фото, поставлю знак ВИШ по стандарту команды.\n\n"
        "Остальные разделы пока в разработке, рядом с ними указана дата запуска."
    )
    return f"{intro}\n\n{body}" if intro else body


def _tz_label(tz_name: str) -> str:
    return "МСК" if tz_name == "Europe/Moscow" else tz_name


def welcome(first_name: str | None, created: bool, sub: Subscriber) -> str:
    name = escape(first_name or "коллега")
    intro = (
        f"Привет, {name}! Я <b>медиа-бот команды</b>.\n\n"
        f"Главный раздел — <b>{RADAR_LABEL}</b>. Дважды в день он просматривает ленты ВК всех школ "
        "Чувашии и отбирает посты, где ученики "
        "победили, стали призёрами, поступили, съездили на олимпиаду или вуз — чтобы факультет "
        "успел поздравить их под постом.\n\n"
    )
    if created:
        if sub.is_box:
            how = (
                "режим «коробка»: найденное копится без уведомлений, а забираете его сами кнопкой "
                "«📦 Открыть коробку», когда удобно"
            )
        elif sub.mode == "instant":
            how = "каждое достижение приходит сразу, как найдём"
        else:
            times = escape(sub.digest_times.replace(",", ", "))
            how = f"дайджест в <b>{times}</b> ({escape(_tz_label(sub.timezone))})"
        intro += f"По умолчанию: {how}; все 23 территории включены.\n\n"
    return intro + "Всё делается кнопками, ничего вводить не нужно."


def help_text(settings: Settings, communities_total: int) -> str:
    windows = escape(settings.scan_windows.replace(",", " и ").replace("-", "–"))
    scope = (
        "все найденные сообщества" if settings.monitor_scope == "all" else "только подтверждённые сообщества"
    )
    return (
        "<b>Как это работает</b>\n"
        f"• В окна {windows} ({escape(_tz_label(settings.timezone))}) бот по очереди обходит "
        f"{communities_total} сообществ школ ({scope}), чтобы нагрузка была ровной.\n"
        f"• Новые посты за последние {settings.lookback_hours} ч проверяются на «достижение ученика» "
        "(ключевые слова + модель ВИШ AI).\n"
        "• Найденное копится в «коробке» без уведомлений (по умолчанию), приходит пачкой в выбранное "
        "время или сразу — как настроите.\n\n"
        "<b>Команды</b>\n"
        "/start или /menu — главное меню\n"
        "/radar или /settings — Победы Абитуриента: настройки и кнопки\n"
        "/regions — территории\n"
        "/status — что происходит сейчас\n"
        "/digest — прислать накопленное сейчас\n"
        "/posts — следующие 5 достижений (дальше — кнопкой «Ещё 5»)\n"
        "/region — достижения одного округа или города\n"
        "/sent — уже отправленное: подборка по типу, периоду, формату и территории\n"
        "/pause и /resume — пауза и возобновление\n"
        "/tz Europe/Moscow — часовой пояс расписания\n\n"
        "<b>Кнопки внизу меню</b>\n"
        "📤 <b>Прислать накопленное</b> (в режиме «коробка» — 📦 <b>Открыть коробку</b>) — всё новое по вашим настройкам, первые 5 или своя подборка "
        "(тип, период, формат, территории, порядок и сколько за раз).\n"
        "🗂 <b>Уже отправленное</b> — та же подборка по тому, что уже приходило; на дайджесты не влияет.\n\n"
        "В каждой карточке есть кнопки «Не достижение» и «Поздравили» — так вы отмечаете обработанное, "
        "а ошибочные срабатывания больше никому не показываются. После «Не достижение» выберите причину: "
        "раз в неделю бот собирает частые причины в поправки для ВИШ AI, и похожие посты он будет пропускать."
    )


def kinds_summary(sub: Subscriber) -> str:
    off = [KIND_LABELS[k] for k in KIND_LABELS if k in sub.excluded_kinds]
    if not off:
        return "все"
    if len(off) == len(KIND_LABELS):
        return "все отключены"
    return "кроме " + ", ".join(off)


def settings_overview(sub: Subscriber, enabled_regions: int, total_regions: int) -> str:
    mode = MODE_LABELS.get(sub.mode, sub.mode)
    times = escape(sub.digest_times.replace(",", ", "))
    interval = "каждый день" if sub.interval_days == 1 else f"раз в {sub.interval_days} дн."
    nxt = humanize_local(from_iso(sub.next_digest_at), sub.timezone) if sub.mode == "digest" else "—"
    # Расписание остаётся сохранённым и в других режимах: оно снова заработает при возврате к дайджесту.
    state = "▶️ активен" if sub.is_active else "⏸ на паузе"
    return (
        f"<b>{RADAR_LABEL} · ⚙️ Настройки</b>\n\n"
        f"Состояние: {state}\n"
        f"Режим: {mode}\n"
        f"Расписание: {times} · {interval}\n"
        f"Следующий дайджест: {nxt}\n"
        f"Формат: {FORMAT_LABELS.get(sub.feed_format, sub.feed_format)}\n"
        f"Типы постов: {escape(kinds_summary(sub))}\n"
        f"Классы: {escape(grades.summary(sub.excluded_grades))}\n"
        f"Территории: {enabled_regions} из {total_regions}\n"
        f"Часовой пояс: {escape(sub.timezone)}\n"
        f"Пустые дайджесты: {'сообщать' if sub.notify_empty else 'не присылать'}"
    )


def mode_screen(sub: Subscriber) -> str:
    return (
        "<b>🔔 Режим доставки</b>\n\n"
        "📦 <b>Коробка</b> — бот ничего не присылает сам и не беспокоит уведомлениями. Найденное копится "
        "(до 7 дней), а вы открываете коробку кнопкой «📦 Открыть коробку», когда удобно.\n"
        "🕐 <b>Дайджест</b> — всё найденное приходит пачкой в назначенное время.\n"
        "⚡ <b>Сразу</b> — каждое достижение приходит отдельной карточкой, как только бот его нашёл "
        "(в часы сканирования).\n\n"
        f"Сейчас: {MODE_LABELS.get(sub.mode, sub.mode)}"
    )


def schedule_screen(sub: Subscriber) -> str:
    interval = "каждый день" if sub.interval_days == 1 else f"раз в {sub.interval_days} дн."
    nxt = humanize_local(from_iso(sub.next_digest_at), sub.timezone)
    return (
        "<b>🕐 Расписание дайджестов</b>\n\n"
        f"Время: <b>{escape(sub.digest_times.replace(',', ', '))}</b> ({escape(sub.timezone)})\n"
        f"Частота: <b>{interval}</b>\n"
        f"Следующий: {nxt}\n\n"
        "Выберите готовый вариант или задайте своё время."
    )


def regions_screen(enabled: int, total: int) -> str:
    return (
        "<b>🗺 Территории</b>\n\n"
        f"Включено: <b>{enabled} из {total}</b>. Нажмите на территорию, чтобы включить или выключить её.\n"
        "Отключённая территория не попадёт в ваши уведомления, но опрос сообществ продолжается для остальных."
    )


def ask_custom_times() -> str:
    return (
        "Введите время дайджестов через запятую, например: <code>09:30, 13:00, 21:00</code>\nОтмена — /cancel"
    )


def ask_timezone() -> str:
    return (
        "Введите часовой пояс в формате IANA, например <code>Europe/Moscow</code> или "
        "<code>Asia/Yekaterinburg</code>.\nОтмена — /cancel"
    )


def region_pick_screen() -> str:
    return "<b>📍 Достижения по территории</b>\n\nВыберите округ или город — покажу найденное там за последние дни."


def kinds_screen(sub: Subscriber) -> str:
    return (
        "<b>🏷 Типы постов</b>\n\n"
        "Отметьте, какие достижения присылать. Отключённые типы не придут ни в дайджест, ни «сразу».\n"
        "🔢 <b>Классы</b> — отдельный фильтр по классам учеников.\n\n"
        f"Сейчас: {escape(kinds_summary(sub))}\n"
        f"Классы: {escape(grades.summary(sub.excluded_grades))}"
    )


def grades_screen(sub: Subscriber) -> str:
    return (
        "<b>🔢 Классы</b>\n\n"
        "Отметьте, посты про какие классы присылать.\n"
        "• Если в посте класс не указан — он придёт всегда.\n"
        "• Если указан — придёт, когда включён хотя бы один из упомянутых классов.\n\n"
        "Бот понимает класс цифрой («9 класс», «10–11 классы», «9 «А»») и словом:\n"
        "старшеклассники и выпускники — 9–11, средняя школа и среднее звено — 5–9, "
        "младшеклассники и начальные классы — 1–4.\n"
        "Например, если включён только 9 класс, пост про старшеклассников придёт: 9 входит в 9–11.\n\n"
        f"Сейчас включены: <b>{escape(grades.summary(sub.excluded_grades))}</b>"
    )


def pending_screen(mine: int, window: str) -> str:
    if mine:
        body = f"Новых по вашим настройкам за последние {window}: <b>{mine}</b>."
    else:
        body = f"По вашим настройкам за последние {window} новых достижений нет."
    return (
        "<b>📤 Прислать накопленное</b>\n\n"
        f"{body}\n\n"
        "✅ <b>Всё по моим настройкам</b> — формат, типы и территории с главного экрана.\n"
        "📥 <b>Только 5 / 10</b> — пачкой, дальше кнопкой «Ещё».\n"
        "🎛 <b>Выбрать параметры</b> — свой тип, период, формат, территории и порядок."
    )
