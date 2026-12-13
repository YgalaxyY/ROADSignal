"""Early visual hints from trfe PNGs already fetched by each live map.

Only the ordinary screenshot and a public card can establish an event. No
images are persisted and no request is replayed if Chrome has evicted a body.
"""

import hashlib
import logging
import struct
from collections import Counter, deque
from dataclasses import dataclass
from time import monotonic

import cv2 as cv
import numpy as np
from playwright.sync_api import Error as PlaywrightError

from .road_event_tiles import RoadEventTile, fractional_row, tiles_covering


LOG = logging.getLogger(__name__)
SIDE = 256
PAD = 24
HINT_TTL = 8.0
DRAIN_SECONDS = 0.025


def _positions(points):
    """Local CSS pixels only. Never log response bodies or map URLs."""
    return ",".join(f"{x:.1f}:{y:.1f}" for x, y in points) or "-"


def _decode(data):
    if (len(data) > 2_097_152 or len(data) < 33 or not data.startswith(b"\x89PNG\r\n\x1a\n")
            or struct.unpack_from(">II", data, 16) not in ((256, 256), (512, 512), (1024, 1024))):
        raise ValueError("unexpected tile geometry")
    image = cv.imdecode(np.frombuffer(data, np.uint8), cv.IMREAD_UNCHANGED)
    if image is None or image.dtype != np.uint8:
        raise ValueError("unreadable tile")
    grey = image if image.ndim == 2 else cv.cvtColor(image, cv.COLOR_BGR2GRAY)
    if image.ndim == 3 and image.shape[2] == 4:
        # Transparent pixels in the renderer are frequently black.
        alpha = image[:, :, 3].astype(np.uint16)
        grey = ((grey * alpha + 242 * (255 - alpha)) // 255).astype(np.uint8)
    return cv.resize(grey, (SIDE, SIDE), interpolation=cv.INTER_AREA) if len(grey) != SIDE else grey


@dataclass
class _Image:
    revision: int
    version: str
    digest: bytes
    grey: np.ndarray


class _Camera:
    def __init__(self, name, tracker, profile, detector):
        self.name, self.tracker, self.detector = name, tracker, detector
        tracker.watch_images = tiles_covering(profile.overview, int(profile.camera.zoom))
        side = 2 ** int(profile.camera.zoom)
        self.cx = (profile.camera.longitude + 180) * side * SIDE / 360
        self.cy = fractional_row(profile.camera.latitude, side) * SIDE
        self.images = {}
        self.hints = {}
        self.layer = None
        self.counts = Counter()
        self.report_at = 0.0

    def _find(self, key, version):
        # Re-evaluate the seam from either side when the second half arrives.
        # Don't combine different layers or pixels from a previous navigation.
        patch = np.full((SIDE + 2 * PAD,) * 2, 242, np.uint8)
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                other = RoadEventTile(key.x + dx, key.y + dy, key.z)
                image = self.images.get(other)
                if (not image or image.version != version
                        or not self.tracker.is_current(other, image.revision)):
                    continue
                x, y = dx * SIDE + PAD, dy * SIDE + PAD
                left, top = max(x, 0), max(y, 0)
                right, bottom = min(x + SIDE, len(patch)), min(y + SIDE, len(patch))
                patch[top:bottom, left:right] = image.grey[top-y:bottom-y, left-x:right-x]
        return tuple((key.x * SIDE + h.x - PAD - self.cx, key.y * SIDE + h.y - PAD - self.cy)
                     for h in self.detector(patch)
                     if PAD // 2 <= h.x < SIDE + PAD * 1.5 and PAD // 2 <= h.y < SIDE + PAD * 1.5)

    def advance(self):
        key, transfer = self.tracker.ready_images.popitem(last=False)
        response, transfer.image = transfer.image, None
        self.hints.pop(key, None)
        if self.name != "city":
            # A freshly completed sector also deserves a screenshot when
            # the renderer supplies empty tiles or uses a different symbol.
            batch = self.tracker.inspect(self.tracker.watch_images)
            if batch.version and batch.revision:
                self.layer = batch.revision, batch.finished_at
        if response is None:
            self.images.pop(key, None)
            self.counts["empty"] += 1
            return
        try:
            data = response.body()
            if not self.tracker.is_current(key, transfer.revision):
                return
            digest = hashlib.blake2s(data, digest_size=16).digest()
            last = self.images.get(key)
            if last and digest == last.digest:
                self.images[key] = _Image(transfer.revision, transfer.version, digest, last.grey)
                self.counts["same"] += 1
                return
            grey = _decode(data)
            self.images[key] = _Image(transfer.revision, transfer.version, digest, grey)
            self.counts["changed"] += 1
            hits = self._find(key, transfer.version)
        except (PlaywrightError, ValueError, cv.error) as error:
            self.counts["errors"] += 1
            self.images.pop(key, None)
            if self.counts["errors"] == 1:
                LOG.warning("tile_image_unavailable view=%s error=%s", self.name, type(error).__name__)
            return
        if hits:
            detected = monotonic()
            self.counts["hits"] += len(hits)
            self.hints[key] = transfer.revision, transfer.finished_at, hits, detected
            LOG.info("tile_candidate view=%s version=%s revision=%d count=%d read_ms=%d center_offsets=%s",
                     self.name, transfer.version, transfer.revision, len(hits),
                     round(1000 * (detected - transfer.finished_at)), _positions(hits))

    def pending(self, now):
        self.hints = {key: value for key, value in self.hints.items()
                      if now - value[1] < HINT_TTL and self.tracker.is_current(key, value[0])}
        if self.layer:
            revision, finished = self.layer
            if (now - finished >= HINT_TTL
                    or revision != self.tracker.inspect(self.tracker.watch_images).revision):
                self.layer = None
        return bool(self.hints or self.layer)

    def match(self, snapshot, hits):
        if not self.pending(monotonic()):
            return set()
        if self.layer and self.layer[1] <= snapshot.captured_monotonic:
            self.layer = None
        box = snapshot.camera["capture_box_css"]
        matched = set()
        for key, (revision, finished, points, detected) in list(self.hints.items()):
            # A frame captured before the tile finished cannot verify this hint.
            if finished > snapshot.captured_monotonic:
                continue
            del self.hints[key]
            local = set()
            for hit in hits:
                if any(abs(x + box["width"] / 2 - hit.x) <= 8 and abs(y + box["height"] / 2 - hit.y) <= 8
                       for x, y in points):
                    local.add((hit.x, hit.y))
            matched.update(local)
            LOG.info("tile_comparison view=%s hits=%d matched=%d to_frame_ms=%d revision=%d "
                     "detection_to_frame_ms=%d frame=%s projected=%s visible=%s matched_positions=%s",
                     self.name, len(points), len(local), round(1000 * (snapshot.captured_monotonic - finished)),
                     revision, round(1000 * (snapshot.captured_monotonic - detected)), snapshot.observed_at,
                     _positions((x + box["width"] / 2, y + box["height"] / 2) for x, y in points),
                     _positions((hit.x, hit.y) for hit in hits), _positions(sorted(local)))
        return matched

    def report(self, now):
        if self.counts and now >= self.report_at:
            LOG.info("tile_detection view=%s changed=%d identical=%d empty=%d candidates=%d errors=%d",
                     self.name, *(self.counts[k] for k in ("changed", "same", "empty", "hits", "errors")))
            self.report_at = now + 30


class TileDetection:
    """Drain completed images in short fair slices on the Playwright owner thread."""

    def __init__(self, source, detector, sector):
        self.adapter = source.controller.adapter
        self.views = {"city": _Camera("city", self.adapter.road_event_tiles, source.profile, detector)}
        if sector is not None:
            for name, view in sector.views.items():
                tracker = getattr(self.adapter, f"{view.slot}_road_event_tiles")
                self.views[name] = _Camera(name, tracker, view.profile, view.detector)
        self.rotation = deque(self.views.values())

    def has_images(self):
        return any(view.tracker.ready_images for view in self.rotation)

    def poll(self):
        end = monotonic() + DRAIN_SECONDS
        while self.has_images() and monotonic() < end:
            view = self.rotation[0]
            self.rotation.rotate(-1)
            if view.tracker.ready_images:
                self.adapter.check_halted()
                view.advance()
                self.adapter.check_halted()
        now = monotonic()
        for view in self.rotation:
            view.report(now)

    def pending(self, name=None):
        now = monotonic()
        return any(v.pending(now) for v in self.rotation if name is None or v.name == name)

    def close(self):
        for view in self.rotation:
            view.tracker.watch_images = frozenset()
            view.tracker.ready_images.clear()
            view.images.clear()
