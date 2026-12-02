"""Bridge synchronous Replay notifications to the bot's asynchronous delivery."""

import asyncio
import json
import logging
from urllib.parse import urlencode

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions
from telegram.error import TelegramError

from experiments.traffic_canvas.core import CycleConfig, DetectorConfig
from experiments.traffic_canvas.monitor import DEFAULT_MANIFEST
from experiments.traffic_canvas.replay import ReplaySource
from traffic_parser.__main__ import run
from traffic_parser.sources import RecordedSource

from .storage import TelegramStore


LOG = logging.getLogger(__name__)


def enqueue_replay(store: TelegramStore) -> dict:
    replay = ReplaySource(DEFAULT_MANIFEST, speed=0)
    state_path = store.path.with_name(f"{store.path.stem}-parser.db")
    queued = 0

    def publish(record):
        nonlocal queued
        if record["kind"] == "new_event":
            event = {key: value for key, value in record.items() if key != "kind"}
            queued += store.enqueue(f"replay:{event['trfev']}", event)

    summary = run(RecordedSource(replay), DetectorConfig().detector(replay.templates()),
                  CycleConfig(len(replay.manifest["frames"])), state_path, output=publish)
    result = {key: summary[key] for key in ("cycles", "unavailable", "read_errors", "delivery_errors")}
    result.update(queued=queued, stop_reason=summary.get("stop_reason"))
    store.save_replay_summary(result)
    LOG.info("replay_finished cycles=%d queued=%d unavailable=%d read_errors=%d delivery_errors=%d stop_reason=%s",
             result["cycles"], queued, result["unavailable"], result["read_errors"],
             result["delivery_errors"], result["stop_reason"])
    return result


def notification(event: dict) -> tuple[str, InlineKeyboardMarkup | None]:
    card = event.get("card") or {}
    location = event.get("location") or {}
    address = location.get("address") or card.get("address")
    point = location.get("coordinates") or card.get("coordinates") or {}
    latitude, longitude = point.get("latitude"), point.get("longitude")
    label = None
    markup = None
    if (type(latitude) in (int, float) and type(longitude) in (int, float)
            and -90 <= latitude <= 90 and -180 <= longitude <= 180):
        label = f"{latitude:.6f}, {longitude:.6f}"
        lon_lat = f"{longitude:.6f},{latitude:.6f}"
        url = 'https://yandex.ru/maps/?' + urlencode({'ll': lon_lat, 'pt': lon_lat, 'z': 16})
        markup = InlineKeyboardMarkup([[InlineKeyboardButton("Открыть на карте", url=url)]])

    place = address[:500] if address else label
    if place and location.get("accuracy") == "approximate":
        place += " (приблизительно)"
    replay = event.get("source") == "replay"
    title = "🧪 ДЕМО — ДТП из Replay" if replay else "🧪 ДЕМО — проверка доставки"
    lines = [title, "", f"📍 {place or 'Местоположение не указано'}"]
    if shown_time := card.get("shown_time"):
        lines.append(f"🕒 Время в карточке · {shown_time[:200]}")
    if description := card.get("description"):
        lines.append(f"📝 {description[:1500]}")
    lines.extend(("", "Источник · синтетическая запись Replay" if replay else "Тестовое сообщение ROADSignal"))
    return "\n".join(lines), markup


class Delivery:
    def __init__(self, store: TelegramStore):
        self.store = store
        self.lock = asyncio.Lock()

    async def send(self, bot, include_failed=False) -> tuple[int, int]:
        sent = failed = 0
        async with self.lock:
            if not self.store.sending_enabled():
                return 0, 0
            for event_key, chat_id, payload in self.store.outstanding(include_failed):
                text, keyboard = notification(json.loads(payload))
                if not self.store.begin_attempt(event_key, chat_id):
                    continue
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
