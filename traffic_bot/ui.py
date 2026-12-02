"""Shared Telegram presentation for ROADSignal."""

from datetime import datetime, timedelta, timezone
from html import escape

from telegram import InlineKeyboardButton, InlineKeyboardMarkup


KRASNODAR_TIME = timezone(timedelta(hours=3), "МСК")
PAGE_SIZE = 5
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
SERVICE = (
    "Сервис автоматического мониторинга дорожных происшествий Краснодара.\n\n"
    "Вы будете получать уведомления о новых ДТП с информацией о местоположении, "
    "времени и доступных подробностях происшествия."
)


def short_text(value, limit):
    if not isinstance(value, str):
        return ""
    value = value.strip()
    return value if len(value) <= limit else value[:limit - 1].rstrip() + "…"


def field(value, limit):
    return escape(short_text(value, limit), quote=False)


def display_time(value, *, date=False, require_offset=False):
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
    pattern = "%d.%m.%Y, %H:%M" if date else "%H:%M"
    return f"{moment.astimezone(KRASNODAR_TIME):{pattern}} МСК"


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


def recipient_view(action, status, monitor_available, sending):
    if status == "active":
        if not sending:
            detail = "Рассылка временно приостановлена."
        elif monitor_available:
            detail = "Уведомления будут поступать автоматически."
        else:
            detail = ""
    else:
        detail = {
            "pending": "Запрос сохранён. Мы сообщим вам, когда подписка будет активирована.",
            "disabled": "Для возобновления подписки обратитесь к администратору.",
            "declined": "Вопросы о подключении можно уточнить у администратора.",
            "unknown": "Отправьте /start, чтобы запросить подключение.",
        }[status]
    availability = "" if monitor_available else "Мониторинг временно недоступен"
    subscription = "\n".join(part for part in (
        f"<b>{SUBSCRIPTION.get(status, '⚪ Подписка не оформлена')}</b>", detail, availability,
    ) if part)
    if action == "home":
        return (
            f"<b>Добро пожаловать в ROADSignal!</b>\n\n{SERVICE}\n\n{subscription}",
            keyboard([InlineKeyboardButton("О сервисе", callback_data="user:about"),
                      InlineKeyboardButton("Статус подписки", callback_data="user:status")]),
        )
    headings = {"about": "О сервисе", "status": "Статус подписки", "approved": "Подключение к ROADSignal подтверждено"}
    body = "\n\n".join(part for part in (SERVICE, availability) if part) if action == "about" else subscription
    text = f"<b>{headings[action]}</b>\n\n{body}"
    return text, keyboard([InlineKeyboardButton("‹ Назад", callback_data="user:home")])
