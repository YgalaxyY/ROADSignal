"""Telegram text shared by the first LIVE alert and its later photo and status edits."""

import re

from traffic_parser.card_text import card_lane_note, russian_card_text
from traffic_parser.city import CITY_NAME

from .ui import display_observed_duration, display_time, event_place, field


_HINT_PREFIXES = (
    "Ориентир по общему плану — ", "Ориентир на карте — ",
    "Улицы рядом с примерной точкой — ", "Ориентир — ",
)
_COORDINATES = re.compile(r"[+-]?\d{1,3}\.\d+[,;\s]+[+-]?\d{1,3}\.\d+")


def _place_line(event: dict, has_map: bool) -> str:
    # Keep the original label and precision in the store's edit key. Only the
    # public presentation drops the radius and abbreviates the landmark.
    place = " ".join(event_place(event).split())
    approximate = (
        place.startswith(_HINT_PREFIXES)
        or place.endswith(" (приблизительно)")
        or " (© OpenStreetMap contributors)" in place
        or event.get("estimated_near_boundary")
    )
    place = place.removesuffix(" (приблизительно)").removesuffix(" (© OpenStreetMap contributors)")
    place = re.sub(r" \(радиус около \d+ м\)$", "", place)
    for prefix in _HINT_PREFIXES:
        place = place.removeprefix(prefix)
    if not place or _COORDINATES.search(place):
        return "📍 Место указано на карте" if has_map else ""
    if approximate:
        # A nearby OSM junction is a pair of landmarks, not a verified crash site.
        place = place.removeprefix("У перекрёстка ").removeprefix("перекрёсток ")
        return f"📍 Ориентир · <b>{field(place, 160)}</b>"
    return f"📍 <b>{field(place, 160)}</b>"


def live_notification(event: dict, *, has_map: bool, description_limit: int) -> str:
    removed = (event.get("event_status") or event.get("status")) == "REMOVED"
    title = f"✅ ДТП снято с карты · {CITY_NAME}" if removed else f"🚨 ДТП · {CITY_NAME}"
    sections = [f"<b>{title}</b>"]
    details = []
    if place := _place_line(event, has_map):
        details.append(place)
    if event.get("estimated_near_boundary"):
        details.append(f"Место у границы {CITY_NAME}а указано приблизительно.")
    description = russian_card_text(event.get("card") or {}).get("description")
    if lane := card_lane_note(description):
        details.append(f"🚗 {lane}")
    elif isinstance(description, str):
        # Use the same short description for text and photos, even with emoji.
        if note := field(" ".join(description.split()), min(description_limit, 220)):
            details.append(f"📝 {note}")
    if removed:
        if stamp := display_time(event.get("removed_at"), date=True, require_offset=True):
            details.append(f"🕒 Снятие замечено · {stamp}")
        if duration := display_observed_duration(event.get("first_seen_at"), event.get("last_seen_at")):
            details.append(f"⏱ Наблюдали {duration}")
    else:
        details.append("🔴 Отметка активна")
    if details:
        sections.append("\n".join(details))
    sections.append("Источник: Яндекс Карты")
    return "\n\n".join(sections)
