"""Observe road-event tile transfers made by the map's own browser page."""

import math
import time
from collections import Counter, OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Error as PlaywrightError, Request, Response

from experiments.traffic_canvas.coverage import Bounds

from .browser import network_error_code


ROAD_EVENT_TILE_HOST = "core-road-events-renderer.maps.yandex.net"
MAX_TILE_ZOOM = 24
MAX_TRACKED_TILES = 512
WGS84_ECCENTRICITY = 0.0818191908426
DIAGNOSTIC_CONTENT_TYPES = frozenset({
    "image/png", "image/jpeg", "image/webp", "image/avif", "image/gif", "image/svg+xml",
    "application/json", "application/octet-stream", "text/plain", "text/html",
})


@dataclass(frozen=True, order=True)
class RoadEventTile:
    x: int
    y: int
    z: int


@dataclass(frozen=True)
class RoadEventCoverage:
    state: Literal["unverified", "loading", "partial", "complete"]
    required: int
    loaded: int
    pending: int
    failed: int
    revision: tuple[int, ...] | None = None
    finished_at: float | None = None
    version: str | None = None
    failure_reasons: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True)
class TileTiming:
    """Browser resource times and the local callbacks on the same UTC axis."""

    finished_monotonic: float
    received: float
    headers: float
    started: float
    first_byte: float
    ended: float
    sent: float | None = None
    source: str = "callbacks"

    @classmethod
    def capture(cls, request, started, headers, finished):
        received = time.time()
        headers_at = received - (finished - headers)
        # Playwright's local property is complete at requestfinished. Only
        # startTime is Unix ms. All other fields are offsets in ms, or -1.
        try:
            timing = request.timing
            start = timing["startTime"] / 1000
            first = start + timing["responseStart"] / 1000
            end = start + timing["responseEnd"] / 1000
            sent = start + timing.get("requestStart", -1) / 1000
            if 0 < start <= first <= end <= received:
                return cls(finished, received, headers_at, start, first, end,
                           sent if start <= sent <= first else None, "browser")
        except (AttributeError, KeyError, TypeError, OverflowError, PlaywrightError):
            pass
        return cls(finished, received, headers_at, received - (finished - started), headers_at, received)

    def fields(self, **local_times):
        # Anchor local work to requestfinished so wall-clock corrections
        # cannot reorder the stages. Format only on a summary or a hit.
        times = {"request_started_at": self.started, "request_sent_at": self.sent,
                 "response_started_at": self.first_byte, "response_finished_at": self.ended,
                 "headers_received_at": self.headers, "received_at": self.received}
        times.update((name, self.received + (value - self.finished_monotonic))
                     for name, value in local_times.items())
        return {"timing_source": self.source,
                **{name: datetime.fromtimestamp(value, timezone.utc).isoformat()
                   for name, value in times.items() if value is not None}}


@dataclass
class _VectorTransfer:
    key: RoadEventTile
    version: str
    started: float
    headers: float = 0.0
    response: Response | None = None
    rejection: str = "missing_response"


@dataclass
class _TileTransfer:
    revision: int
    request: Request | None
    version: str | None
    started: float
    headers: float = 0.0
    timing: TileTiming | None = None
    state: Literal["loading", "complete", "failed"] = "loading"
    valid_response: bool = False
    response_summary: str | None = None
    failure_reason: str | None = None
    finished_at: float = 0.0
    image: Response | None = None


def _tile_request(request: Request, *, vector=False) -> tuple[RoadEventTile, str | None] | None:
    if request.resource_type not in (("fetch", "xhr") if vector else ("image",)):
        return None
    url = urlsplit(request.url)
    if (url.scheme != "https" or url.netloc != ROAD_EVENT_TILE_HOST
            or (vector and url.path.rstrip("/") != "/2.x/tiles")):
        return None
    query = parse_qs(url.query, keep_blank_values=True)
    if query.get("l") != ["trfe"]:
        return None
    coordinates = []
    for name in ("x", "y", "z"):
        values = query.get(name, ())
        if len(values) != 1:
            return None
        value = values[0]
        if len(value) > 8 or not value.isascii() or not value.isdecimal():
            return None
        coordinates.append(int(value))
    x, y, z = coordinates
    if z > MAX_TILE_ZOOM or x >= 2**z or y >= 2**z:
        return None
    versions = query.get("v", ())
    version = versions[0] if len(versions) == 1 and 0 < len(versions[0]) <= 128 else None
    return RoadEventTile(x, y, z), version


def fractional_row(latitude: float, side: int) -> float:
    phi = math.radians(latitude)
    mercator_latitude = (math.asinh(math.tan(phi))
                         - WGS84_ECCENTRICITY * math.atanh(WGS84_ECCENTRICITY * math.sin(phi)))
    return side * (1 - mercator_latitude / math.pi) / 2


def tiles_covering(bounds: Bounds, zoom: int) -> frozenset[RoadEventTile]:
    """Return the required WGS84 ellipsoidal Mercator tiles for the given bounds."""
    if type(zoom) is not int or not 0 <= zoom <= MAX_TILE_ZOOM:
        return frozenset()
    side = 2**zoom
    left = math.floor(side * (bounds.west + 180) / 360)
    right = min(side - 1, math.floor(side * (bounds.east + 180) / 360))
    top = math.floor(fractional_row(bounds.north, side))
    bottom = math.floor(fractional_row(bounds.south, side))
    if (right - left + 1) * (bottom - top + 1) > MAX_TRACKED_TILES:
        return frozenset()
    return frozenset(RoadEventTile(x, y, zoom)
                     for x in range(left, right + 1) for y in range(top, bottom + 1))


class RoadEventTiles:
    """Track only the latest browser transfer for each tile of the current page."""

    def __init__(self) -> None:
        self._revision = 0
        self._tiles: OrderedDict[RoadEventTile, _TileTransfer] = OrderedDict()
        self._pending: dict[Request, _TileTransfer] = {}
        self.watch_images: frozenset[RoadEventTile] = frozenset()
        self.ready_images: OrderedDict[RoadEventTile, _TileTransfer] = OrderedDict()
        # A vector response never counts towards PNG coverage or removals.
        self.watch_vectors = False
        self.detail_vectors: frozenset[RoadEventTile] = frozenset()
        self._vectors = {}
        self._vector_requests: dict[Request, _VectorTransfer] = {}
        self.ready_vectors = OrderedDict()
        self.vector_counts = Counter()
        self.decoded_vectors = {}
        self.complete_vector_version = None

    def clear_vectors(self):
        self.decoded_vectors.clear()
        self.complete_vector_version = None
        if self._vector_requests or self.ready_vectors:
            self.vector_counts["abandoned"] += len(self._vector_requests) + len(self.ready_vectors)
        self._vectors.clear()
        self._vector_requests.clear()
        self.ready_vectors.clear()

    def reset(self) -> None:
        self.clear_vectors()
        self._tiles.clear()
        self._pending.clear()
        self.ready_images.clear()

    def _forget(self, transfer: _TileTransfer | None) -> None:
        if transfer is not None and transfer.request is not None:
            self._pending.pop(transfer.request, None)

    def request_started(self, request: Request) -> None:
        if (self.watch_vectors or self.detail_vectors) and request.resource_type in ("fetch", "xhr"):
            tile = _tile_request(request, vector=True)
            if tile and tile[1] and (tile[0] in self.detail_vectors or
                                     (self.watch_vectors and tile[0] in self.watch_images)):
                key, version = tile
                self.decoded_vectors.pop(key, None)
                self.complete_vector_version = None
                queued = self.ready_vectors.pop(key, None)
                pending = self._vector_requests.pop(self._vectors.get(key), None)
                if queued or pending:
                    self.vector_counts["superseded"] += 1
                self._vectors[key] = request
                self._vector_requests[request] = _VectorTransfer(key, version, time.monotonic())
                self.vector_counts["started"] += 1
            return
        tile = _tile_request(request)
        if tile is None:
            return
        key, version = tile
        self.ready_images.pop(key, None)
        self._forget(self._tiles.pop(key, None))
        if len(self._tiles) == MAX_TRACKED_TILES:
            expired, oldest = self._tiles.popitem(last=False)
            self.ready_images.pop(expired, None)
            self._forget(oldest)
        self._revision += 1
        transfer = _TileTransfer(self._revision, request, version, time.monotonic())
        self._tiles[key] = transfer
        self._pending[request] = transfer

    def response_received(self, response: Response) -> None:
        vector = self._vector_requests.get(response.request)
        if vector is not None:
            vector.headers = time.monotonic()
            mime = response.headers.get("content-type", "").partition(";")[0].strip().lower()
            if response.from_service_worker:
                vector.rejection = "service_worker"
            elif response.status != 200:
                vector.rejection = "no_content" if response.status == 204 else "http_error"
            elif mime != "application/x-protobuf":
                vector.rejection = "unexpected_type"
            else:
                vector.response = response
            return
        transfer = self._pending.get(response.request)
        if transfer is not None:
            transfer.headers = time.monotonic()
            content_type = response.headers.get("content-type", "").partition(";")[0].strip().lower()
            # The map's renderer returns successful 204 image responses for empty tiles.
            transfer.valid_response = (
                response.status in (200, 204) and content_type == "image/png" and not response.from_service_worker
            )
            if self.watch_images and transfer.valid_response and response.status == 200:
                transfer.image = response
            mime_label = content_type or "missing_type"
            if content_type and content_type not in DIAGNOSTIC_CONTENT_TYPES:
                mime_label = "other_type"
            status = response.status if 100 <= response.status <= 599 else "unknown"
            transfer.response_summary = f"http_{status}/{mime_label}"
            if response.from_service_worker:
                transfer.response_summary += "/service_worker"

    def _finish(self, request: Request, *, completed: bool) -> None:
        vector = self._vector_requests.pop(request, None)
        if vector is not None:
            if not completed:
                self.vector_counts["failed"] += 1
            elif vector.response is None:
                self.vector_counts[vector.rejection] += 1
            elif self.vector_current(vector.key, request):
                timing = TileTiming.capture(request, vector.started, vector.headers, time.monotonic())
                self.ready_vectors[vector.key] = (vector.version, vector.response, timing)
            return
        transfer = self._pending.pop(request, None)
        if transfer is not None:
            transfer.request = None
            transfer.state = "complete" if completed and transfer.valid_response else "failed"
            if transfer.state == "failed":
                reason = transfer.response_summary
                if not completed:
                    error = network_error_code(request.failure) or "request_failed"
                    reason = f"{reason}/{error[:64]}" if reason else error[:64]
                transfer.failure_reason = reason or "missing_response"
            transfer.finished_at = time.monotonic()
            if self.watch_images and transfer.state == "complete" and transfer.version:
                tile = _tile_request(request)
                if tile and tile[0] in self.watch_images:
                    if transfer.image is not None:
                        transfer.timing = TileTiming.capture(request, transfer.started, transfer.headers,
                                                             transfer.finished_at)
                    self.ready_images[tile[0]] = transfer
                    return
            transfer.image = None

    def is_current(self, key: RoadEventTile, revision: int) -> bool:
        transfer = self._tiles.get(key)
        return transfer is not None and transfer.revision == revision and transfer.state == "complete"

    def vector_current(self, key, request):
        return self._vectors.get(key) is request

    def note_decoded(self, key, version, generation):
        """Coverage of positive-ID reads only. Never substitute this for image coverage."""
        if key not in self.watch_images:
            return False
        self.decoded_vectors[key] = version
        if (len(self.decoded_vectors) == len(self.watch_images)
                and all(self.decoded_vectors.get(k) == version for k in self.watch_images)):
            self.complete_vector_version = generation
            return True
        return False

    def request_finished(self, request: Request) -> None:
        self._finish(request, completed=True)

    def request_failed(self, request: Request) -> None:
        self._finish(request, completed=False)

    def completed_tiles(self, required: frozenset[RoadEventTile]) -> frozenset[RoadEventTile]:
        """Only candidate keys. inspect() must still verify a single version and revision."""
        return frozenset(key for key in required
                         if (transfer := self._tiles.get(key)) is not None and transfer.state == "complete")

    def inspect(self, required: frozenset[RoadEventTile]) -> RoadEventCoverage:
        """Report transport completion. Tile content freshness is a separate question."""
        transfers = [self._tiles[key] for key in sorted(required) if key in self._tiles]
        loaded = sum(transfer.state == "complete" for transfer in transfers)
        pending = sum(transfer.state == "loading" for transfer in transfers)
        failed = sum(transfer.state == "failed" for transfer in transfers)
        if required and loaded == len(required):
            revision = tuple(transfer.revision for transfer in transfers)
            versions = {transfer.version for transfer in transfers}
            version = next(iter(versions)) if len(versions) == 1 else None
            finished_at = max(transfer.finished_at for transfer in transfers)
            return RoadEventCoverage("complete", len(required), loaded, pending, failed,
                                     revision, finished_at, version)
        if failed:
            state = "partial"
        elif pending:
            state = "loading"
        elif loaded:
            state = "partial"
        else:
            state = "unverified"
        failures = Counter(t.failure_reason for t in transfers if t.failure_reason is not None)
        return RoadEventCoverage(state, len(required), loaded, pending, failed,
                                 failure_reasons=tuple(sorted(failures.items())))
