"""Keep a bounded local record of full LIVE city or sector frames for comparisons."""

import json
import logging
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from queue import Empty, Full, Queue
from threading import Event, Thread
from zipfile import ZIP_STORED, ZipFile

from experiments.traffic_canvas.probe import trfev_from_url


LOG = logging.getLogger(__name__)
CONTROL_INTERVAL_SECONDS = 60
MAX_FILES = 512
MAX_BYTES = 256 * 1024 * 1024
MAX_SECTOR_BYTES = 64 * 1024 * 1024
MAX_PNG_BYTES = 8 * 1024 * 1024


@dataclass(frozen=True)
class CityFrame:
    png: bytes
    data: dict
    positions: tuple


class CityOverviewArchive:
    def __init__(self, parser_path, sector=None):
        if sector is not None and sector not in ("center", "west", "east", "north", "south"):
            raise ValueError("Неизвестный участок для архива кадров.")
        parser_path = Path(parser_path)
        self.directory = parser_path.with_name(f"{parser_path.stem}-overview-frames")
        if sector is not None:
            self.directory /= sector
        self.max_bytes = MAX_SECTOR_BYTES if sector else MAX_BYTES
        self.zooms = (13, 14, 15) if sector else (11, 12)
        self.sector = sector
        self.marker_log = f"sector_marker_positions sector={sector}" if sector else "city_marker_positions"
        self.log_context = f" sector={sector}" if sector else ""
        self.previous = None
        self.last_queued_at = None
        self.skipped_enqueues = 0
        self.oversized_frames = 0
        self.queue = Queue(maxsize=1 if sector else 3)
        self.stopping = Event()
        self.files = None
        self.total_bytes = 0
        self.writer = Thread(target=self._write_loop, name=f"{sector or 'city'}-overview-archive", daemon=True)
        self.writer.start()

    def observe(self, snapshot, area_id, generation, layer, candidates, selected):
        camera = snapshot.camera or {}
        if (not snapshot.png or not snapshot.observed_at or snapshot.captured_monotonic is None
                or not snapshot.application_ready or snapshot.data_freshness != "confirmed"
                or generation is None or not layer or layer.get("state") != "complete"
                or camera.get("zoom") not in self.zooms or not camera.get("overview_projection_verified")
                or trfev_from_url(camera.get("url", ""))):
            return
        if len(snapshot.png) > MAX_PNG_BYTES:
            self.oversized_frames += 1
            return

        markers = [{"x": hit.x, "y": hit.y, "width": hit.width, "height": hit.height, "score": hit.score}
                   for hit in candidates]
        previous = self.previous
        frame = CityFrame(snapshot.png, {
            "observed_at": snapshot.observed_at, "area_id": area_id, "generation": generation.isoformat(),
            "capture_started_monotonic": snapshot.captured_monotonic,
            "previous_full_observed_at": previous.data["observed_at"] if previous else None,
            "camera": {key: camera.get(key) for key in ("center", "zoom", "viewport", "capture_box_css",
                                                        "device_pixel_ratio")},
            "view_checks": {key: camera.get(key) for key in ("application_ready", "layer_enabled",
                                                             "overview_projection_verified", "flat")},
            "road_event_layer": {key: layer.get(key) for key in ("state", "version", "transport_revision",
                                                                 "loaded", "required", "pending", "failed")},
            "candidates_css": markers, "selected_candidates_css": [{"x": hit.x, "y": hit.y} for hit in selected],
        }, tuple(sorted((hit.x, hit.y) for hit in candidates)))
        self.previous = frame
        changes = []
        if previous:
            if frame.data["area_id"] != previous.data["area_id"] or frame.data["camera"] != previous.data["camera"]:
                changes.append("geometry")
            if frame.data["generation"] != previous.data["generation"]:
                changes.append("generation")
            if frame.positions != previous.positions:
                changes.append("candidates")
            if frame.data["selected_candidates_css"] != previous.data["selected_candidates_css"]:
                changes.append("selection")
        if (previous is None or "geometry" in changes or "candidates" in changes or selected):
            # The bounded PNG archive rotates quickly on busy days. Retain the
            # observed pixel changes in the normal log, without inferring identity.
            LOG.info("%s frame=%s layer=%s zoom=%s visible=%s selected=%s",
                     self.marker_log, snapshot.observed_at, generation.isoformat(), camera["zoom"],
                     ",".join(f"{x}:{y}" for x, y in frame.positions) or "-",
                     ",".join(f"{hit.x}:{hit.y}" for hit in selected) or "-")
        if self.sector and changes == ["generation"]:
            # At a normal minute rollover with identical geometry and icons
            # one full frame suffices. Keep both sides of any visible change.
            batch = ((frame, changes),)
        elif changes:
            batch = ((previous, ["before_change"]), (frame, changes))
        elif self.last_queued_at is None:
            batch = ((frame, ["first_frame"]),)
        elif (self.skipped_enqueues or self.oversized_frames
              or snapshot.captured_monotonic - self.last_queued_at >= CONTROL_INTERVAL_SECONDS):
            batch = ((frame, ["control"]),)
        else:
            return
        try:
            self.queue.put_nowait((batch, self.skipped_enqueues, self.oversized_frames))
        except Full:
            self.skipped_enqueues += 1
        else:
            self.skipped_enqueues = 0
            self.oversized_frames = 0
            self.last_queued_at = snapshot.captured_monotonic

    def close(self):
        self.stopping.set()
        self.writer.join(timeout=2)
        if self.writer.is_alive():
            LOG.warning("city_frame_archive_shutdown_pending%s queued_batches=%d", self.log_context, self.queue.qsize())
        if self.skipped_enqueues or self.oversized_frames:
            LOG.warning("city_frame_archive_skipped%s queue_full=%d oversized=%d",
                        self.log_context, self.skipped_enqueues, self.oversized_frames)

    def _write_loop(self):
        write_errors = skipped_enqueues = oversized_frames = 0
        while not self.stopping.is_set() or not self.queue.empty():
            try:
                batch, skipped, oversized = self.queue.get(timeout=0.25)
            except Empty:
                continue
            skipped_enqueues += skipped
            oversized_frames += oversized
            if skipped or oversized:
                LOG.warning("city_frame_archive_skipped%s queue_full=%d oversized=%d",
                            self.log_context, skipped, oversized)
            for frame, reasons in batch:
                try:
                    saved = self._save(frame, reasons, {
                        "write_errors_since_previous_save": write_errors,
                        "skipped_enqueues_since_previous_save": skipped_enqueues,
                        "oversized_frames_since_previous_save": oversized_frames,
                    })
                except (OSError, ValueError, TypeError) as error:
                    self.files = None
                    write_errors += 1
                    LOG.warning("city_frame_archive_write_failed%s error=%s", self.log_context, type(error).__name__)
                else:
                    if saved:
                        write_errors = skipped_enqueues = oversized_frames = 0

    def _save(self, frame, reasons, counters):
        if self.files is None:
            self.directory.mkdir(parents=True, exist_ok=True)
            self.files = deque((path, path.stat().st_size) for path in sorted(self.directory.glob("city-*.zip")))
            self.total_bytes = sum(size for _, size in self.files)
        observed = datetime.fromisoformat(frame.data["observed_at"]).astimezone(timezone.utc)
        target = self.directory / f"city-{observed:%Y%m%dT%H%M%S%fZ}-z{int(frame.data['camera']['zoom'])}.zip"
        if target.exists():
            return False
        partial = self.directory / ".city-frame-writing.tmp"
        try:
            with ZipFile(partial, "w", compression=ZIP_STORED) as archive:
                archive.writestr("frame.png", frame.png)
                archive.writestr("frame.json", json.dumps({**frame.data, "saved_for": reasons, **counters},
                                                          ensure_ascii=False))
            size = partial.stat().st_size
            if size > self.max_bytes:
                raise ValueError("Frame archive exceeds the storage limit.")
            while self.files and (len(self.files) >= MAX_FILES or self.total_bytes + size > self.max_bytes):
                oldest, old_size = self.files[0]
                oldest.unlink(missing_ok=True)
                self.files.popleft()
                self.total_bytes -= old_size
            partial.replace(target)
            self.files.append((target, size))
            self.total_bytes += size
        finally:
            partial.unlink(missing_ok=True)
        return True
