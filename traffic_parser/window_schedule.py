"""Cooperative, per-view scheduling on the single Playwright owner thread."""

import logging
from datetime import datetime, timedelta, timezone
from time import monotonic

from playwright.sync_api import Error as PlaywrightError

from .sector_card import SectorCardReader
from .yandex import ROAD_EVENT_MAX_AGE


LOG = logging.getLogger(__name__)


class WindowSchedule:
    def __init__(self, source, group, stop_event):
        self.source = source
        self.group = group
        self.stop_event = stop_event
        self.adapter = source.controller.adapter
        self.readers = {name: SectorCardReader(source) for name in group.views}
        self.adapter.independent_views = True
        LOG.info("window_schedule independent=%s per_view_interval_ms=%d",
                 ",".join(("city", *self.readers, "detail")), source.profile.min_interval_ms)

    def close(self):
        self.source.service_sector_idle = None
        for reader in self.readers.values():
            reader.reset()

    def _active(self):
        if self.stop_event is not None and self.stop_event.is_set():
            return False
        self.adapter.check_halted()
        if self.adapter.drain_vectors is not None:
            self.adapter.drain_vectors()
            self.adapter.check_halted()
        generation = self.source.road_event_generation or self.source.overview_refresh_generation
        return (generation is not None and len(self.source.coverage_ids) == 1
                and timedelta() <= datetime.now(timezone.utc) - generation <= ROAD_EVENT_MAX_AGE)

    def _read(self, view):
        reader = self.readers[view.name]
        if not reader.busy:
            return
        try:
            if reader.step(allow_action=True, stop_event=self.stop_event) == "failed":
                reader.reset()
                view.recover_reader()
        except PlaywrightError as error:
            self.adapter.check_halted()
            LOG.warning("sector_read_recovery view=%s error=%s", view.name, type(error).__name__)
            reader.reset()
            view.recover_reader()

    def advance(self):
        """Check each active card. Start at most one due load per city frame."""
        self.source.service_sector_idle = self.capture_idle
        for view in self.group.views.values():
            if self.readers[view.name].busy and self._active():
                self._read(view)
        if not self._active():
            return
        busy = {name for name, reader in self.readers.items()
                if reader.busy or self.source.tile_priority_pending(name)}
        now = monotonic()
        view = self.group._target(now, exclude=busy)
        if view is not None:
            before = self.adapter.last_window_action(view.slot)
            due = view.navigation_wait_since(now)
            if view.background.page is None:
                # Do not transfer a prior page's checked icons to its replacement.
                self.readers[view.name].reset()
            view.tick(allow_action=True, allow_frame=False, refresh_only=view.navigated_at is not None,
                      stop_event=self.stop_event)
            after = self.adapter.last_window_action(view.slot)
            if before != after:
                self.group._navigation_used(after, view)
                LOG.info("sector_window_action view=%s waited_s=%.2f", view.name, now - due if due else 0)
        self._capture(idle=False)

    def capture_idle(self, deadline):
        # A waiting frame is useful for local detection. No clicks or new
        # navigations during this time. Always yield first to vector signals.
        # A large district can spend 1.2 s in screenshot alone. Leave room
        # for checking the viewport twice, decoding and local detection.
        if deadline - monotonic() < 1.65 or self.source.tile_priority_pending("city"):
            return False
        try:
            return self._capture(idle=True)
        except (OSError, PlaywrightError, ValueError) as error:
            self.adapter.check_halted()
            LOG.warning("sector_idle_capture_failed error=%s", type(error).__name__)
            return False

    def _capture(self, *, idle):
        if not self._active():
            return False
        now = monotonic()
        due = [view for view in self.group._eligible() if view.navigated_at is not None
               and not self.readers[view.name].busy and now >= view.next_at]
        if not due:
            return False
        view = min(due, key=lambda v: (not self.source.tile_priority_pending(v.name), v.next_at))
        frame = view.tick(allow_action=False, allow_frame=True, stop_event=self.stop_event)
        if frame is not None:
            reader = self.readers[view.name]
            reader.observe(frame)
            reader.offer_pending(view.frame_is_current, first_only=view.navigation_wait_since(now) is not None)
            if not idle and reader.busy and self._active():
                self._read(view)
        return True
