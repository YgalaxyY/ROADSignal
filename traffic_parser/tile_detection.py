"""Early visual hints from trfe PNGs already fetched by each live map.

Pixels alone do not identify an event. No images are persisted and no
request is replayed if Chrome has evicted a body.
"""

import hashlib
import logging
import struct
from collections import Counter, deque
from dataclasses import dataclass
from datetime import datetime, timezone
from time import monotonic

import cv2 as cv
import numpy as np
from playwright.sync_api import Error as PlaywrightError

from .road_event_tiles import RoadEventTile, fractional_row, tiles_covering


LOG = logging.getLogger(__name__)
SIDE = 256
PAD = 24
HINT_TTL = 8.0
COMPARISON_TTL = 30.0
# Krasnodar LIVE, 13 Dec: relative to the center of the trfe glyph the
# displayed icon is 8.3–9.3 CSS px lower at z12 and 9.6 px lower at z13.
# No calibration for the center's z15 camera. Never change click coordinates.
ICON_OFFSET_Y = {12: 9, 13: 9}
MATCH_TOLERANCE = 8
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
    changed_edges: frozenset


def _changed_edges(last, grey):
    """Only a strip used in a neighbour's padding can change that patch."""
    strips = {-1: slice(0, PAD), 0: slice(None), 1: slice(-PAD, None)}
    return frozenset((dx, dy) for dx, x in strips.items() for dy, y in strips.items()
                     if (dx or dy) and (last is None or not np.array_equal(last.grey[y, x], grey[y, x])))


@dataclass
class _Hint:
    revision: int
    version: str
    finished: float
    detected: float
    detected_at: str
    points: tuple
    new_points: frozenset
    compared: bool = False

    def timely(self, now):
        # A map action may hold Playwright after the PNG finishes. Start the
        # short scheduling window when detection actually reports the icon,
        # but never promote a transfer older than the comparison window.
        return now - self.detected < HINT_TTL and now - self.finished < COMPARISON_TTL


def _near(point, other):
    return (abs(point[0] - other[0]) <= MATCH_TOLERANCE
            and abs(point[1] - other[1]) <= MATCH_TOLERANCE)


class _Camera:
    def __init__(self, name, tracker, profile, detector):
        self.name, self.tracker, self.detector = name, tracker, detector
        self.bounds = profile.overview
        tracker.watch_images = tiles_covering(profile.overview, int(profile.camera.zoom))
        side = 2 ** int(profile.camera.zoom)
        self.cx = (profile.camera.longitude + 180) * side * SIDE / 360
        self.cy = fractional_row(profile.camera.latitude, side) * SIDE
        self.offset_y = ICON_OFFSET_Y.get(int(profile.camera.zoom), 0)
        self.images = {}
        self.vector_outcomes = {}
        self.hints = {}
        # Keep the union of positions in two successive layers. A redraw
        # may be blank for several frames, even after transport completed.
        self.recent_layers = deque(maxlen=2)
        self.initial_empty = None
        self.first_reads = {}
        self.used = {}
        self.layer = None
        self.last_layer_revision = None
        self.counts = Counter()
        self.report_at = 0.0

    def _find(self, key, version, *, seams_only=False):
        # Re-evaluate the seam from either side when the second half arrives.
        # Don't combine different layers or pixels from a previous navigation.
        neighbours = {}
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                other = RoadEventTile(key.x + dx, key.y + dy, key.z)
                image = self.images.get(other)
                if image and image.version == version and self.tracker.is_current(other, image.revision):
                    neighbours[dx, dy] = image
        if seams_only:
            seams = [(dx, dy) for (dx, dy), image in neighbours.items() if (-dx, -dy) in image.changed_edges]
            if not seams:
                return ()
        patch = np.full((SIDE + 2 * PAD,) * 2, 242, np.uint8)
        for (dx, dy), image in neighbours.items():
            x, y = dx * SIDE + PAD, dy * SIDE + PAD
            left, top = max(x, 0), max(y, 0)
            right, bottom = min(x + SIDE, len(patch)), min(y + SIDE, len(patch))
            patch[top:bottom, left:right] = image.grey[top-y:bottom-y, left-x:right-x]

        def touches(position, direction):
            if not direction:
                return True
            edge = PAD if direction < 0 else PAD + SIDE
            return abs(position - edge) <= PAD // 2

        return tuple((key.x * SIDE + h.x - PAD - self.cx, key.y * SIDE + h.y - PAD - self.cy)
                     for h in self.detector(patch)
                     if PAD // 2 <= h.x < SIDE + PAD * 1.5 and PAD // 2 <= h.y < SIDE + PAD * 1.5
                     and (not seams_only or any(touches(h.x, dx) and touches(h.y, dy) for dx, dy in seams)))

    def advance(self):
        key, transfer = self.tracker.ready_images.popitem(last=False)
        response, transfer.image = transfer.image, None
        self.hints.pop(key, None)
        if self.name != "city":
            # A freshly completed sector also deserves a screenshot when
            # the renderer supplies empty tiles or uses a different symbol.
            batch = self.tracker.inspect(self.tracker.watch_images)
            if batch.version and batch.revision and batch.revision != self.last_layer_revision:
                self.layer = batch.revision, batch.finished_at
                self.last_layer_revision = batch.revision
        if response is None:
            self.images.pop(key, None)
            self.counts["empty"] += 1
            return
        try:
            read_started = monotonic()
            data = response.body()
            if not self.tracker.is_current(key, transfer.revision):
                return
            digest = hashlib.blake2s(data, digest_size=16).digest()
            last = self.images.get(key)
            if last and digest == last.digest:
                decode_started = None
                # The changed half may have arrived first, when this tile
                # was still from the old version. Reuse pixels and check
                # just those seams, without promoting old interior icons.
                edges = last.changed_edges if last.version == transfer.version else frozenset()
                self.images[key] = _Image(transfer.revision, transfer.version, digest, last.grey, edges)
                self.counts["same"] += 1
                hits = self._find(key, transfer.version, seams_only=True)
            else:
                decode_started = monotonic()
                grey = _decode(data)
                decoded = monotonic()
                self.images[key] = _Image(transfer.revision, transfer.version, digest, grey, _changed_edges(last, grey))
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
            detected_at = datetime.now(timezone.utc).isoformat()
            self.counts["hits"] += len(hits)
            points = tuple((x, y + self.offset_y) for x, y in hits)
            self.hints[key] = _Hint(transfer.revision, transfer.version, transfer.finished_at,
                                    detected, detected_at, points, frozenset(p for p in points if self._new_position(p)))
            decode_times = {} if decode_started is None else dict(decode_started_at=decode_started, decoded_at=decoded)
            fields = transfer.timing.fields(read_started_at=read_started, **decode_times)
            LOG.info("tile_candidate view=%s version=%s revision=%d count=%d read_ms=%d center_offsets=%s "
                     "offset_y=%d detected_at=%s tile=%d/%d/%d last_vector=%s reused=%s %s",
                     self.name, transfer.version, transfer.revision, len(hits),
                     round(1000 * (detected - transfer.finished_at)), _positions(hits), self.offset_y, detected_at,
                     key.z, key.x, key.y, self.vector_outcomes.get(key, "unread"),
                     decode_started is None, " ".join(f"{k}={v}" for k, v in fields.items()))

    def _new_position(self, point):
        # A first load establishes a reference. A repaint of a tile with
        # several icons must not promote all of its already visible markers.
        return bool(self.recent_layers) and not any(
            _near(point, old) for _, layer in self.recent_layers for old in layer)

    def mark_used(self, position):
        """Consume the ordering hint at click time, including on a failed read."""
        self.used[position] = monotonic()
        for pos in tuple(self.first_reads):
            if _near(pos, position):
                del self.first_reads[pos]

    def _remember_frame(self, version, revisions, offsets):
        if not self.recent_layers and not offsets:
            # Do not promote startup icons after a blank first paint. An
            # empty reference must stay unchanged for a full hint interval.
            if self.initial_empty is None or self.initial_empty[0] != revisions:
                self.initial_empty = revisions, monotonic()
                return
            if monotonic() - self.initial_empty[1] < HINT_TTL:
                return
        if not self.recent_layers or self.recent_layers[-1][0] != version:
            self.recent_layers.append((version, set()))
        self.recent_layers[-1][1].update(offsets)

    def _expire(self, now):
        # Keep passive comparisons longer than scheduling priority. The
        # browser can finish a transfer long before the first usable frame.
        self.hints = {key: hint for key, hint in self.hints.items()
                      if now - hint.detected < COMPARISON_TTL and self.tracker.is_current(key, hint.revision)}

    def pending(self, now):
        self._expire(now)
        if self.layer:
            revision, finished = self.layer
            if (now - finished >= HINT_TTL
                    or revision != self.tracker.inspect(self.tracker.watch_images).revision):
                self.layer = None
        return bool(self.layer) or any(
            hint.timely(now) and not hint.new_points.isdisjoint(hint.points)
            for hint in self.hints.values())

    def match(self, snapshot, hits, *, version, revisions):
        now = monotonic()
        self._expire(now)
        if self.layer and self.layer[1] <= snapshot.captured_monotonic:
            self.layer = None
        box = snapshot.camera["capture_box_css"]
        cx, cy = box["width"] / 2, box["height"] / 2
        visible = {(hit.x, hit.y) for hit in hits}
        coverage = self.tracker.inspect(self.tracker.watch_images)
        full = (coverage.state == "complete" and coverage.version == version
                and coverage.revision == revisions)
        self.used = {pos: at for pos, at in self.used.items() if now - at < COMPARISON_TTL}
        unread = {pos for pos in visible if not any(_near(pos, old) for old in self.used)}
        current = [(key, hint) for key, hint in self.hints.items()
                   if hint.version == version and hint.revision in revisions
                   and hint.detected <= snapshot.captured_monotonic]
        current.sort(key=lambda item: item[1].detected)
        # The same glyph may straddle two tiles. Compare it only once,
        # attributing the sighting to the earliest still-current detection.
        owners = {}
        for key, hint in current:
            for point in hint.points:
                owners.setdefault(point, key)
        projected = {p: (p[0] + cx, p[1] + cy) for p in owners}
        matches = {p: [pos for pos in visible if _near(xy, pos)] for p, xy in projected.items()}
        contenders = Counter(pos for options in matches.values() for pos in options)
        # A browser action may still be cooling down when the first matching
        # frame arrives. Carry only the ordering hint across consecutive
        # frames of the same tile, never an identity or a click coordinate.
        # A local sector observation cannot prove that other positions
        # disappeared. Only a full view replaces its ordering history.
        if full:
            self.first_reads = {pos: proof for pos, proof in self.first_reads.items()
                                if pos in unread and proof[0] == version
                                and (proof[1] == revisions or proof[1] in revisions)
                                and now - proof[2] < COMPARISON_TTL}
        priority = set(self.first_reads) if full else set()
        for key, hint in current:
            del self.hints[key]
            local = set()
            points = [p for p in hint.points if owners[p] == key]
            if not points:
                continue
            missing = []
            ambiguous = 0
            for point in points:
                options = matches[point]
                if not options:
                    missing.append(point)
                elif len(options) != 1 or contenders[options[0]] != 1:
                    ambiguous += 1
                else:
                    local.add(options[0])
                    if (hint.timely(now) and point in hint.new_points and options[0] in unread
                            and options[0] not in self.first_reads and self._new_position(point)):
                        priority.add(options[0])
                        self.first_reads[options[0]] = (version, hint.revision, hint.detected)
            # A verified layer can still be blank while Chrome paints it.
            # Permit just one further comparison of the missing positions.
            retry = bool(missing and not hint.compared)
            LOG.info("tile_comparison view=%s hits=%d matched=%d to_frame_ms=%d revision=%d "
                     "detection_to_frame_ms=%d frame=%s projected=%s visible=%s matched_positions=%s "
                     "version=%s detected_at=%s ambiguous=%d retry=%s priority_positions=%s",
                     self.name, len(points), len(local), round(1000 * (snapshot.captured_monotonic - hint.finished)),
                     hint.revision, round(1000 * (snapshot.captured_monotonic - hint.detected)), snapshot.observed_at,
                     _positions(projected[p] for p in points), _positions(sorted(visible)), _positions(sorted(local)),
                     version, hint.detected_at, ambiguous, retry, _positions(sorted(local & priority)))
            if retry:
                hint.points = tuple(missing)
                hint.compared = True
                self.hints[key] = hint
        if full:
            # Chrome can render before the PNG queue drains. Give a genuinely
            # new screen position the same bounded first read immediately.
            # Only actual hits qualify. Never invent identity or a click from
            # a projected point, or renew the deadline on a repeat frame.
            offsets = {pos: (pos[0] - cx, pos[1] - cy) for pos in visible}
            fresh = {pos for pos in unread - priority if self._new_position(offsets[pos])
                     and not any(other != pos and _near(pos, other) for other in visible)}
            if fresh:
                for pos in fresh:
                    self.first_reads[pos] = (version, revisions, now)
                priority.update(fresh)
                LOG.info("frame_first_priority view=%s version=%s frame=%s positions=%s",
                         self.name, version, snapshot.observed_at, _positions(sorted(fresh)))
            self._remember_frame(version, revisions, offsets.values())
        return priority

    def report(self, now):
        vectors = self.tracker.vector_counts
        if (self.counts or vectors) and now >= self.report_at:
            LOG.info("tile_detection view=%s changed=%d identical=%d empty=%d candidates=%d errors=%d "
                     "vector_counts=%s", self.name,
                     *(self.counts[k] for k in ("changed", "same", "empty", "hits", "errors")),
                     ",".join(f"{name}:{count}" for name, count in sorted(vectors.items())) or "-")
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
        self.vectors = None

    def enable_vectors(self, vectors):
        self.vectors = vectors
        for view in self.rotation:
            view.tracker.watch_vectors = True
        self.adapter.drain_vectors = self.drain_vectors

    def drain_vectors(self):
        """Bounded positive-only work while Chrome is painting a map.

        Stay on the Playwright owner thread and outside network callbacks.
        No refresh, interaction, screenshot or negative observation here.
        """
        self.adapter.check_halted()
        if not self.vectors or not self.vectors.ready():
            return
        deadline = monotonic() + DRAIN_SECONDS
        while any(view.tracker.ready_vectors for view in self.rotation) and monotonic() < deadline:
            view = self.rotation[0]
            self.rotation.rotate(-1)
            if view.tracker.ready_vectors:
                self.adapter.check_halted()
                self.vectors.receive(view)
        if self.vectors.waiting:
            page = self.adapter.page
            if page is None or page.is_closed() or page.url == "about:blank":
                return
            self.adapter.check_access(page)
            self.vectors.flush()

    def has_images(self):
        return any(view.tracker.ready_vectors or view.tracker.ready_images for view in self.rotation)

    def poll(self):
        end = monotonic() + DRAIN_SECONDS
        while self.has_images() and monotonic() < end:
            view = self.rotation[0]
            self.rotation.rotate(-1)
            if self.vectors and view.tracker.ready_vectors:
                self.adapter.check_halted()
                self.vectors.receive(view)
                self.adapter.check_halted()
            elif view.tracker.ready_images:
                self.adapter.check_halted()
                view.advance()
                self.adapter.check_halted()
        if self.vectors and self.vectors.waiting:
            self.vectors.flush()
        now = monotonic()
        for view in self.rotation:
            view.report(now)

    def pending(self, name=None):
        now = monotonic()
        return any(v.pending(now) for v in self.rotation if name is None or v.name == name)

    def close(self):
        if self.vectors is not None:
            self.adapter.drain_vectors = None
        for view in self.rotation:
            view.tracker.watch_vectors = False
            view.tracker.clear_vectors()
            view.tracker.watch_images = frozenset()
            view.tracker.ready_images.clear()
            view.images.clear()
        self.vectors = None
