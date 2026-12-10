"""Administrator views built from the existing monitor and delivery state."""

import logging
import sqlite3

from .delivery import engineering_replay_available, event_place
from .ui import (
    EVENT_TITLES, OSM_DATA_CREDIT, PAGE_SIZE, SUBSCRIPTION, admin_menu, back, button,
    display_time, field, keyboard, paging, short_text, today_utc,
)


LOG = logging.getLogger(__name__)
RECIPIENT_GROUPS = {"active": "Активные", "pending": "Запросы", "disabled": "Отключённые"}
SYSTEM_VIEWS = {"home", "status", "sources", "settings", "stats", "diagnostics"}


def source_can_read(phase, cycle):
    return (phase == "running" and cycle.get("frame_available") is True and cycle.get("application_ready") is True
            and cycle.get("status") in ("events", "empty"))


def source_is_ready(phase, cycle):
    return source_can_read(phase, cycle) and cycle.get("data_freshness") == "confirmed"


def source_status(phase, cycle):
    if phase == "failed":
        return "🔴 Мониторинг остановлен из-за ошибки"
    if phase == "stopped":
        return "⚪ Наблюдение завершено"
    if phase == "off":
        return "⚪ Мониторинг не запущен"
    if phase == "starting":
        return "🟡 Запуск мониторинга"
    if not cycle.get("frame_available"):
        return "🔴 Кадр недоступен"
    if cycle.get("status") == "read_error":
        return "🔴 Карточки недоступны"
    if cycle.get("data_freshness") == "stale":
        return "🟡 Данные дорожного слоя устарели"
    if cycle.get("status") == "degraded":
        return "🟡 Кадр доступен, цикл завершён с ошибками"
    if source_is_ready(phase, cycle):
        return "🟢 Чтение работает"
    return "🟡 Чтение доступно, свежесть не подтверждена"


def freshness(phase, cycle):
    if phase != "running" or not cycle.get("frame_available"):
        return "Нет подтверждения"
    if cycle.get("data_freshness") == "stale":
        return "Устарела"
    return "Подтверждена" if cycle.get("data_freshness") == "confirmed" else "Не подтверждена"


def last_success(store, cycle):
    last = cycle.get("last_success_at")
    if not last:
        try:
            last = store.last_live_success()
        except sqlite3.Error as error:
            LOG.warning("parser_status_failed error=%s", type(error).__name__)
    return display_time(last, date=True)


def system_view(view, store, mode, phase, cycle, *, note=None):
    sending = store.sending_enabled()
    sending_text = "Включена" if sending else "Приостановлена"
    source = source_status(phase, cycle)
    restriction = store.live_restriction() if view in ("home", "status", "sources", "diagnostics") else None
    if restriction:
        reason = field(restriction.get("reason"), 100) or "Ограничение источника"
        since = display_time(restriction.get("observed_at"), date=True)
        source = f"⏸ Пауза · {reason}" + (f" · {since}" if since else "")
    if view in ("status", "stats", "diagnostics"):
        counts = store.counts(separate_unconfirmed=True)
        errors = f"Подтверждённых ошибок доставки · {counts.get('failed', 0)}"
        no_receipt = f"Без квитанции Telegram · {counts.get('unconfirmed', 0)}"
    success = last_success(store, cycle) or "Нет данных"
    rows = [[back()]]
    if view in ("home", "status"):
        sent_today, _ = store.sent_dates(*today_utc())
        if restriction:
            app = "🟡 Бот работает, чтение карты на паузе"
        elif phase == "failed":
            app = "🔴 Ошибка мониторинга"
        elif mode == "OFFLINE":
            app = "⚪ Наблюдение не запущено"
        elif source_is_ready(phase, cycle):
            app = "🟢 Работает"
        else:
            app = "🟡 Ограниченная работоспособность"
        lines = [
            "<b>ROADSignal Control</b>" if view == "home" else "<b>Состояние системы</b>", "",
            f"Приложение · {app}", f"Режим · <b>{mode}</b>", f"Яндекс Карты · {source}",
            f"Рассылка · {sending_text}", f"Активных получателей · {store.active_count()}",
            f"Уведомлений за сегодня · {sent_today}", f"Последний успешный цикл · {success}",
        ]
        if view == "home":
            if note:
                lines.extend(("", note))
            return "\n".join(lines), admin_menu(sending)
        lines.extend(("", f"Свежесть дорожных данных · {freshness(phase, cycle)}",
                      f"В очереди · {counts.get('pending', 0)}", f"Доставлено всего · {counts.get('sent', 0)}",
                      errors, no_receipt))
        if "confirmed" in cycle:
            lines.append(f"ДТП в последнем наблюдении · {cycle['confirmed']}")
    elif view == "sources":
        lines = ["<b>Источники</b>", "", "<b>Яндекс Карты</b>", "Тип · Дорожные события",
                 f"Состояние · {source}", f"Свежесть · {freshness(phase, cycle)}",
                 f"Последний успешный цикл · {success}", "",
                 OSM_DATA_CREDIT, "",
                 "Telegram-каналы · Не подключены", "Региональные новости · Не подключены"]
    elif view == "settings":
        lines = ["<b>Настройки</b>", "", f"Рассылка · {sending_text}",
                 "Во время паузы новые уведомления сохраняются в очереди."]
        toggle = button("⏸ Приостановить рассылку", "pause") if sending else button("▶️ Возобновить рассылку", "resume")
        rows.insert(0, [toggle])
    elif view == "stats":
        sent_today, undated = store.sent_dates(*today_utc())
        lines = ["<b>Статистика доставки</b>", "", f"Доставлено сегодня · {sent_today}",
                 f"Доставлено всего · {counts.get('sent', 0)}", f"В очереди · {counts.get('pending', 0)}",
                 errors, no_receipt, f"Отменено · {counts.get('cancelled', 0)}"]
        if undated:
            lines.append(f"Прежних отправок без даты · {undated}")
    elif view == "diagnostics":
        ready = cycle.get("application_ready")
        app_ready = "Да" if ready else "Нет" if ready is False else "Нет данных"
        lines = ["<b>Диагностика</b>", "", f"Яндекс Карты · {source}", f"Готовность страницы · {app_ready}",
                 f"Свежесть дорожных данных · {freshness(phase, cycle)}",
                 f"Последний успешный цикл · {success}"]
        if "read_errors" in cycle:
            lines.append(f"Карточек с ошибкой в последнем цикле · {cycle['read_errors']}")
        if duration := cycle.get("ms", {}).get("total"):
            lines.append(f"Длительность последнего цикла · {duration} мс")
        lines.extend(("", errors, no_receipt))
        if counts.get("unconfirmed"):
            lines.append("Сверьте сообщения в указанных чатах. Telegram мог уже принять отправку, повтор заблокирован.")
            for key, chat_id, shown_time in store.unconfirmed_deliveries():
                lines.append(f"<code>{chat_id}</code> · {field(shown_time, 64) or 'Время не указано'} · "
                             f"<code>{field(key, 85)}</code>")
        if replay := store.last_replay():
            lines.extend(("", f"Последний Replay · кадров {replay['cycles']}, недоступно {replay['unavailable']}",
                          f"Карточек с ошибкой · {replay['read_errors']}"))
        if sending and not restriction and counts.get("failed"):
            rows.insert(0, [button("Повторить неудавшиеся доставки", "retry")])
        if engineering_replay_available():
            rows.insert(0, [button("Инженерный Replay", "diagnostic_replay")])
        rows.insert(0, [button("🧪 Проверить доставку в моём чате", "diagnostic_test")])
    if note:
        lines.extend(("", note))
    return "\n".join(lines), keyboard(*rows)


def recipients_view(store, group, page):
    recipients = store.recipients(group, page * PAGE_SIZE, PAGE_SIZE + 1)
    title = f"<b>Получатели</b> · {RECIPIENT_GROUPS[group]}"
    lines = [title, "", "Выберите получателя." if recipients else "В этом списке пока никого нет."]
    rows = [[button(label, f"recipients:{key}:0") for key, label in RECIPIENT_GROUPS.items()]]
    for record in recipients[:PAGE_SIZE]:
        name = short_text(record.display_name, 32) or f"ID {record.chat_id}"
        rows.append([button(name, f"recipient:{record.chat_id}")])
    rows.extend(paging(f"recipients:{group}", page, len(recipients) > PAGE_SIZE))
    return "\n".join(lines), keyboard(*rows, [back()])


def recipient_view(record, *, confirm=False, note=None, request=False):
    if record is None:
        return "<b>Получатели</b>\n\nЗапись не найдена.", keyboard([back("recipients")])
    status = record.status
    identifier = record.chat_id
    name = field(record.display_name, 100) or "Имя не указано"
    heading = (["<b>Новый запрос на подключение к ROADSignal</b>", "", f"Имя · {name}"]
               if request else [f"<b>{name}</b>", ""])
    lines = [*heading, SUBSCRIPTION[status], f"Telegram ID · <code>{identifier}</code>"]
    if requested := display_time(record.requested_at, date=True):
        lines.append(f"Время запроса · {requested}")
    rows = []
    if status == "pending":
        rows.append([button("✅ Одобрить", f"approve:{identifier}"), button("❌ Отклонить", f"decline:{identifier}")])
    elif status == "active" and confirm:
        lines.extend(("", "Отключить получателя? Его ожидающие отправки будут отменены."))
        rows.append([button("Подтвердить отключение", f"disable_confirm:{identifier}")])
    elif status == "active":
        rows.append([button("Отключить", f"disable:{identifier}")])
    elif status == "disabled":
        rows.append([button("Включить подписку", f"enable:{identifier}")])
    if note:
        lines.extend(("", note))
    group = status if status in RECIPIENT_GROUPS else "pending"
    previous = f"recipient:{identifier}" if confirm and status == "active" else f"recipients:{group}:0"
    return "\n".join(lines), keyboard(*rows, [back(previous)])


def history_view(store, period, page, fresh_cycle):
    try:
        day = today_utc() if period == "today" else None
        events = store.incidents(page * PAGE_SIZE, PAGE_SIZE + 1, day)
    except sqlite3.Error as error:
        LOG.warning("parser_history_failed error=%s", type(error).__name__)
        events = None
    heading = "ДТП за сегодня" if period == "today" else "Последние обнаруженные ДТП"
    lines = [f"<b>{heading}</b>", "Источник · Яндекс Карты"]
    rows = [[button("За сегодня", "history:today:0"), button("Последние", "history:recent:0")]]
    if events is None:
        lines.extend(("", "История LIVE пока недоступна."))
    elif not events:
        lines.extend(("", "За выбранный период записей нет."))
    else:
        for event in events[:PAGE_SIZE]:
            status = event["status"]
            active_now = (fresh_cycle is not None and fresh_cycle == event.get("observed_at")
                          and event.get("data_freshness") == "confirmed")
            label = EVENT_TITLES[status] if status == "REMOVED" or (status == "ACTIVE" and active_now) else "ДТП"
            place = field(event_place(event), 160) or "Местоположение не указано"
            lines.extend(("", f"<b>{label}</b>", place))
            if seen := display_time(event["first_seen_at"], date=True):
                lines.append(f"Обнаружено · {seen}")
            if seen := display_time(event["last_seen_at"], date=True):
                lines.append(f"Последнее наблюдение · {seen}")
        rows.extend(paging(f"history:{period}", page, len(events) > PAGE_SIZE))
    return "\n".join(lines), keyboard(*rows, [back()])
