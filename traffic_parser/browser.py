"""Shared Chromium lifecycle, map capture and geometry."""

import logging
import math
import re
import sys
import time
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timezone

from playwright.sync_api import Error as PlaywrightError, sync_playwright
from playwright.sync_api import TimeoutError as PlaywrightTimeout


LOG = logging.getLogger(__name__)


class NavigationHTTPError(PlaywrightError):
    def __init__(self, status):
        self.status = status
        super().__init__(f"Карта недоступна. HTTP {status}.")


def network_error_code(message):
    code = re.search(r"\bnet::ERR_[A-Z0-9_]+\b", message or "")
    return code[0] if code else None


class Measurements:
    def reset(self):
        self.values = {}
        self.started = time.perf_counter()

    def measure(self, name, function, *args, **kwargs):
        started = time.perf_counter()
        try:
            return function(*args, **kwargs)
        finally:
            elapsed = (time.perf_counter() - started) * 1000
            self.values[name] = self.values.get(name, 0) + elapsed

    def report(self):
        return {name: round(value, 2) for name, value in self.values.items()} | {
            "total": round((time.perf_counter() - self.started) * 1000, 2),
        }


@dataclass(frozen=True)
class ViewSnapshot:
    available: bool
    camera: dict | None = None
    view: dict | None = None
    png: bytes | None = None
    error: str | None = None
    observed_at: str | None = None
    source_state: str = "unavailable"
    application_ready: bool | None = None
    data_freshness: str = "not_applicable"
    captured_monotonic: float | None = None


class BrowserController:
    def __init__(self, context, adapter, timeout_ms, diagnostics):
        self.context = context
        self.adapter = adapter
        self.timeout_ms = timeout_ms
        self.diagnostics = diagnostics
        self.page = None
        self.reload_required = True

    def reset(self):
        if self.page is not None and not self.page.is_closed():
            self.page.close()
        self.page = self.context.new_page()
        self.region = self.adapter.open(self.page, self.timeout_ms)
        self.reload_required = False

    def capture(self, patch, timings, reset=False, *, current_view=False):
        application_ready = None
        check_access = getattr(self.adapter, "check_access", None)
        data_freshness = getattr(self.adapter, "data_freshness", "not_applicable")
        try:
            if reset or self.reload_required or self.page is None or self.page.is_closed():
                if current_view:
                    return ViewSnapshot(False, error="MapViewUnavailable", data_freshness=data_freshness)
                timings.measure("navigation", self.reset)
            if not current_view:
                timings.measure("set_view", self.adapter.set_view, self.page, patch)
            timings.measure("readiness", self.adapter.wait_ready, self.page, self.timeout_ms)
            application_ready = True
            available, camera, view = timings.measure("camera", self.adapter.inspect, self.page)
            application_ready = camera.get("application_ready", application_ready)
            camera["url"] = self.page.url
            png = None
            captured_monotonic = None
            if available or self.diagnostics:
                timings.measure("geometry", self.region.scroll_into_view_if_needed, timeout=self.timeout_ms)
                box = timings.measure("geometry", self.region.bounding_box, timeout=self.timeout_ms)
                if box is None:
                    return ViewSnapshot(False, camera, view, error="MapRegionHidden", source_state="error",
                                        application_ready=application_ready, data_freshness=data_freshness)
                camera["capture_box_css"] = box
                captured_monotonic = time.monotonic()
                png = timings.measure("capture", self.region.screenshot, scale="css", timeout=self.timeout_ms)
            if check_access is not None:
                check_access(self.page)
            captured = datetime.now(timezone.utc).isoformat() if available else None
            return ViewSnapshot(available, camera, view, png, observed_at=captured,
                                source_state="ready" if available else "unavailable",
                                application_ready=application_ready, data_freshness=data_freshness,
                                captured_monotonic=captured_monotonic)
        except PlaywrightError as error:
            if check_access is not None:
                self.adapter.check_halted()
                if self.page is not None and self.adapter.allowed_page(self.page.url):
                    check_access(self.page)
                    with suppress(PlaywrightError):
                        application_ready = self.adapter.application_ready(self.page)
            self.reload_required = True
            png = None
            if self.diagnostics and self.page is not None and not self.page.is_closed():
                with suppress(PlaywrightError):
                    png = timings.measure("capture_error", self.page.screenshot, scale="css", timeout=self.timeout_ms)
                if check_access is not None:
                    self.adapter.check_halted()
            if isinstance(error, NavigationHTTPError):
                name = f"HTTP {error.status}"
            elif isinstance(error, PlaywrightTimeout):
                name = "TimeoutError"
            else:
                name = network_error_code(str(error)) or "PlaywrightError"
            return ViewSnapshot(False, png=png, error=name,
                                source_state="loading" if isinstance(error, PlaywrightTimeout) else "error",
                                application_ready=application_ready, data_freshness=data_freshness)

    def read_card(self, x, y, timeout_ms, *, snapshot=None, before_close=None, keep_open=None, previous_reply=None,
                  defer_failed_close=False):
        options = {key: value for key, value in (("before_close", before_close), ("keep_open", keep_open),
                                                 ("previous_reply", previous_reply)) if value is not None}
        if defer_failed_close:
            options["defer_failed_close"] = True
        if snapshot is None:
            return self.adapter.read_card(self.page, self.region, x, y, timeout_ms, **options)
        return self.adapter.read_card(self.page, self.region, x, y, timeout_ms,
                                      camera_matches=lambda: self.camera_matches(snapshot), **options)

    def camera_matches(self, snapshot):
        if self.reload_required or self.page is None or self.page.is_closed():
            return False
        available, camera, view = self.adapter.inspect(self.page)
        if not (available and view == snapshot.view and camera["viewport"] == snapshot.camera["viewport"]
                and camera.get("flat") == snapshot.camera.get("flat")):
            return False
        box = self.region.bounding_box(timeout=self.timeout_ms)
        expected = snapshot.camera.get("capture_box_css")
        return bool(box and expected and all(
            math.isclose(box[key], expected[key], abs_tol=0.01) for key in ("width", "height")
        ))


@contextmanager
def open_controller(channel, width, height, timeout_ms, diagnostics=False, *, headless=True, theme="light",
                    device_pixel_ratio=1, adapter=None, live_permit=None):
    if adapter is None:
        from .canvas import SceneAdapter

        adapter = SceneAdapter(theme)
    if live_permit is not None:
        adapter.validate_permit(live_permit)
    # On Windows, Chrome can leave a protected cache directory in its temporary profile.
    # Playwright's driver has a shutdown deadline when its pipe closes, unlike Browser.close().
    driver_shutdown = live_permit is not None and sys.platform == "win32" and channel == "chrome"
    browser_args = ["--lang=ru", "--accept-lang=ru-RU,ru"] if live_permit is not None and channel == "chrome" else []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=channel, timeout=10_000, headless=headless, args=browser_args)
        try:
            context = browser.new_context(
                viewport={"width": width, "height": height}, device_scale_factor=device_pixel_ratio,
                color_scheme=theme, service_workers="block",
                locale="ru-RU" if live_permit is not None else None,
                timezone_id="Europe/Moscow" if live_permit is not None else None,
            )
            try:
                context.set_default_timeout(timeout_ms)
                if live_permit is None:
                    context.route(re.compile(r"^https?://"), lambda route: route.abort())
                    context.route_web_socket("**/*", lambda socket: socket.close())
                else:
                    adapter.configure_context(context)
                yield BrowserController(context, adapter, timeout_ms, diagnostics)
            finally:
                context.close()
        finally:
            if driver_shutdown:
                LOG.info("browser_driver_shutdown_started channel=%s", channel)
            else:
                browser.close()
    if driver_shutdown:
        LOG.info("browser_driver_shutdown_completed channel=%s", channel)


def resolve_location(x, y, *, verified=None, projected=None, estimate=None):
    for provider in (verified, projected, estimate):
        if provider is not None and (location := provider(x, y)) is not None:
            return location
    return None


def click_point(box, viewport, x, y):
    if not (0 <= x < box["width"] and 0 <= y < box["height"]):
        raise ValueError("Точка вне снимка карты.")
    client_x, client_y = box["x"] + x, box["y"] + y
    if not (0 <= client_x < viewport["width"] and 0 <= client_y < viewport["height"]):
        raise ValueError("Точка карты находится вне viewport.")
    return client_x, client_y
