"""Run offline scenarios and deliver Telegram notifications."""

import asyncio
import json
import logging
from urllib.parse import urlencode, urlsplit

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions
from telegram.error import TelegramError

from experiments.traffic_canvas.core import CycleConfig, DetectorConfig
from experiments.traffic_canvas.coverage import Bounds
from experiments.traffic_canvas.monitor import DEFAULT_MANIFEST
from experiments.traffic_canvas.probe import trfev_from_url
from experiments.traffic_canvas.replay import ReplaySource
from traffic_parser.__main__ import run
from traffic_parser.live_profile import HOST, ROUTES
from traffic_parser.sources import RecordedSource

from .storage import TelegramStore


LOG = logging.getLogger(__name__)
CLIENT_DEMO_POINTS = (
    ("krasnaya", "Краснодар, район Красной улицы, 122", 45.0349, 38.9752),
    ("vostochno-kruglikovskaya", "Краснодар, район Восточно-Кругликовской улицы, 18", 45.0468, 39.0274),
)


def run_engineering_replay(store: TelegramStore) -> dict:
    replay = ReplaySource(DEFAULT_MANIFEST, speed=0)
    state_path = store.path.with_name(f"{store.path.stem}-parser.db")
    summary = run(RecordedSource(replay), DetectorConfig().detector(replay.templates()),
                  CycleConfig(len(replay.manifest["frames"])), state_path, output=lambda _: None)
    result = {key: summary[key] for key in ("cycles", "new", "duplicates", "unavailable", "read_errors")}
    result["stop_reason"] = summary.get("stop_reason")
    store.save_replay_summary(result)
    LOG.info("engineering_replay_finished cycles=%d new=%d duplicates=%d unavailable=%d read_errors=%d stop_reason=%s",
             result["cycles"], result["new"], result["duplicates"], result["unavailable"],
             result["read_errors"], result["stop_reason"])
    return result


def enqueue_client_demo(store: TelegramStore) -> int:
    queued = 0
    for identifier, address, latitude, longitude in CLIENT_DEMO_POINTS:
        queued += store.enqueue(f"demo:{identifier}", {
            "source": "client_demo",
            "origin": "synthetic",
            "location": {"address": address, "accuracy": "approximate",
                         "coordinates": {"latitude": latitude, "longitude": longitude}},
        })
    return queued


def event_coordinates(event: dict) -> dict | None:
    location = event.get("location") or {}
    card = event.get("card") or {}
    point = location.get("coordinates") or card.get("coordinates") or {}
    latitude, longitude = point.get("latitude"), point.get("longitude")
    if (type(latitude) in (int, float) and type(longitude) in (int, float)
            and -90 <= latitude <= 90 and -180 <= longitude <= 180):
        return point
    return None


def live_event_url(event: dict) -> str | None:
    url = event.get("event_url")
    identifier = event.get("trfev")
    if not identifier or not isinstance(url, str):
        return None
    try:
        parts = urlsplit(url)
        if (parts.scheme == "https" and parts.netloc == HOST and parts.path.rstrip("/") in ROUTES
                and trfev_from_url(url) == identifier):
            return url
    except ValueError:
        return None
    return None


def notification(event: dict) -> tuple[str, InlineKeyboardMarkup | None]:
    card = event.get("card") or {}
    location = event.get("location") or {}
    address = location.get("address") or card.get("address")
    label = None
    source = event.get("source")
    url = live_event_url(event) if source == "yandex_live" else None
    if point := event_coordinates(event):
        latitude, longitude = point["latitude"], point["longitude"]
        label = f"{latitude:.6f}, {longitude:.6f}"
        lon_lat = f"{longitude:.6f},{latitude:.6f}"
        if url is None:
            url = 'https://yandex.ru/maps/?' + urlencode({'ll': lon_lat, 'pt': lon_lat, 'z': 16})
    markup = InlineKeyboardMarkup([[InlineKeyboardButton("Открыть на карте", url=url)]]) if url else None

    place = address[:500] if address else label
    if place and location.get("accuracy") == "approximate":
        place += " (приблизительно)"
    if source == "client_demo":
        title, footer = "🧪 ДЕМО — пример уведомления о ДТП", "Вымышленный сценарий ROADSignal"
    elif source == "yandex_live":
        title, footer = "🚨 Отметка ДТП", "Источник · Яндекс Карты"
    else:
        title, footer = "🧪 ДЕМО — проверка доставки", "Тестовое сообщение ROADSignal"
    lines = [title, "", f"📍 {place or 'Местоположение не указано'}"]
    if shown_time := card.get("shown_time"):
        lines.append(f"🕒 Время в карточке · {shown_time[:200]}")
    if source == "yandex_live" and (first_seen := event.get("first_seen_at")):
        lines.append(f"Впервые обнаружено · {first_seen.replace('T', ' ', 1)}")
    if description := card.get("description"):
        lines.append(f"📝 {description[:1500]}")
    lines.extend(("", footer))
    return "\n".join(lines), markup


class Delivery:
    def __init__(self, store: TelegramStore, live_bounds: Bounds | None = None, *, live_enabled=True):
        self.store = store
        self.live_bounds = live_bounds
        self.live_enabled = live_enabled
        self.lock = asyncio.Lock()

    def rejection_reason(self, event_key: str, event: dict) -> str | None:
        source = event.get("source")
        if event_key.startswith("replay:") or source == "replay":
            return "engineering_replay"
        if source == "client_demo" and event_key.startswith("demo:"):
            return None
        if source is None and event_key.startswith("test:"):
            return None
        if source != "yandex_live" or event.get("origin") != "live" or event.get("confirmed") is not True:
            return "unsupported_source"
        if self.live_bounds is None:
            return "live_bounds_missing"
        point = event_coordinates(event)
        if point is None:
            return "live_coordinates_missing"
        return None if self.live_bounds.contains(point) else "outside_live_bounds"

    async def send(self, bot, include_failed=False) -> tuple[int, int]:
        sent = failed = 0
        async with self.lock:
            if not self.store.sending_enabled():
                return 0, 0
            for event_key, chat_id, payload in self.store.outstanding(include_failed):
                event = json.loads(payload)
                if event.get("source") == "yandex_live" and not self.live_enabled:
                    continue
                if reason := self.rejection_reason(event_key, event):
                    self.store.finish_attempt(event_key, chat_id, reason, cancelled=True)
                    LOG.info("telegram_delivery_cancelled reason=%s", reason)
                    continue
                if not self.store.begin_attempt(event_key, chat_id):
                    continue
                text, keyboard = notification(event)
                try:
                    await bot.send_message(
                        chat_id=chat_id, text=text, reply_markup=keyboard,
                        link_preview_options=LinkPreviewOptions(is_disabled=True),
                    )
                except TelegramError as error:
                    kind = type(error).__name__
                    self.store.finish_attempt(event_key, chat_id, kind)
                    LOG.warning("telegram_delivery_failed error=%s", kind)
                    failed += 1
                else:
                    self.store.finish_attempt(event_key, chat_id, None)
                    sent += 1
        return sent, failed
