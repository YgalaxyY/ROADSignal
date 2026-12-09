"""Shared Telegram presentation for ROADSignal."""

from datetime import datetime, timedelta, timezone
from html import escape

from telegram import InlineKeyboardButton, InlineKeyboardMarkup


KRASNODAR_TIME = timezone(timedelta(hours=3), "МСК")
PAGE_SIZE = 5
OSM_DATA_CREDIT = 'Улицы и граница города · <a href="https://www.openstreetmap.org/copyright">© OpenStreetMap</a>'
SUBSCRIPTION = {
    "active": "🟢 Подписка активна",
    "pending": "🟡 Ожидает подключения",
    "disabled": "⚪ Подписка отключена",
    "declined": "🔴 Запрос отклонён",
}
EVENT_TITLES = {
    "new": "🚨 Новое ДТП",
    "ACTIVE": "🔴 Активная отметка ДТП",
    "REMOVED": "🟢 Отметка снята с карты",
}


def short_text(value, limit):
    if not isinstance(value, str):
        return ""
    value = value.strip()
    return value if len(value) <= limit else value[:limit - 1].rstrip() + "…"


def field(value, limit):
    return escape(short_text(value, limit), quote=False)


def parse_time(value, *, require_offset=False):
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    if moment.tzinfo is None:
        if require_offset:
            return None
        # Older SQLite history stores CURRENT_TIMESTAMP without a UTC offset.
        moment = moment.replace(tzinfo=timezone.utc)
    return moment


def display_time(value, *, date=False, require_offset=False):
    moment = parse_time(value, require_offset=require_offset)
    if moment is None:
        return None
    pattern = "%d.%m.%Y, %H:%M" if date else "%H:%M"
    return f"{moment.astimezone(KRASNODAR_TIME):{pattern}} МСК"


def display_observed_duration(first_seen_at, last_seen_at):
    first_seen = parse_time(first_seen_at, require_offset=True)
    last_seen = parse_time(last_seen_at, require_offset=True)
    if first_seen is None or last_seen is None or last_seen <= first_seen:
        return None
    minutes = (last_seen - first_seen) // timedelta(minutes=1)
    if minutes == 0:
        return "менее минуты"
    days, minutes = divmod(minutes, 24 * 60)
    hours, minutes = divmod(minutes, 60)
    return " ".join(f"{count} {unit}" for count, unit in ((days, "д"), (hours, "ч"), (minutes, "мин")) if count)


def today_utc():
    beginning = datetime.now(KRASNODAR_TIME).replace(hour=0, minute=0, second=0, microsecond=0)
    end = beginning + timedelta(days=1)
    return beginning.astimezone(timezone.utc).isoformat(), end.astimezone(timezone.utc).isoformat()


def button(label, action):
    return InlineKeyboardButton(label, callback_data=f"admin:{action}")


def keyboard(*rows):
    return InlineKeyboardMarkup(rows)


def back(action="home"):
    return button("‹ Назад", action)


def paging(action, page, more):
    buttons = []
    if page:
        buttons.append(button("‹ Предыдущая", f"{action}:{page - 1}"))
    if more:
        buttons.append(button("Следующая ›", f"{action}:{page + 1}"))
    return [buttons] if buttons else []


def admin_menu(sending):
    return keyboard(
        [button("📊 Состояние системы", "status")],
        [button("👥 Получатели", "recipients"), button("🗂 Источники", "sources")],
        [button("🚨 История ДТП", "history"), button("📈 Статистика", "stats")],
        [button("⚙️ Настройки", "settings"), button("🛠 Диагностика", "diagnostics")],
        [button("⏸ Приостановить рассылку", "pause") if sending
         else button("▶️ Возобновить рассылку", "resume")],
    )


def recipient_view(status, monitor_available, sending, *, monitor_starting=False, no_active_marks=False):
    if status == "active":
        title = "Подписка активна"
        if not sending:
            detail = "Рассылка временно приостановлена."
        elif no_active_marks:
            detail = "Сейчас монитор не видит отметок ДТП. Новые подтверждённые отметки появятся здесь."
        elif monitor_available:
            detail = "Подтверждённые ДТП будут появляться в этом чате."
        elif monitor_starting:
            detail = "Мониторинг запускается. Действующие отметки появятся после сверки карты."
        else:
            detail = "Получение данных с карты на паузе. Действующие отметки появятся после возобновления и сверки."
    else:
        title, detail = {
            "pending": ("Заявка отправлена", "Администратор рассмотрит её. Решение появится здесь."),
            "disabled": ("Подписка отключена", "Возобновить её может администратор."),
            "declined": ("Заявка отклонена", "Уточнить решение можно у администратора."),
        }.get(status, ("Подключение к ROADSignal", "Отправьте /start, чтобы подать заявку."))
    return f"<b>{title}</b>\n\n{detail}\n\n{OSM_DATA_CREDIT}", None
