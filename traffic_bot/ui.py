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
    "Новые отметки ДТП в Краснодаре по данным Яндекс Карт.\n\n"
    "В уведомлении есть улица или ориентир, точка на карте и крупный снимок места."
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


def recipient_button(label, action):
    return InlineKeyboardButton(label, callback_data=f"user:{action}")


def recipient_view(action, status, monitor_available, sending, *, monitor_starting=False):
    if status == "active":
        if not sending:
            detail = "Рассылка временно приостановлена. Ваша подписка остаётся активной."
        elif monitor_available:
            detail = "Уведомления будут поступать автоматически в этот чат."
        elif monitor_starting:
            detail = "Мониторинг запускается. Ваша подписка остаётся активной."
        else:
            detail = "Мониторинг временно недоступен. Ваша подписка остаётся активной."
    else:
        detail = {
            "pending": "Заявка передана на рассмотрение. Проверить решение можно в статусе подписки.",
            "disabled": "Уведомления в этот чат приостановлены. Возобновить подписку может администратор.",
            "declined": "Если хотите уточнить решение, обратитесь к администратору.",
            "unknown": "Отправьте /start, чтобы запросить подключение.",
        }.get(status, "Отправьте /start, чтобы запросить подключение.")
    subscription = f"<b>{SUBSCRIPTION.get(status, '⚪ Подписка не оформлена')}</b>\n{detail}"
    status_button = recipient_button("Статус подписки", "status")
    home_button = recipient_button("‹ В меню", "home")
    if action == "home":
        return (
            f"<b>ROADSignal · Краснодар</b>\n\n{SERVICE}\n\n{subscription}",
            keyboard([status_button, recipient_button("О сервисе", "about")]),
        )
    if action == "about":
        return f"<b>О сервисе</b>\n\n{SERVICE}\n\nПодписку одобряет администратор.", keyboard([home_button])
    if action == "status":
        return f"<b>Статус подписки</b>\n\n{subscription}", keyboard([home_button])
    headings = {
        "approved": "Подключение к ROADSignal подтверждено",
        "declined": "Заявка отклонена",
        "disabled": "Подписка отключена",
        "enabled": "Подписка возобновлена",
    }
    return f"<b>{headings[action]}</b>\n\n{detail}", keyboard([status_button, home_button])
