"""Administrator views built from the existing monitor and delivery state."""

import logging
import sqlite3

from traffic_parser.city import CITY_NAME

from .delivery import engineering_replay_available, event_place
from .map_pause import pause_button, pause_summary
from .monitor_status import diagnostics, window_status
from .ui import (
    EVENT_TITLES, OSM_DATA_CREDIT, PAGE_SIZE, SUBSCRIPTION, admin_menu, back, button,
    display_time, field, keyboard, paging, short_text, today_utc,
)


LOG = logging.getLogger(__name__)
RECIPIENT_GROUPS = {"active": "Активные", "pending": "Заявки", "disabled": "Отключены", "declined": "Отклонены"}
SYSTEM_VIEWS = {"home", "status", "sources", "settings", "stats", "diagnostics"}


def source_can_read(phase, cycle):
    coverage = cycle.get("coverage")
    if coverage and coverage[0] < coverage[1]:
        return False
    return (phase == "running" and cycle.get("frame_available") is True and cycle.get("application_ready") is True
            and cycle.get("status") in ("events", "empty"))


def source_is_ready(phase, cycle):
    return (source_can_read(phase, cycle) and cycle.get("data_freshness") == "confirmed"
            and all(healthy for _, healthy, _ in window_status(cycle)))


def source_status(phase, cycle):
    if phase == "failed":
        return "🔴 Мониторинг остановлен из-за ошибки"
    if phase == "stopped":
        return "⚪ Наблюдение завершено"
    if phase == "off":
        return "⚪ Мониторинг не запущен"
    if phase == "starting":
        return "🟡 Запуск мониторинга"
    coverage = cycle.get("coverage")
    if coverage and coverage[0] < coverage[1]:
        return "🟡 Первый обход · ждём полный свежий кадр города"
    if not cycle.get("frame_available"):
        return "🔴 Кадр недоступен"
    if cycle.get("status") == "read_error":
        return "🔴 Карточки недоступны"
    if cycle.get("data_freshness") == "stale":
        return "🟡 Данные дорожного слоя устарели"
    if cycle.get("status") == "degraded":
        return "🟡 Кадр доступен, цикл завершён с ошибками"
    if waiting := [name for name, healthy, _ in window_status(cycle) if not healthy]:
        return "🟡 Ждём свежий полный кадр · " + ", ".join(waiting)
    if source_is_ready(phase, cycle):
        return "🟢 Чтение работает"
    return "🟡 Чтение доступно, свежесть не подтверждена"


def freshness(phase, cycle):
    if phase != "running" or not cycle.get("frame_available"):
        return "Нет подтверждения"
    if cycle.get("data_freshness") == "stale":
        return "Устарела"
    return "Подтверждена" if source_is_ready(phase, cycle) else "Не подтверждена"


def last_success(store, cycle):
    last = cycle.get("last_success_at")
    if not last:
        try:
            last = store.last_live_success()
        except sqlite3.Error as error:
            LOG.warning("parser_status_failed error=%s", type(error).__name__)
    return display_time(last, date=True)


def system_view(view, store, mode, phase, cycle, *, owner_id, owner_only, note=None, can_resume_map=False,
                delivery=None):
    sending = store.sending_enabled()
    sending_text = "Включена" if sending else "Приостановлена"
    if sending and not store.delivery_ready():
        sending_text = "Пауза перед повторной отправкой"
    source = source_status(phase, cycle)
    restriction = store.live_restriction() if view in ("home", "status", "sources", "diagnostics") else None
    if restriction:
        source = pause_summary(restriction, checking=phase == "starting")
        if phase == "starting":
            source += "\n🟡 Жду полный свежий кадр города."
    resume = pause_button(restriction) if restriction and can_resume_map and phase == "failed" else None
    if view in ("home", "status", "stats", "diagnostics"):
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
        recipients = store.recipient_counts(owner_id)
        pending = recipients.get("pending", 0)
        owner = "подключён" if store.is_active(owner_id) else "отключён"
        audience = "только владелец" if owner_only else "владелец и активные подписчики"
        lines = [
            "<b>ROADSignal Control</b> · Панель администратора" if view == "home" else "<b>Состояние системы</b>", "",
            f"Город · <b>{CITY_NAME}</b>", f"Приложение · {app}", f"Режим · <b>{mode}</b>", f"Яндекс Карты · {source}",
            f"Последний успешный цикл · {success}", "",
            f"<b>Рассылка · {sending_text}</b>", f"Аудитория · {audience}",
            f"Владелец · {owner}", f"Активных получателей · {recipients.get('active', 0)} без владельца",
            f"Заявок · {pending}   Отключено · {recipients.get('disabled', 0)}   "
            f"Отклонено · {recipients.get('declined', 0)}",
            "", f"Доставлено сегодня · {sent_today}   В очереди · {counts.get('pending', 0)}",
        ]
        if windows := window_status(cycle):
            if phase == "running" and not restriction:
                lines.append(f"Свежих полных окон · {sum(ok for _, ok, _ in windows)}/{len(windows)}")
            if view == "status":
                lines.extend(text for _, _, text in windows)
        if view == "home":
            if counts.get("failed") or counts.get("unconfirmed"):
                lines.extend((errors, no_receipt, "Подробности в разделе «Диагностика»."))
            if note:
                lines.extend(("", note))
            menu = admin_menu(sending, pending=pending, owner_only=owner_only)
            if resume:
                menu = keyboard([resume], *menu.inline_keyboard)
            return "\n".join(lines), menu
        lines.extend(("", f"Свежесть дорожных данных · {freshness(phase, cycle)}",
                      f"Доставлено всего · {counts.get('sent', 0)}",
                      errors, no_receipt))
        rows.insert(0, [button("↻ Обновить", "status"), button("👥 Подписчики", "recipients")])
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
        if windows := window_status(cycle):
            lines.extend(("", "<b>Окна · фрагменты и возраст данных</b>"))
            lines.extend(text for _, _, text in windows)
        lines.extend(diagnostics(store, delivery))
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
    if resume:
        rows.insert(0, [resume])
    if note:
        lines.extend(("", note))
    return "\n".join(lines), keyboard(*rows)


def recipients_view(store, group, page, *, owner_id, owner_only, note=None):
    counts = store.recipient_counts(owner_id)
    pages = max(1, (counts.get(group, 0) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(page, pages - 1)
    records = store.recipients(group, page * PAGE_SIZE, PAGE_SIZE, exclude_id=owner_id)
    lines = [f"<b>Подписчики · {RECIPIENT_GROUPS[group]}</b>", f"Страница {page + 1} из {pages}", ""]
    if owner_only:
        lines.append("Пилот доступен только владельцу. Управление подписками отключено.")
    elif records:
        lines.append("Нажмите на имя или ID, чтобы открыть карточку.")
    else:
        lines.append("Здесь пока никого нет. Для подачи заявки отправьте боту /start из чата подписчика.")
    if note:
        lines.extend(("", note))
    tabs = [button(f"{'✓ ' if key == group else ''}{label} · {counts.get(key, 0)}", f"recipients:{key}:0")
            for key, label in RECIPIENT_GROUPS.items()]
    rows = [tabs[:2], tabs[2:]]
    for record in records:
        name = short_text(record.display_name, 22)
        label = f"{name} · {record.chat_id}" if name else f"ID {record.chat_id}"
        rows.append([button(label, f"recipient:{record.chat_id}:{group}:{page}")])
    rows.extend(paging(f"recipients:{group}", page, page + 1 < pages))
    if not owner_only:
        rows.append([button("➕ Добавить по ID", "add")])
    return "\n".join(lines), keyboard(*rows, [back(), button("↻ Обновить", f"recipients:{group}:{page}")])


def add_recipient_view(note=None):
    lines = ["<b>Добавить подписчика</b>", "",
             "Отправьте числовой Telegram ID одним сообщением в течение 5 минут.",
             "Человек может узнать свой ID командой /id в личном чате с ботом.",
             "", "Если он уже отправил /start, откройте «Заявки» и одобрите запрос."]
    if note:
        lines.extend(("", note))
    return "\n".join(lines), keyboard([button("📥 Заявки", "recipients:pending:0"), button("Отмена", "home")])


def confirm_add_view(chat_id, token):
    text = (f"<b>Подключить подписчика?</b>\n\nTelegram ID · <code>{chat_id}</code>\n\n"
            "Проверьте номер. Для получения сообщений человек должен открыть личный чат с ботом и написать ему.")
    return text, keyboard([button("✅ Подключить", f"add_confirm:{token}")], [button("Отмена", "home")])


def recipient_view(record, *, origin=None, confirm=None, note=None, request=False, owner_only=False):
    if record is None:
        return "<b>Подписчики</b>\n\nЗапись не найдена. Обновите список.", keyboard([back("recipients")])
    status = record.status
    identifier = record.chat_id
    group, page = origin or (status, 0)
    path = f"{identifier}:{record.revision}:{group}:{page}"
    name = field(record.display_name, 100) or "Имя не указано"
    heading = (["<b>Новый запрос на подключение к ROADSignal</b>", "", f"Имя · {name}"]
               if request else [f"<b>{name}</b>", ""])
    lines = [*heading, SUBSCRIPTION[status], f"Telegram ID · <code>{identifier}</code>"]
    if requested := display_time(record.requested_at, date=True):
        lines.append(f"Время запроса · {requested}")
    rows = []
    if owner_only:
        lines.extend(("", "Пилот доступен только владельцу. Управление подписками отключено."))
    elif confirm:
        action, token = confirm
        if action == "delete":
            lines.extend(("", "<b>Удалить подписчика?</b>", "Запись и история доставок этого чата будут удалены "
                          "из базы. Уже отправленные сообщения останутся в Telegram. Для новой заявки нужен /start."))
            rows.append([button("🗑 Удалить навсегда", f"delete_confirm:{token}")])
        else:
            lines.extend(("", "Отключить подписку? Ожидающие отправки отменятся. Позже подписку можно включить."))
            rows.append([button("Подтвердить отключение", f"disable_confirm:{token}")])
        rows.append([button("Отмена", f"recipient:{identifier}:{group}:{page}")])
    else:
        if status == "pending":
            rows.append([button("✅ Одобрить", f"approve:{path}"), button("Отклонить", f"decline:{path}")])
        elif status == "active":
            rows.append([button("⏸ Отключить", f"disable:{path}")])
        else:
            rows.append([button("▶️ Включить подписку", f"enable:{path}")])
        rows.append([button("🗑 Удалить", f"delete:{path}")])
    if note:
        lines.extend(("", note))
    rows.append([back(f"recipients:{group}:{page}"), button("Главная", "home")])
    return "\n".join(lines), keyboard(*rows)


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
