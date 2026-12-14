"""Run offline scenarios and deliver Telegram notifications."""

import asyncio
import json
import logging
import math
import re
from collections import deque
from datetime import datetime, timedelta, timezone
from html import unescape
from urllib.parse import parse_qsl, urlencode, urlsplit

import httpx
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputFile, InputMediaPhoto, LinkPreviewOptions
from telegram.constants import ParseMode
from telegram.error import BadRequest, ChatMigrated, Conflict, Forbidden, InvalidToken, RetryAfter, TelegramError, TimedOut

from experiments.traffic_canvas.coverage import Bounds
from experiments.traffic_canvas.probe import trfev_from_url
from traffic_parser.card_text import MONTHS_RU, russian_time_label
from traffic_parser.city import CITY_SLUG
from traffic_parser.city_boundary import CityBoundary
from traffic_parser.geo import PAIRED_DETAIL_MARGIN_M, detail_pair_points, verified_overview_location
from traffic_parser.live_profile import is_city_traffic_page
from traffic_parser.sources import DEFAULT_REPLAY_MANIFEST

from .alerts import live_notification
from .storage import TelegramStore, is_live_alert, is_publication_alert
from .ui import (KRASNODAR_TIME, display_time, event_coordinates,
                 event_place, field, message_place_key, parse_time, short_text)


LOG = logging.getLogger(__name__)
MAP_PREVIEW_CAPTION_LIMIT = 1024
CITY_BOUNDARY_MARGIN_M = 30
# At this geometry 40 LIVE pairs differed by at most 300 m from the centered view.
Z11_OVERVIEW_MARGIN_M = 600


def engineering_replay_available() -> bool:
    return DEFAULT_REPLAY_MANIFEST.is_file()


def run_engineering_replay(store: TelegramStore) -> dict:
    from experiments.traffic_canvas.core import CycleConfig, DetectorConfig
    from experiments.traffic_canvas.replay import ReplaySource
    from traffic_parser.__main__ import run
    from traffic_parser.sources import RecordedSource

    replay = ReplaySource(DEFAULT_REPLAY_MANIFEST, speed=0)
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


def alert_overview_location(event: dict) -> dict | None:
    location = verified_overview_location(event)
    if location is None:
        return None
    observation = event.get("map_observation") or {}
    box = observation.get("capture_box_css") or {}
    if (observation.get("vector") is not True and observation.get("zoom") == 11
            and (box.get("width"), box.get("height")) == (860, 720)):
        location["accuracy_m"] = Z11_OVERVIEW_MARGIN_M
    return location


def live_event_url(event: dict) -> str | None:
    url = event.get("event_url")
    identifier = event.get("trfev")
    if not identifier or not isinstance(url, str) or any(char.isspace() for char in url):
        return None
    try:
        if is_city_traffic_page(urlsplit(url)) and trfev_from_url(url) == identifier:
            return url
    except ValueError:
        return None
    return None


def notification_map_url(event: dict) -> str | None:
    status = event.get("event_status") or event.get("status")
    public_url = live_event_url(event) if event.get("source") == "yandex_live" else None
    event_url = public_url if status != "REMOVED" else None
    point = event_coordinates(event, prefer_card=True)
    coarse = (event.get("location") or {}).get("method") == "map_overview_projection"
    zoom = 15 if coarse and point != (event.get("card") or {}).get("coordinates") else 17
    if point is None:
        overview = verified_overview_location(event) if public_url else None
        if overview is None:
            return event_url
        point = overview["coordinates"]
        zoom = 15
    lon_lat = f"{point['longitude']:.6f},{point['latitude']:.6f}"
    if event_url:
        url = urlsplit(event_url)
        query = [(key, value) for key, value in parse_qsl(url.query) if key not in {"ll", "z"}]
        query.extend([("ll", lon_lat), ("z", str(zoom))])
        return url._replace(query=urlencode(query)).geturl()
    return "https://yandex.ru/maps/?" + urlencode({"ll": lon_lat, "pt": lon_lat, "z": zoom})


def notification(event: dict, *, description_limit: int = 1200) -> tuple[str, InlineKeyboardMarkup | None]:
    card = event.get("card") or {}
    source = event.get("source")
    if is_publication_alert(event.get("publication_key", ""), event):
        stamp = display_time(event.get("published_at"), require_offset=True)
        lines = ["<b>🚨 Сообщение о ДТП</b>", f"📍 <b>{field(event_place(event), 340)}</b>"]
        if stamp:
            lines.append(f"🕒 Время публикации: {stamp}")
        lines.append(f"Источник: {field(event['source_name'], 160)}")
        return "\n\n".join(lines), InlineKeyboardMarkup([[InlineKeyboardButton(
            "Открыть публикацию", url=event["event_url"],
        )]])
    url = notification_map_url(event)
    markup = InlineKeyboardMarkup([[InlineKeyboardButton("Открыть в Яндекс Картах", url=url)]]) if url else None

    if source == "yandex_live":
        return live_notification(event, description_limit=description_limit), markup
    sections = ["<b>🧪 Проверка доставки</b>"]
    if place := field(event_place(event), 340):
        sections.append(f"📍 <b>{place}</b>")
    lines = []
    shown_time = card.get("shown_time")
    if card_time := display_time(shown_time, require_offset=True) or field(shown_time, 120):
        lines.append(f"🕒 Время в карточке: {card_time}")
    if description := field(card.get("description"), description_limit):
        lines.append(f"📝 {description}")
    if lines:
        sections.append("\n".join(lines))
    sections.append("Тестовое сообщение ROADSignal.")
    return "\n\n".join(sections), markup


def photo_caption(event: dict) -> tuple[str, InlineKeyboardMarkup | None] | None:
    caption, keyboard = notification(event, description_limit=320)
    # The formatter generates only bold markup and escapes all dynamic text.
    plain = unescape(caption.replace("<b>", "").replace("</b>", ""))
    if len(plain.encode("utf-16-le")) // 2 <= MAP_PREVIEW_CAPTION_LIMIT:
        return caption, keyboard
    return None


def displayed_card_minute(value, observed_at):
    """Resolve the displayed minute against the date when the browser read the card."""
    if not isinstance(value, str) or observed_at is None:
        return None
    observed = observed_at.astimezone(KRASNODAR_TIME)
    minute = parse_time(value, require_offset=True)
    try:
        if minute is not None:
            minute = minute.astimezone(KRASNODAR_TIME).replace(second=0, microsecond=0)
        else:
            label = russian_time_label(value).strip().casefold()
            match = re.fullmatch(r"(.+),\s*([0-9]{1,2}):([0-5][0-9])", label)
            if match is None:
                return None
            day_label, hour, minute_text = match.groups()
            if day_label in ("сегодня", "вчера"):
                day = observed.date() - timedelta(days=int(day_label == "вчера"))
                year, month, day_number = day.year, day.month, day.day
            else:
                date_match = re.fullmatch(r"([0-9]{1,2})\s+([а-я]+)(?:\s+([0-9]{4}))?", day_label)
                if date_match is None:
                    return None
                day_text, month_text, explicit_year = date_match.groups()
                day_number, month = int(day_text), MONTHS_RU.index(month_text) + 1
                year = int(explicit_year) if explicit_year else observed.year
                if not explicit_year and observed.month == 1 and month == 12:
                    year -= 1
            minute = datetime(year, month, day_number, int(hour), int(minute_text), tzinfo=KRASNODAR_TIME)
    except (ValueError, OverflowError):
        return None
    return minute if minute <= observed else None


def telegram_message_time(value):
    if isinstance(value, datetime) and value.utcoffset() is not None:
        return value.astimezone(timezone.utc).replace(microsecond=0)
    return None


def event_card_minute(event):
    # A card may be read after midnight from an overview captured the evening before.
    observed = (parse_time(event.get("card_time_read_at"))
                or parse_time(event.get("processed_at"), require_offset=True)
                or parse_time(event.get("confirmed_at"), require_offset=True)
                or parse_time(event.get("observed_at"), require_offset=True))
    return displayed_card_minute((event.get("card") or {}).get("shown_time"), observed)


def first_delivery_timing(event, received_at, telegram_date):
    """Bound the delay using the precision of the card (minute) and Telegram Message.date (second)."""
    card_minute = event_card_minute(event)
    candidate = parse_time(event.get("first_candidate_at"), require_offset=True)
    candidate_seconds = None
    if candidate is not None and candidate <= received_at:
        candidate_seconds = round((received_at - candidate).total_seconds(), 3)
    endpoint = telegram_date or received_at
    lower = upper = None
    verdicts = dict.fromkeys((30, 60), "unknown")
    if card_minute is not None and endpoint >= card_minute:
        seconds = (endpoint - card_minute).total_seconds()
        # The card represents [minute, minute + 60s). Telegram timestamps are whole Unix seconds.
        earliest = seconds - 60
        latest = seconds + (1 if telegram_date is not None else 0)
        lower, upper = max(0, math.floor(earliest)), math.ceil(latest)
        for limit in verdicts:
            if latest <= limit:
                verdicts[limit] = "within"
            elif earliest >= limit:
                verdicts[limit] = "over"
            else:
                verdicts[limit] = "indeterminate"
    return {"card_minute": card_minute.isoformat() if card_minute else None,
            "telegram_message_at": telegram_date.isoformat() if telegram_date else None,
            "api_response_received_at": received_at.isoformat(), "candidate_to_response_s": candidate_seconds,
            "endpoint": "telegram_message_date" if telegram_date is not None else "api_response_received",
            "card_delay_min_s": lower, "card_delay_max_s": upper,
            "card_delay_60s": verdicts[60], "card_delay_30s": verdicts[30]}


async def send_map_preview(bot, chat_id, map_preview, content):
    caption, keyboard = content
    return await bot.send_photo(
        chat_id=chat_id, photo=InputFile(map_preview, filename="road-incident.jpg"),
        caption=caption, reply_markup=keyboard, parse_mode=ParseMode.HTML, protect_content=True,
    )


async def send_notification(bot, chat_id, event, *, map_preview: bytes | None = None):
    if map_preview is not None and (content := photo_caption(event)) is not None:
        try:
            return await send_map_preview(bot, chat_id, map_preview, content)
        except BadRequest:
            LOG.info("map_preview_rejected sending_text=true")
    text, keyboard = notification(event)
    return await bot.send_message(
        chat_id=chat_id, text=text, reply_markup=keyboard, parse_mode=ParseMode.HTML,
        link_preview_options=LinkPreviewOptions(is_disabled=True), protect_content=True,
        connect_timeout=2, pool_timeout=2,
    )


def flood_wait_seconds(error: RetryAfter) -> int:
    wait = error.retry_after
    seconds = wait.total_seconds() if isinstance(wait, timedelta) else wait
    return max(1, math.ceil(seconds))


def pre_send_failure(error: TelegramError) -> str | None:
    # PTB preserves the httpx cause. These failures precede transmission of the request.
    cause = error.__cause__
    return type(cause).__name__ if isinstance(cause, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)) else None


async def dispatch_chats(rows, chat_key, operation, *, workers):
    """Bound concurrent Bot API requests and preserve the order within each chat."""
    chats = {}
    for row in rows:
        chats.setdefault(chat_key(row), deque()).append(row)
    pending = deque(chats.values())

    async def drain():
        while pending:
            chat_rows = pending.popleft()
            await operation(chat_rows.popleft())
            if chat_rows:
                pending.append(chat_rows)

    # Join in-flight reservations even on a storage failure in another lane.
    results = await asyncio.gather(*(drain() for _ in range(min(workers, len(chats)))),
                                   return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException):
            raise result


class Delivery:
    def __init__(self, store: TelegramStore, live_bounds: Bounds | None = None, *, live_enabled=True,
                 recipient_id: int | None = None, publications_enabled=False, attach_map_preview=False,
                 require_complete_live_alerts=False, live_boundary: CityBoundary | None = None):
        self.store = store
        self.live_bounds = live_bounds
        self.live_boundary = live_boundary
        self.live_enabled = live_enabled
        self.recipient_id = recipient_id
        self.publications_enabled = publications_enabled and recipient_id is not None
        self.attach_map_preview = live_enabled and attach_map_preview
        self.require_complete_live_alerts = require_complete_live_alerts
        self.lock = asyncio.Lock()
        self.edit_lock = asyncio.Lock()
        self.wake_retry_queue = None

    def defer(self, reason, **options):
        retry = self.store.defer_delivery(reason, **options)
        if self.wake_retry_queue is not None:
            self.wake_retry_queue()
        return retry

    def _boundary_position(self, event: dict, point: dict, location: dict) -> str:
        accuracy = location.get("accuracy_m")
        if accuracy is not None and (type(accuracy) not in (int, float) or not 0 <= accuracy < math.inf):
            return "uncertain"
        vector = (event.get("map_observation") or {}).get("vector") is True
        if vector and location.get("method") == "map_overview_projection":
            # Recheck the link between the typed tile, ID and coordinates on
            # persisted deliveries too. A fallback screenshot has a wider margin.
            overview = alert_overview_location(event)
            if overview is None or point != overview["coordinates"]:
                return "uncertain"
            accuracy = max(accuracy or 0, overview["accuracy_m"])
        margin = max(CITY_BOUNDARY_MARGIN_M, accuracy or 0)
        position = self.live_boundary.classify(point, margin_m=margin)
        if (position == "uncertain" and location.get("method") == "map_detail_vector"
                and accuracy == PAIRED_DETAIL_MARGIN_M and event.get("observation_valid") is True
                and event.get("data_freshness") == "confirmed" and live_event_url(event)):
            # A single vector, an overview pin, or a stale address must never
            # inherit the smaller margin. Recheck both stored proofs and rings.
            pair = detail_pair_points(event.get("trfev"), location.get("detail_pair"))
            if pair and point == pair[1] and all(self.live_bounds.contains(p) for p in pair):
                verdicts = tuple(self.live_boundary.classify(p, margin_m=PAIRED_DETAIL_MARGIN_M) for p in pair)
                if verdicts == ("inside", "inside"):
                    return "inside"
                LOG.info("detail_pair_boundary_wait trfev=%s z16=%s z17=%s", event["trfev"], *verdicts)
        if position != "uncertain" or self.recipient_id is None or vector or location.get("method") == "map_detail_vector":
            return position
        # A verified pin inside the polygon can warn the owner even when its
        # error circle crosses a ring. Exterior pins, holes and the line itself
        # stay uncertain so the existing close-up queue can refine them.
        if (event.get("observation_valid") is not True or event.get("data_freshness") != "confirmed"
                or not live_event_url(event) or self.live_boundary.classify(point) != "inside"):
            return "uncertain"
        return "estimated_inside"

    def _with_boundary_notice(self, event: dict) -> dict:
        if self.recipient_id is None or self.live_boundary is None:
            return event
        location = event.get("location") or {}
        point = event_coordinates(event)
        if point is None and (location := alert_overview_location(event)):
            point = location["coordinates"]
        if point is not None and self._boundary_position(event, point, location) == "estimated_inside":
            return {**event, "estimated_near_boundary": True}
        return event

    def rejection_reason(self, event_key: str, event: dict) -> str | None:
        if not is_live_alert(event_key, event):
            return "non_live_event"
        if self.live_bounds is None:
            return "live_bounds_missing"
        point = event_coordinates(event)
        if self.live_boundary is not None:
            if point is None:
                return "live_coordinates_missing"
            position = self._boundary_position(event, point, event.get("location") or {})
            if position == "outside":
                return "outside_live_boundary"
            if position not in ("inside", "estimated_inside"):
                return "live_boundary_uncertain"
            # The map button prefers explicit card coordinates over an estimate.
            linked = event_coordinates(event, prefer_card=True)
            if linked != point and (self.live_boundary.classify(linked) != "inside"
                                    or not self.live_bounds.contains(linked)):
                return "live_boundary_uncertain"
        if point is not None:
            return None if self.live_bounds.contains(point) else "outside_live_bounds"
        verified_bounds = event.get("verified_window_bounds")
        if not isinstance(verified_bounds, dict) or not live_event_url(event):
            return "live_coordinates_missing"
        try:
            window = Bounds(**verified_bounds)
        except (TypeError, ValueError):
            return "live_coordinates_missing"
        target = self.live_bounds
        if (target.west <= window.west and window.east <= target.east
                and target.south <= window.south and window.north <= target.north):
            return None
        return "live_coordinates_missing"

    def photo_rejection_reason(self, event_key: str, event: dict, map_preview: bytes | None, *,
                               require_approximate=False) -> str | None:
        if reason := self.rejection_reason(event_key, event):
            return reason
        location = event.get("location") or {}
        if not location.get("coordinates") or event_coordinates(event) is None:
            return "live_coordinates_missing"
        if require_approximate and location.get("accuracy") != "approximate":
            return "approximate_point_missing"
        if require_approximate and not (
                short_text(location.get("address"), 300) or short_text((event.get("card") or {}).get("address"), 300)):
            return "street_or_landmark_missing"
        if map_preview is None:
            return "map_preview_missing"
        if photo_caption(event) is None:
            return "photo_caption_too_long"
        return None

    def early_rejection_reason(self, event_key: str, event: dict) -> str | None:
        if event.get("observation_valid") is not True or not live_event_url(event):
            return "live_observation_unverified"
        reason = self.rejection_reason(event_key, event)
        if reason != "live_coordinates_missing" or self.live_boundary is None:
            return reason
        location = alert_overview_location(event)
        if location is None:
            return reason
        return self.rejection_reason(event_key, {**event, "location": location})

    async def send(self, bot, include_failed=False, *, only_event_key: str | None = None,
                   require_photo=False, observed_ids=(), early=False, should_pause=None,
                   fast_overview=False) -> tuple[int, int]:
        if require_photo and (only_event_key is None or self.recipient_id is None or include_failed):
            raise ValueError("Фото-пилот использует одну выбранную отметку и чат владельца.")
        if early and (require_photo or include_failed or (only_event_key and not only_event_key.startswith("live:"))):
            raise ValueError("Первичная доставка использует подтверждённые LIVE-отметки.")
        sent = failed = 0
        async with self.lock:
            if should_pause is not None and should_pause():
                return sent, failed
            live_available = self.live_enabled and self.store.live_restriction() is None
            if not (live_available or self.publications_enabled) or not self.store.delivery_ready():
                return 0, 0
            preview_event_key = None
            preview = None
            rows = self.store.outstanding(
                    include_failed, observed_ids=observed_ids, only_event_key=only_event_key,
                    initial_text_only=early and only_event_key is None, allow_observed_initial=fast_overview)

            async def deliver(row):
                nonlocal sent, failed, preview_event_key, preview
                event_key, chat_id, payload, retry_mode = row
                if should_pause is not None and should_pause():
                    return
                if self.recipient_id is not None and chat_id != self.recipient_id:
                    return
                event = json.loads(payload)
                initial_text = early or (include_failed and retry_mode == "text" and not require_photo)
                if event_key.startswith("publication:"):
                    if not self.publications_enabled:
                        return
                    reason = None if is_publication_alert(event_key, event) else "invalid_publication"
                else:
                    if not live_available:
                        return
                    if should_pause is not None or retry_mode is not None:
                        current = self.store.current_live_event(event_key)
                        if current is None and (retry_mode is not None or initial_text or event.get("current_delivery")):
                            return
                        if current is not None:
                            event = dict(current, current_delivery=bool(event.get("current_delivery")))
                    if retry_mode is not None and event.get("event_status") not in ("ACTIVE", "REMOVED"):
                        return
                    check = self.early_rejection_reason if initial_text else self.rejection_reason
                    reason = "event_removed" if event.get("event_status") == "REMOVED" else check(event_key, event)
                if reason:
                    if initial_text and reason != "event_removed":
                        return
                    if reason not in ("live_coordinates_missing", "live_bounds_missing", "live_boundary_uncertain"):
                        self.store.finish_attempt(event_key, chat_id, reason, cancelled=True)
                        LOG.info("telegram_delivery_cancelled reason=%s", reason)
                    return
                live_alert = is_live_alert(event_key, event)
                if live_alert:
                    event = self._with_boundary_notice(event)
                strict_photo = not initial_text and (require_photo or (self.require_complete_live_alerts and live_alert))
                map_preview = None
                if not initial_text and self.attach_map_preview and live_alert:
                    if preview_event_key != event_key:
                        preview_event_key = event_key
                        preview = self.store.map_preview(event["trfev"])
                    map_preview = preview
                if strict_photo and (reason := self.photo_rejection_reason(
                        event_key, event, map_preview, require_approximate=require_photo)):
                    if require_photo:
                        self.store.finish_attempt(event_key, chat_id, reason, cancelled=True)
                        LOG.warning("telegram_photo_pilot_cancelled reason=%s", reason)
                        failed += 1
                    return
                single_attempt = strict_photo or initial_text
                if should_pause is not None and should_pause():
                    return
                if not self.store.begin_attempt(event_key, chat_id, single_attempt=single_attempt, include_failed=include_failed):
                    return
                try:
                    if strict_photo:
                        message = await send_map_preview(bot, chat_id, map_preview, photo_caption(event))
                        if not message.photo:
                            raise TelegramError("Telegram did not return a photo message")
                    else:
                        message = await send_notification(bot, chat_id,
                                                          {**event, "details_pending": initial_text and not fast_overview},
                                                          map_preview=map_preview)
                except RetryAfter as error:
                    seconds = flood_wait_seconds(error)
                    retry = self.defer("RetryAfter", event_key=event_key, chat_id=chat_id, retry_after=seconds)
                    LOG.warning("telegram_flood_wait event_key=%s wait_s=%d delivery=%s", event_key, seconds,
                                retry[0] if retry else "cancelled")
                    failed += 1
                    return
                except TelegramError as error:
                    kind = type(error).__name__
                    if reason := pre_send_failure(error):
                        retry = self.defer(reason, event_key=event_key, chat_id=chat_id)
                        if retry:
                            LOG.warning("telegram_pre_send_failure event_key=%s error=%s delivery=%s wait_s=%d",
                                        event_key, reason, *retry)
                        failed += 1
                        return
                    if isinstance(error, (Forbidden, BadRequest, InvalidToken, ChatMigrated, Conflict)):
                        if (CITY_SLUG == "novorossiysk" and live_alert and isinstance(error, BadRequest)
                                and str(error).casefold().removeprefix("bad request: ").strip() == "chat not found"):
                            kind = "ChatNotFound"
                        if single_attempt:
                            self.store.defer_delivery(kind, event_key=event_key, chat_id=chat_id, manual_only=True)
                        else:
                            self.store.finish_attempt(event_key, chat_id, kind)
                        LOG.warning("telegram_delivery_failed event_key=%s error=%s", event_key, kind)
                    else:
                        LOG.warning("telegram_delivery_unconfirmed event_key=%s error=%s", event_key, kind)
                    failed += 1
                else:
                    message_id = getattr(message, "message_id", None)
                    if type(message_id) is not int or message_id <= 0:
                        # A zero ID can mean Telegram has scheduled the message. Keep the in-flight reservation.
                        LOG.warning("telegram_delivery_unconfirmed event_key=%s reason=no_usable_message_id", event_key)
                        failed += 1
                        return
                    if live_alert:
                        kind = "photo" if getattr(message, "photo", None) else "text"
                        message_time = telegram_message_time(getattr(message, "date", None))
                        first_sent_at = self.store.finish_attempt(event_key, chat_id, None, message_id=message_id,
                                                                  message_kind=kind, event_status="ACTIVE",
                                                                  details_pending=initial_text,
                                                                  place_key=message_place_key(event),
                                                                  telegram_message_at=message_time.isoformat() if message_time else None)
                        if first_sent_at is not None:
                            if event.get("estimated_near_boundary"):
                                LOG.info("telegram_live_boundary_estimate event_key=%s message_id=%d", event_key, message_id)
                            timing = first_delivery_timing(event, datetime.fromisoformat(first_sent_at), message_time)
                            LOG.info("telegram_live_first_delivery_latency event_key=%(key)s message_id=%(id)d "
                                     "kind=%(kind)s card_minute=%(card_minute)s telegram_message_at=%(telegram_message_at)s "
                                     "api_response_received_at=%(api_response_received_at)s "
                                     "candidate_to_response_s=%(candidate_to_response_s)s endpoint=%(endpoint)s "
                                     "card_delay_min_s=%(card_delay_min_s)s card_delay_max_s=%(card_delay_max_s)s "
                                     "card_delay_60s=%(card_delay_60s)s card_delay_30s=%(card_delay_30s)s",
                                     {**timing, "key": event_key, "id": message_id, "kind": kind})
                    else:
                        self.store.finish_attempt(event_key, chat_id, None)
                    if initial_text:
                        LOG.info("telegram_live_initial_sent event_key=%s message_id=%d confirmed_at=%s "
                                 "first_captured_at=%s protected=%s first_candidate_at=%s",
                                 event_key, message.message_id, event.get("confirmed_at"), event.get("first_captured_at"),
                                 getattr(message, "has_protected_content", None), event.get("first_candidate_at"))
                    elif strict_photo:
                        action = "telegram_photo_pilot_sent" if require_photo else "telegram_live_photo_sent"
                        LOG.info("%s event_key=%s message_id=%d confirmed_at=%s first_captured_at=%s protected=%s",
                                 action, event_key, message.message_id, event.get("confirmed_at"),
                                 event.get("first_captured_at"), getattr(message, "has_protected_content", None))
                    sent += 1

            await dispatch_chats(rows, lambda row: row[1], deliver, workers=6)
        return sent, failed

    async def update_live_messages(self, bot, *, should_pause=None) -> int:
        updated = 0
        async with self.edit_lock:
            if should_pause is not None and should_pause():
                return updated
            if not self.live_enabled or self.store.live_restriction() is not None or not self.store.delivery_ready():
                return updated
            edits = self.store.pending_message_edits(recipient_id=self.recipient_id)

            async def apply_edit(edit):
                nonlocal updated
                if should_pause is not None and should_pause():
                    return
                changed_status = edit.event_status != edit.previous_status
                event = {**edit.event, "event_status": edit.event_status,
                         "current_delivery": changed_status or edit.event.get("current_delivery", False)}
                event = self._with_boundary_notice(event)
                photo = None
                if edit.details_pending:
                    preview = self.store.map_preview(event["trfev"])
                    if self.photo_rejection_reason(edit.event_key, event, preview) is None:
                        photo = preview
                place_changed = (edit.place_key is not None and edit.place_key != edit.previous_place_key
                                 and self.early_rejection_reason(edit.event_key, event) is None)
                if photo is None and not changed_status and not place_changed:
                    return
                if not self.store.can_edit_message(edit):
                    return
                common = {"chat_id": edit.chat_id, "message_id": edit.message_id}
                protected = None
                try:
                    if photo is not None:
                        caption, keyboard = photo_caption(event)
                        media = InputMediaPhoto(photo, filename="road-incident.jpg",
                                                caption=caption, parse_mode=ParseMode.HTML)
                        message = await bot.edit_message_media(**common, media=media, reply_markup=keyboard)
                        if (getattr(message, "message_id", None) != edit.message_id
                                or not getattr(message, "photo", None)):
                            raise TelegramError("Telegram did not return the original message with a photo")
                        protected = getattr(message, "has_protected_content", None)
                    elif edit.message_kind == "photo":
                        content = photo_caption(event)
                        if content is None:
                            self.store.abandon_message_edit(edit)
                            LOG.warning("telegram_live_edit_unavailable reason=caption_too_long")
                            return
                        caption, keyboard = content
                        message = await bot.edit_message_caption(**common, caption=caption, reply_markup=keyboard,
                                                                 parse_mode=ParseMode.HTML)
                    else:
                        text, keyboard = notification(event)
                        message = await bot.edit_message_text(**common, text=text, reply_markup=keyboard,
                                                              parse_mode=ParseMode.HTML,
                                                              link_preview_options=LinkPreviewOptions(is_disabled=True))
                    if place_changed and getattr(message, "message_id", None) != edit.message_id:
                        raise TelegramError("Telegram did not confirm the original message with the updated place")
                except RetryAfter as error:
                    seconds = flood_wait_seconds(error)
                    self.defer("RetryAfter", retry_after=seconds)
                    LOG.warning("telegram_edit_flood_wait wait_s=%d", seconds)
                    return
                except BadRequest as error:
                    reason = str(error).casefold()
                    if "message is not modified" not in reason:
                        if any(part in reason for part in ("message to edit not found", "message can't be edited",
                                                           "message cannot be edited")):
                            self.store.abandon_message_edit(edit)
                        LOG.warning("telegram_live_edit_failed error=BadRequest")
                        return
                except Forbidden:
                    self.store.abandon_message_edit(edit)
                    LOG.warning("telegram_live_edit_failed error=Forbidden")
                    return
                except TelegramError as error:
                    # Editing the same chat/message is idempotent even when
                    # the response was lost. Never apply this to sendMessage.
                    reason = pre_send_failure(error) or ("edit_timeout" if isinstance(error, TimedOut) else None)
                    if reason:
                        delay = self.store.defer_message_edit(edit)
                        if delay is not None and self.wake_retry_queue is not None:
                            self.wake_retry_queue()
                        LOG.warning("telegram_edit_retry error=%s wait_s=%s", reason, delay)
                        return
                    LOG.warning("telegram_live_edit_failed error=%s", type(error).__name__)
                    return
                if not self.store.finish_message_edit(edit, details_completed=photo is not None):
                    return
                updated += 1
                if photo is not None:
                    LOG.info("telegram_live_details_added event_key=%s message_id=%d protected=%s",
                             edit.event_key, edit.message_id, protected)
                elif place_changed:
                    LOG.info("telegram_live_place_updated event_key=%s message_id=%d", edit.event_key, edit.message_id)
                if changed_status:
                    LOG.info("telegram_live_status_updated event_key=%s state=%s message_id=%d",
                             edit.event_key, edit.event_status, edit.message_id)

            await dispatch_chats(edits, lambda edit: edit.chat_id, apply_edit, workers=3)
        return updated
