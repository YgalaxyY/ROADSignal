"""Owner-facing status for automatic recovery and incident-bound manual pauses."""

from datetime import datetime
from hashlib import sha256
from math import ceil
from time import time

from traffic_parser.city import CITY_NAME

from .map_recovery import auto_recovery_at
from .ui import KRASNODAR_TIME, back, button, field, keyboard, parse_time


VIEWS = {"city": "общий обзор", "north": "север", "south": "юг", "east": "восток",
         "west": "запад", "center": "центр", "detail": "крупный план"}
TRIGGERS = {"main_frame": "переход основной страницы", "child_frame": "переход во вложенном фрейме",
            "navigation": "переход страницы", "visible": "видимое ограничение на странице",
            "http_main": "ответ основной страницы", "http_frame": "ответ вложенного фрейма",
            "http_resource": "ответ фонового ресурса"}


def incident_id(record):
    return sha256(f"{record['observed_at']}|{record['reason']}".encode()).hexdigest()[:16]


def pause_button(record):
    if auto_recovery_at(record) is not None:
        return None
    return button("🗺 Как возобновить карту", f"map_help:{incident_id(record)}")


def pause_summary(record, *, checking=False):
    reason = field(record.get("reason"), 100) or "Ограничение источника"
    observed = parse_time(record.get("observed_at"))
    since = f" · {observed.astimezone(KRASNODAR_TIME):%d.%m %H:%M:%S} МСК" if observed else ""
    lines = [f"⏸ Пауза · {reason}{since}"]
    deadline = auto_recovery_at(record)
    if record.get("other_city"):
        if deadline is not None and not checking:
            lines.append("Жду восстановления карты другого города на этом ПК.")
        else:
            lines.append("Ограничение получено на карте другого города на этом ПК.")
    view = VIEWS.get(record.get("view"))
    trigger = TRIGGERS.get(record.get("trigger"))
    if view or trigger:
        lines.append(" · ".join(value for value in (view, trigger) if value))
    if deadline is not None and not checking:
        until = datetime.fromtimestamp(ceil(deadline), KRASNODAR_TIME)
        lines.append(f"Проверю карту автоматически не раньше {until:%d.%m %H:%M:%S} МСК.")
    return "\n".join(lines)


def pause_notice(record):
    if auto_recovery_at(record) is not None:
        return (f"<b>Сбор временно приостановлен · {CITY_NAME}</b>\n{pause_summary(record)}\n\n"
                "Когда загрузится полный свежий обзор города, снова начну отслеживать ДТП.", None)
    text = f"<b>Сбор ДТП приостановлен</b> · {CITY_NAME}\n{pause_summary(record)}\n\n"
    text += "Бот работает. Новые ДТП временно не отслеживаются. Управление в /admin."
    return text, keyboard([pause_button(record)])


def recovery_prompt(record, token):
    if auto_recovery_at(record) is not None:
        return pause_notice(record)
    lines = [pause_summary(record), ""]
    deadline = record.get("retry_not_before", 0)
    if deadline > time():
        until = datetime.fromtimestamp(deadline, KRASNODAR_TIME)
        lines.append(f"Сервис просит подождать до {until:%d.%m %H:%M:%S} МСК. "
                     "После этого откройте /admin заново.")
        return "\n".join(lines), keyboard([back()])
    lines.extend(["Проверьте в обычном Chrome на ПК с парсером, что после этой остановки "
                  f"карта {CITY_NAME}а загрузилась с включёнными дорожными событиями без ограничения.",
                  "", "Если проверка всё ещё видна, оставьте карту на паузе. "
                  "После подтверждения парсер сделает одну попытку запуска. "
                  "Сбор возобновится после полного свежего кадра города."])
    return "\n".join(lines), keyboard(
        [button("Карта загрузилась · Возобновить", f"map_confirm:{token}")],
        [button("Оставить на паузе", "home")])
