"""Observe road-event tile transfers made by the map's own browser page."""

import math
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Literal
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Request, Response

from experiments.traffic_canvas.coverage import Bounds


ROAD_EVENT_TILE_HOST = "core-road-events-renderer.maps.yandex.net"
MAX_TILE_ZOOM = 24
MAX_TRACKED_TILES = 512
WGS84_ECCENTRICITY = 0.0818191908426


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


@dataclass
class _TileTransfer:
    revision: int
    request: Request | None
    version: str | None
    state: Literal["loading", "complete", "failed"] = "loading"
    valid_response: bool = False
    finished_at: float = 0.0


def _tile_request(request: Request) -> tuple[RoadEventTile, str | None] | None:
    if request.resource_type != "image":
        return None
    url = urlsplit(request.url)
    if url.scheme != "https" or url.netloc != ROAD_EVENT_TILE_HOST:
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


def _ellipsoidal_row(latitude: float, side: int) -> int:
    phi = math.radians(latitude)
    mercator_latitude = (math.asinh(math.tan(phi))
                         - WGS84_ECCENTRICITY * math.atanh(WGS84_ECCENTRICITY * math.sin(phi)))
    return math.floor(side * (1 - mercator_latitude / math.pi) / 2)


def tiles_covering(bounds: Bounds, zoom: int) -> frozenset[RoadEventTile]:
    """Return the required WGS84 ellipsoidal Mercator tiles for the given bounds."""
    if type(zoom) is not int or not 0 <= zoom <= MAX_TILE_ZOOM:
        return frozenset()
    side = 2**zoom
    left = math.floor(side * (bounds.west + 180) / 360)
    right = min(side - 1, math.floor(side * (bounds.east + 180) / 360))
    top = _ellipsoidal_row(bounds.north, side)
    bottom = _ellipsoidal_row(bounds.south, side)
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

    def reset(self) -> None:
        self._tiles.clear()
        self._pending.clear()

    def _forget(self, transfer: _TileTransfer | None) -> None:
        if transfer is not None and transfer.request is not None:
            self._pending.pop(transfer.request, None)

    def request_started(self, request: Request) -> None:
        tile = _tile_request(request)
        if tile is None:
            return
        key, version = tile
        self._forget(self._tiles.pop(key, None))
        if len(self._tiles) == MAX_TRACKED_TILES:
            _, oldest = self._tiles.popitem(last=False)
            self._forget(oldest)
        self._revision += 1
        transfer = _TileTransfer(self._revision, request, version)
        self._tiles[key] = transfer
        self._pending[request] = transfer

    def response_received(self, response: Response) -> None:
        transfer = self._pending.get(response.request)
        if transfer is not None:
            content_type = response.headers.get("content-type", "").partition(";")[0].strip().lower()
            # The map's renderer returns successful 204 image responses for empty tiles.
            transfer.valid_response = (
                response.status in (200, 204) and content_type == "image/png" and not response.from_service_worker
            )

    def _finish(self, request: Request, *, completed: bool) -> None:
        transfer = self._pending.pop(request, None)
        if transfer is not None:
            transfer.request = None
            transfer.state = "complete" if completed and transfer.valid_response else "failed"
            transfer.finished_at = time.monotonic()

    def request_finished(self, request: Request) -> None:
        self._finish(request, completed=True)

    def request_failed(self, request: Request) -> None:
        self._finish(request, completed=False)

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
        return RoadEventCoverage(state, len(required), loaded, pending, failed)
