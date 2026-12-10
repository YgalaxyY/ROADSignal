"""Source-independent frame processing and local monitoring schedule."""

import logging
import math
import time
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from itertools import count
from typing import Literal, NotRequired, Protocol, TypedDict

import numpy as np

from .coverage import Bounds
from .probe import MULTI_SCALES, Coordinates, Detection, Location, find_markers, scaled_templates


LOG = logging.getLogger(__name__)
LOG.addHandler(logging.NullHandler())
MAX_MAP_PREVIEW_BYTES = 1_048_576


class SourceHalted(ValueError):
    """Stop the full run when the source reports an access restriction."""


class LocationLookupHalted(SourceHalted):
    """Keep details already observed when a later map action halts the source."""

    def __init__(self, reason: str, location: Location | None, preview: bytes | None = None):
        super().__init__(reason)
        self.location = location
        self.preview = preview


class CardReply(TypedDict):
    status: Literal["ok", "card_error", "card_deferred", "not_accident"]
    trfev: str | None
    card: dict | None
    event_url: NotRequired[str | None]
    verified_window_bounds: NotRequired[dict | None]
    map_observation: NotRequired[dict]
    overview_point: NotRequired[dict[str, float]]
    first_candidate_at: NotRequired[str]
    view_invalidated: NotRequired[bool]
    halt_after_record: NotRequired[SourceHalted]
    kept_open: NotRequired[bool]


CardReader = Callable[[int, int], CardReply]
ConfirmingCardReader = Callable[[int, int, Callable[[CardReply], None]], CardReply]
PixelLocator = Callable[[int, int], Location | None]
Detector = Callable[[np.ndarray], list[Detection]]
NotificationSink = Callable[[dict], None]


@dataclass(frozen=True)
class MarkerDetails:
    location: Location | None = None
    preview: bytes | None = None


EventLocator = Callable[[dict, int, int], MarkerDetails | None]


@dataclass(frozen=True)
class Frame:
    name: str
    source: str
    image: np.ndarray | None
    read_card: CardReader
    locate_pixel: PixelLocator | None = None
    delay_ms: float = 0
    observation: dict | None = None
    lookup_location: EventLocator | None = None
    capture_map_preview: bool = False
    read_confirmed_card: ConfirmingCardReader | None = None
    overview_preview: Callable[[Detection], bytes | None] | None = None


class FrameSource(Protocol):
    def frames(self) -> Iterator[Frame]:
        """Yield one scan cycle. Each frame owns readers for its viewport."""
        ...


class State(Protocol):
    def register(self, event: dict) -> bool | None: ...
    def update_location(self, identifier: str, location: dict) -> dict: ...
    def store_map_preview(self, identifier: str, image: bytes, *, kind: str = "detail") -> bool: ...
    def pending(self) -> list[dict]: ...
    def acknowledge(self, identifier: str) -> None: ...


@dataclass(frozen=True)
class DetectorConfig:
    threshold: float = 0.85
    scales: tuple[float, ...] = MULTI_SCALES

    def __post_init__(self):
        if not 0 < self.threshold <= 1:
            raise ValueError("Порог распознавания должен быть в диапазоне (0, 1].")
        if not self.scales or any(not math.isfinite(scale) or scale <= 0 for scale in self.scales):
            raise ValueError("Нужен хотя бы один положительный конечный масштаб шаблона.")

    def detector(self, templates):
        variants = scaled_templates(templates, self.scales)
        if not variants:
            raise ValueError("Для детектора нужен хотя бы один шаблон.")
        if any(np.ptp(variant) == 0 for variant in variants):
            raise ValueError("Шаблон детектора должен иметь ненулевой контраст на каждом масштабе.")

        def detect(image):
            return find_markers(image, variants, self.threshold)

        return detect


@dataclass(frozen=True)
class CycleConfig:
    cycles: int | None = 1
    interval_ms: float = 0

    def __post_init__(self):
        if self.cycles is not None and self.cycles < 1:
            raise ValueError("Нужен хотя бы один цикл.")
        if not math.isfinite(self.interval_ms) or self.interval_ms < 0:
            raise ValueError("Пауза между циклами должна быть конечной и неотрицательной.")
        if self.cycles is None and self.interval_ms == 0:
            raise ValueError("Для непрерывного режима нужна положительная пауза.")


def identify_event(value):
    if isinstance(value, str) and value.strip():
        return value
    return None


def normalize_event(response: CardReply, estimate: Callable[[], Location | None]):
    card = response["card"]
    if card is None:
        raise ValueError("Ответ не содержит карточку.")
    coordinates = card.get("coordinates")
    if coordinates is not None:
        coords = Coordinates(**coordinates)
        if not (-90 <= coords.latitude <= 90 and -180 <= coords.longitude <= 180):
            raise ValueError("Координаты карточки вне диапазона.")
        location = Location(card.get("address"), coords, "card_description", "unknown")
    else:
        location = estimate()
    return {
        "trfev": identify_event(response.get("trfev")),
        "card": card,
        "location": asdict(location) if location is not None else None,
    }


class Processor:
    def __init__(self, detector: Detector, state: State, notify: NotificationSink, bounds: Bounds | None = None,
                 *, measure=None, enrich_new=None, retry_details=None, record_detail_attempt=None,
                 on_confirmed: NotificationSink | None = None, enrichment_limit: int | None = None,
                 fast_overview_preview: Callable[[dict], bool] | None = None, defer_enrichment=None):
        self.detector = detector
        self.state = state
        self.notify = notify
        self.bounds = bounds
        self.measure = measure or (lambda _, operation, *args: operation(*args))
        self.enrich_new = enrich_new
        self.retry_details = retry_details
        self.record_detail_attempt = record_detail_attempt
        self.on_confirmed = on_confirmed
        self.enrichment_limit = enrichment_limit
        self.fast_overview_preview = fast_overview_preview
        self.defer_enrichment = defer_enrichment

    def _normalize_observation(self, frame, response, x, y):
        def estimate():
            if frame.locate_pixel and not response.get("view_invalidated"):
                return frame.locate_pixel(x, y)
            return None

        return self._normalize_card(response, estimate, frame.source, frame.observation)

    def _normalize_card(self, response, estimate, source, observation):
        event = self.measure("normalize", normalize_event, response, estimate)
        location = event["location"]
        if self.bounds is not None and (location is None or not self.bounds.contains(location["coordinates"])):
            return None
        if observation is not None:
            event.update(observation, confirmed=True, source=source, event_url=response.get("event_url"))
            event["observation_valid"] = not (response.get("view_invalidated") or response.get("halt_after_record"))
            for key in ("verified_window_bounds", "map_observation"):
                if key in response:
                    event[key] = response[key]
            if event["observation_valid"]:
                if "overview_point" in response:
                    event["overview_point"] = response["overview_point"]
                if "first_candidate_at" in response:
                    event["first_candidate_at"] = response["first_candidate_at"]
        return event

    def _publish_confirmed(self, event, result, fields):
        try:
            self.measure("confirmed", self.on_confirmed, event)
            return True
        except SourceHalted:
            raise
        except Exception as error:
            if result is not None:
                result["delivery_errors"] += 1
            LOG.error("early_notification_failed", extra={"fields": {
                **fields, "trfev": event["trfev"], "error_type": type(error).__name__,
            }})
            return False

    def _register_observation(self, response, event, result, fields):
        halt_after_record = response.get("halt_after_record")
        confirmed_at = None
        if (self.on_confirmed is not None and event.get("origin") == "live"
                and event.get("observation_valid") is True and event["trfev"] is not None):
            confirmed_at = event["confirmed_at"] = datetime.now(timezone.utc).isoformat()
        try:
            new = self.state.register(event)
        except Exception as error:
            if halt_after_record is not None:
                raise halt_after_record from error
            raise
        if halt_after_record is not None:
            raise halt_after_record
        confirmed_from_overview = event.pop("_confirmed_from_overview", False)
        observed = {**event, "new": new}
        if confirmed_at is not None and (event.get("confirmed_at") == confirmed_at or confirmed_from_overview):
            self._publish_confirmed(observed, result, fields)
        return observed

    def record_detail_card(self, response, source, observation, location, preview, *, after_record=None):
        """Record an independently read card without making it evidence of overview presence."""
        event = self._normalize_card(response, lambda: location, source, observation)
        if event is None or event["location"] is None or event.get("observation_valid") is not True:
            return False
        if (event["location"].get("method") in ("map_overview_projection", "map_detail_projection")
                and not self.fast_overview_preview(event)):
            event["map_observation"] = {**event["map_observation"], "needs_overview_location": True}
        fields = {"source": source, "frame": observation["area_id"]}
        observed = self._register_observation(response, event, None, fields)
        if after_record is not None:
            after_record(observed)
        if observed["new"] is not True:
            return False
        if preview is not None:
            self._save_map_preview(event["trfev"], preview, fields, kind="detail")
        return True

    @staticmethod
    def detail_location(event, location):
        value = asdict(location)
        value["address"] = event["card"].get("address") or value["address"]
        return value

    def publish_refined_location(self, event, location):
        if event.get("observation_valid") is not True or self.fast_overview_preview(event):
            return False
        candidate = self.detail_location(event, location)
        if not self.fast_overview_preview({**event, "location": candidate}):
            return False
        fields = {"source": event["source"], "frame": event["area_id"]}
        previous = event["location"]
        try:
            event["location"] = self.state.update_location(event["trfev"], candidate)
        except SourceHalted:
            raise
        except Exception as error:
            LOG.warning("marker_early_location_store_failed", extra={"fields": {
                **fields, "trfev": event["trfev"], "error_type": type(error).__name__,
            }})
            return False
        if self.fast_overview_preview(event) and self._publish_confirmed(event, None, fields):
            return True
        # Let the normal enrichment path retry publication after cleanup.
        event["location"] = previous
        return False

    def _lookup_location(self, lookup, event, x, y, result, fields, *, capture_map_preview):
        halt = None
        if self.record_detail_attempt is not None:
            self.record_detail_attempt(event["trfev"])
        try:
            details = self.measure("location", lookup, event, x, y)
        except LocationLookupHalted as error:
            halt = error
            details = MarkerDetails(error.location, error.preview)
        except SourceHalted:
            raise
        except Exception as error:
            LOG.warning("marker_location_failed", extra={"fields": {
                **fields, "x": x, "y": y, "error_type": type(error).__name__,
            }})
            return
        if details is None:
            return
        previous_location = event["location"]
        if details.location is not None and (event["location"] is None or self.retry_details is not None):
            location = self.detail_location(event, details.location)
            try:
                if location != previous_location:
                    event["location"] = self.state.update_location(event["trfev"], location)
            except Exception as error:
                if halt is not None:
                    raise halt from error
                raise
        if capture_map_preview and details.preview is not None:
            try:
                self.state.store_map_preview(event["trfev"], details.preview)
            except SourceHalted as error:
                if halt is not None:
                    raise halt from error
                raise
            except Exception as error:
                LOG.warning("map_preview_store_failed", extra={"fields": {
                    **fields, "trfev": event["trfev"], "error_type": type(error).__name__,
                }})
        if halt is not None:
            raise halt
        if (self.on_confirmed is not None and event.get("observation_valid") is True
                and event["location"] != previous_location):
            self._publish_confirmed(event, result, fields)

    def _save_map_preview(self, identifier, render, fields, *, kind):
        try:
            preview = render()
            if preview is not None and self.state.store_map_preview(identifier, preview, kind=kind):
                LOG.info("%s_map_preview_saved trfev=%s", kind, identifier)
        except SourceHalted:
            raise
        except Exception as error:
            LOG.warning("map_preview_store_failed", extra={"fields": {
                **fields, "trfev": identifier, "error_type": type(error).__name__,
            }})

    def process(self, frame: Frame):
        started = time.perf_counter()
        fields = {"source": frame.source, "frame": frame.name}
        result = {
            "available": frame.image is not None, "notified": [], "duplicates": [],
            "unknown": 0, "read_errors": 0, "delivery_errors": 0, "events": [],
            "observed_ids": set(), "invalidated_reads": 0,
        }
        hits = self.detector(frame.image) if frame.image is not None else []
        # A configured bounds filter must decide before registration.
        lookup = frame.lookup_location
        location_lookups = {}
        if frame.image is None:
            LOG.warning("frame_unavailable", extra={"fields": fields})
        for hit in hits:
            halt_after_record = None
            event = observed = registration_error = None

            def register_before_close(response):
                nonlocal observed, registration_error
                try:
                    event = self._normalize_observation(frame, response, hit.x, hit.y)
                except SourceHalted:
                    raise
                except (TypeError, ValueError):
                    return
                if event is not None and event.get("observation_valid") is True:
                    try:
                        observed = self._register_observation(response, event, result, fields)
                    except Exception as error:
                        registration_error = error

            try:
                if self.on_confirmed is not None and frame.read_confirmed_card is not None:
                    response = frame.read_confirmed_card(hit.x, hit.y, register_before_close)
                else:
                    response = frame.read_card(hit.x, hit.y)
                halt_after_record = response.get("halt_after_record")
                if response["status"] == "card_error":
                    raise ValueError("Карточка недоступна.")
                if response["status"] != "ok":
                    continue
                if observed is None and registration_error is None:
                    event = self._normalize_observation(frame, response, hit.x, hit.y)
            except SourceHalted:
                raise
            except Exception as error:
                if halt_after_record is not None:
                    raise halt_after_record from error
                if registration_error is not None:
                    raise registration_error from error
                result["read_errors"] += 1
                LOG.warning("card_read_failed", extra={"fields": {
                    **fields, "x": hit.x, "y": hit.y, "error_type": type(error).__name__,
                }})
                continue
            if halt_after_record is not None and (observed is not None or registration_error is not None or event is None):
                raise halt_after_record from registration_error
            if registration_error is not None:
                raise registration_error
            if observed is None:
                if event is None:
                    continue
                observed = self._register_observation(response, event, result, fields)
            location, new, identifier = observed["location"], observed["new"], observed["trfev"]
            result["events"].append(observed)
            if response.get("view_invalidated"):
                result["invalidated_reads"] += 1
            elif identifier is not None:
                result["observed_ids"].add(identifier)
            if new is False:
                result["duplicates"].append(identifier)
            elif new is None:
                result["unknown"] += 1
            if (identifier is not None and observed.get("observation_valid") is True
                    and not response.get("view_invalidated") and frame.overview_preview is not None
                    and self.fast_overview_preview is not None and self.fast_overview_preview(observed)):
                if new is True or (self.retry_details is not None and self.retry_details(identifier)):
                    self._save_map_preview(identifier, lambda: frame.overview_preview(hit), fields, kind="overview")
                continue
            if (lookup is not None and identifier is not None and identifier not in location_lookups
                    and not response.get("view_invalidated") and (location is None or frame.capture_map_preview)):
                if new is True and (self.enrich_new is None or self.enrich_new()):
                    location_lookups[identifier] = (observed, hit.x, hit.y)
                elif new is False and self.retry_details is not None and self.retry_details(identifier):
                    location_lookups[identifier] = (observed, hit.x, hit.y)

        if lookup is not None and (self.defer_enrichment is None or not self.defer_enrichment()):
            for observed, x, y in list(location_lookups.values())[:self.enrichment_limit]:
                self._lookup_location(lookup, observed, x, y, result, fields,
                                      capture_map_preview=frame.capture_map_preview)

        for event in self.state.pending():
            identifier = event["trfev"]
            try:
                self.notify(event)
            except Exception as error:
                result["delivery_errors"] += 1
                LOG.error("notification_failed", extra={"fields": {
                    **fields, "trfev": identifier, "error_type": type(error).__name__,
                }})
                continue
            self.state.acknowledge(identifier)
            result["notified"].append(identifier)

        result["notified"].sort()
        result["duplicates"].sort()
        LOG.info("frame_processed", extra={"fields": {
            **fields, "available": result["available"], "detections": len(hits),
            "registered": sum(event["new"] is True for event in result["events"]),
            "notified": len(result["notified"]), "duplicates": len(result["duplicates"]),
            "unknown": result["unknown"], "read_errors": result["read_errors"],
            "delivery_errors": result["delivery_errors"],
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 2),
        }})
        return result


def monitor(source: FrameSource, processor: Processor, config=CycleConfig(), sleep=time.sleep, *, stop_event=None):
    cycles = count(1) if config.cycles is None else range(1, config.cycles + 1)
    for cycle in cycles:
        if cycle > 1 and config.interval_ms:
            sleep(config.interval_ms / 1000)
        if stop_event is not None and stop_event.is_set():
            break
        LOG.info("cycle_started", extra={"fields": {"cycle": cycle}})
        for frame in source.frames():
            if not math.isfinite(frame.delay_ms) or frame.delay_ms < 0:
                raise ValueError("Задержка кадра должна быть конечной и неотрицательной.")
            if frame.delay_ms:
                sleep(frame.delay_ms / 1000)
            yield cycle, frame.name, processor.process(frame)
        LOG.info("cycle_finished", extra={"fields": {"cycle": cycle}})
