"""Shared Telegram presentation for ROADSignal."""

import json
import math
import re
from datetime import datetime, timedelta, timezone
from html import escape

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from experiments.traffic_canvas.probe import Coordinates
from traffic_parser.city import CITY_NAME
from traffic_parser.geo import OVERVIEW_CITY_MARGIN_M, distance_m, vector_margin_m, verified_overview_location
from traffic_parser.osm_roads import OsmRoads


KRASNODAR_TIME = timezone(timedelta(hours=3), "МСК")
PAGE_SIZE = 5
_COORDINATES = re.compile(
    r"(?:координаты\s*:\s*)?\(?\s*[+-]?\d{1,3}\.\d+[,;\s]+[+-]?\d{1,3}\.\d+\s*\)?",
    re.IGNORECASE,
)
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


def _coordinates(point) -> dict | None:
    if not isinstance(point, dict):
        return None
    latitude, longitude = point.get("latitude"), point.get("longitude")
    if (type(latitude) in (int, float) and type(longitude) in (int, float)
            and -90 <= latitude <= 90 and -180 <= longitude <= 180):
        return point
    return None


def event_coordinates(event: dict, *, prefer_card=False) -> dict | None:
    card = event.get("card") or {}
    location = event.get("location") or {}
    if prefer_card:
        return _coordinates(card.get("coordinates")) or _coordinates(location.get("coordinates"))
    return _coordinates(location.get("coordinates") or card.get("coordinates"))


def _live_address(value) -> str:
    address = short_text(value, 300)
    if _COORDINATES.search(address):
        return _COORDINATES.sub(" ", address).strip(" \t\n,;·—-")
    return address


def event_place(event: dict) -> str:
    card = event.get("card") or {}
    location = event.get("location") or {}
    if event.get("source") == "yandex_live":
        if address := _live_address(card.get("address")):
            return address
        if address := _live_address(location.get("address")):
            return address + (" (приблизительно)" if location.get("accuracy") == "approximate" else "")
        return _live_address(event.get("place_hint"))
    address = short_text(location.get("address"), 300) or short_text(card.get("address"), 300)
    place = address
    if not address and (point := event_coordinates(event)):
        place = f"{point['latitude']:.6f}, {point['longitude']:.6f}"
        if location.get("accuracy") == "unknown":
            place += " (точность неизвестна)"
    if place and location.get("accuracy") == "approximate":
        place += " (приблизительно)"
    return place


def _vector_pin_margin(event: dict, point: dict) -> int | None:
    # History retains the better location when a later screenshot replaces
    # overview_point. Only label the same vector pin as the map button.
    signal = event.get("vector_signal")
    if (not isinstance(signal, dict) or signal.get("point") != point
            or not event.get("trfev") or event.get("origin") != "live"
            or event.get("confirmed") is not True or event.get("data_freshness") != "confirmed"):
        return None
    margin = vector_margin_m(signal.get("zoom"), point["latitude"])
    return margin if margin < OVERVIEW_CITY_MARGIN_M else None


def local_place_hint(event: dict, roads: OsmRoads, route_refs: OsmRoads | None = None) -> str | None:
    """Describe a landmark beside the projected pin without assigning the crash to that road."""
    location = event.get("location") or {}
    card = event.get("card") or {}
    if (event.get("source") != "yandex_live" or _live_address(card.get("address"))
            or _live_address(location.get("address"))):
        return None
    card_point = _coordinates(card.get("coordinates"))
    point = card_point or _coordinates(location.get("coordinates"))
    accuracy_m = None if card_point else location.get("accuracy_m")
    coarse = card_point is None and (point is None or location.get("method") == "map_overview_projection")
    if coarse:
        overview = verified_overview_location(event)
        if overview is None:
            return None
        if point is None or accuracy_m is None or accuracy_m != _vector_pin_margin(event, point):
            if point is not None and point != overview["coordinates"]:
                return None
            point = overview["coordinates"]
            accuracy_m = overview["accuracy_m"]
    if abs(point["latitude"]) == 90:
        return None
    # Match the map landmark at the location of the pin; its uncertainty belongs
    # in the label. Expanding this search to 800 m could pick a different junction.
    pin = Coordinates(point["latitude"], point["longitude"])
    place = roads.place_near(pin, 25)
    if place:
        place = place.removeprefix("Ориентир — ")
        if place.startswith("У перекрёстка "):
            place = "перекрёсток " + place.removeprefix("У перекрёстка ")
        prefix = "Ориентир по общему плану" if coarse else "Ориентир на карте"
        label = f"{prefix} — {place}"
    elif nearby := roads.place_near(pin, 100, list_landmarks=True):
        label = f"Улицы рядом с примерной точкой — {nearby}"
    elif route_refs is not None:
        # A route number can differ between map providers. Keep its source
        # visible and do not choose between competing numbers at junctions.
        route = route_refs.place_near(pin, 25, list_landmarks=True)
        if not route or "," in route:
            return None
        label = f"Ориентир — дорога {route} (по OpenStreetMap)"
    else:
        return None
    if type(accuracy_m) in (float, int) and math.isfinite(accuracy_m) and accuracy_m > 0:
        label += f" (радиус около {math.ceil(accuracy_m)} м)"
    return label


def _pin_key(point: dict) -> list:
    return [round(point["latitude"], 6), round(point["longitude"], 6)]


def retained_message_location(event: dict, previous_place_key: str | None) -> dict | None:
    """Keep the published button when a later frame lost the precise pin."""
    location = event.get("location") or {}
    card = event.get("card") or {}
    if (not previous_place_key or card.get("coordinates") or _live_address(card.get("address"))
            or _live_address(location.get("address"))
            or (location and (location.get("method") != "map_overview_projection"
                              or location.get("accuracy_m") != OVERVIEW_CITY_MARGIN_M))):
        return None
    overview = verified_overview_location(event)
    if not overview or overview["accuracy_m"] != OVERVIEW_CITY_MARGIN_M:
        return None
    signal = event.get("vector_signal")
    pin = _coordinates(signal.get("point")) if isinstance(signal, dict) else None
    if not pin:
        return None
    margin = _vector_pin_margin(event, pin)
    if margin is None:
        return None
    try:
        previous = json.loads(previous_place_key)
    except (ValueError, TypeError):
        return None
    if not isinstance(previous, list) or len(previous) != 2 or previous[1] != _pin_key(pin):
        return None
    current = overview["coordinates"]
    if distance_m((pin["latitude"], pin["longitude"]),
                  (current["latitude"], current["longitude"])) > OVERVIEW_CITY_MARGIN_M:
        return None
    return {"coordinates": pin, "method": "map_overview_projection",
            "accuracy": "approximate", "accuracy_m": margin}


def message_place_key(event: dict) -> str | None:
    """Track the place label and the map button's coordinates actually shown to this chat."""
    place = event_place(event)
    point = event_coordinates(event, prefer_card=True)
    if point is None and (overview := verified_overview_location(event)):
        point = overview["coordinates"]
    if not place and point is None:
        return None
    coordinates = _pin_key(point) if point else None
    # Null means the line is omitted. The old empty string represented a
    # generic map label, so active messages get a single in-place edit.
    return json.dumps([place or None, coordinates], ensure_ascii=False, separators=(",", ":"))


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


def admin_menu(sending, *, pending=0, owner_only=False):
    rows = [[button("👥 Подписчики", "recipients"), button(f"📥 Заявки · {pending}", "recipients:pending:0")]]
    if not owner_only:
        rows.append([button("➕ Добавить по ID", "add")])
    return keyboard(*rows,
        [button("📊 Состояние", "status"), button("🗂 Источники", "sources")],
        [button("🚨 История ДТП", "history"), button("📈 Статистика", "stats")],
        [button("⚙️ Настройки", "settings"), button("🛠 Диагностика", "diagnostics")],
        [button("⏸ Приостановить рассылку", "pause") if sending
         else button("▶️ Возобновить рассылку", "resume")],
        [button("↻ Обновить", "home")],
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
    return f"<b>{title}</b> · {CITY_NAME}\n\n{detail}\n\n{OSM_DATA_CREDIT}", None
