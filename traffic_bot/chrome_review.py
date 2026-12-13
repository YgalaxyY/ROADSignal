"""One bounded Chrome restart experiment. Only one map navigation per minute."""

import argparse
import logging
import sqlite3
import time
from contextlib import ExitStack, closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from playwright.sync_api import Error as PlaywrightError, sync_playwright

from experiments.traffic_canvas.core import SourceHalted
from traffic_parser.browser import NavigationHTTPError
from traffic_parser.live_profile import LiveProfile
from traffic_parser.road_event_tiles import tiles_covering
from traffic_parser.vector_alerts import VectorAlerts

from .__main__ import PollingInUse, check_owner_database, polling_lock, settings
from .city_live import CITY_PROFILES, pilot_supervisor
from .live import LiveMapAdapter
from .storage import TelegramStore


LOG = logging.getLogger(__name__)
PROBE_SECOND = 18
MAX_MAP_SECONDS = 15


class PilotGuard(TelegramStore):
    """Use the existing pilot schema without migrations or any delivery operations."""

    def __init__(self, path, reader):
        self.path = path
        self.reader = reader
        self.stop_file = pilot_supervisor(path).stop_file

    def allowed(self):
        if self.stop_file.exists():
            return False
        try:
            row = self.reader.execute("SELECT live_restriction FROM telegram_settings WHERE slot=1").fetchone()
        except sqlite3.Error:
            return False
        return row == (None,)


def observe(context, page, adapter, end):
    """Drain positive vector objects. No clicks, delivery, storage of events or absence checks."""
    profile, guard = adapter.profile, adapter.store
    adapter.validate_permit(profile.authorize())
    adapter.configure_context(context)
    adapter.open(page, MAX_MAP_SECONDS * 1000)
    tracker = adapter.road_event_tiles
    tracker.watch_vectors = True
    tracker.watch_images = tiles_covering(profile.overview, int(profile.camera.zoom))
    view = SimpleNamespace(name="probe", tracker=tracker, vector_outcomes={})
    source = SimpleNamespace(controller=SimpleNamespace(adapter=adapter))
    vectors = VectorAlerts(source, None, None, None, None, None)

    def gate(route):
        # Playwright dispatches the last registered route first.
        if not adapter.blocked and not guard.allowed():
            adapter.halt("Пилот остановлен или состояние доступа недоступно.")
        if adapter.blocked or time.monotonic() >= end:
            route.abort()
        else:
            route.fallback()

    context.route("**/*", gate)
    try:
        if not guard.allowed():
            raise SourceHalted("Пилот остановлен или доступ ограничен.")
        context.set_offline(False)
        context.set_default_timeout(max(1, int(1000 * (end - time.monotonic()))))
        LOG.info("probe_navigate zoom=%s", profile.camera.zoom)
        adapter.set_view(page, profile.camera)
        while time.monotonic() < end:
            if not guard.allowed():
                raise SourceHalted("Пилот остановлен или доступ ограничен.")
            adapter.check_access(page)
            while tracker.ready_vectors and time.monotonic() < end:
                adapter.check_halted()
                vectors.receive(view)
                vectors.waiting.clear()
            if tracker.watch_images and tracker.watch_images.issubset(view.vector_outcomes):
                break
            page.wait_for_timeout(100)
        adapter.check_access(page)
    except (PlaywrightError, NavigationHTTPError) as error:
        LOG.warning("probe_failed error=%s", type(error).__name__)
        adapter.check_halted()
    LOG.info("probe_finished tiles=%d expected=%d errors=%d layer=%s",
             len(view.vector_outcomes), len(tracker.watch_images), vectors.errors, bool(vectors.last_layer))


def review(chromium, directory, profile, guard, seconds):
    width, height = profile.overview_viewport
    started = time.monotonic()
    end = started + seconds
    first_slot = int(time.time())
    last_slot = last_probe = -1
    launches = probes = 0
    try:
        while time.monotonic() < end:
            now = time.time()
            slot = int(now)
            if slot <= last_slot or slot >= first_slot + seconds:
                delay = 1 if slot >= first_slot + seconds else min(1, last_slot + 1 - now)
                time.sleep(min(delay, max(0, end - time.monotonic())))
                continue
            if guard and not guard.allowed():
                raise SourceHalted("Пилот остановлен или доступ ограничен.")
            last_slot = slot
            live = (guard is not None and PROBE_SECOND <= slot % 60 <= PROBE_SECOND + 2
                    and slot // 60 > last_probe and end - time.monotonic() >= MAX_MAP_SECONDS)
            before = time.monotonic()
            context = chromium.launch_persistent_context(
                directory, channel="chrome", headless=True, offline=True, timeout=10_000,
                args=["--lang=ru", "--accept-lang=ru-RU,ru"], locale="ru-RU", timezone_id="Europe/Moscow",
                service_workers="block", viewport={"width": width, "height": height},
                color_scheme="light", device_scale_factor=1,
            )
            opened = time.monotonic()
            launches += 1
            adapter = None
            try:
                if len(context.pages) != 1 or context.pages[0].url != "about:blank":
                    raise SourceHalted("При запуске тестового Chrome ожидалась одна пустая вкладка.")
                if live:
                    probes += 1
                    last_probe = slot // 60
                    adapter = LiveMapAdapter(profile, None, guard)
                    observe(context, context.pages[0], adapter, min(end, opened + MAX_MAP_SECONDS))
            finally:
                try:
                    context.close()
                finally:
                    LOG.info("chrome_restart live=%s startup_ms=%d total_ms=%d slot=%d", live,
                             round(1000 * (opened - before)), round(1000 * (time.monotonic() - before)), slot)
                    if adapter is not None:
                        adapter.persist_restriction()
                        adapter.check_halted()
    finally:
        LOG.info("review_finished launches=%d probes=%d skipped_slots=%d elapsed_s=%.2f", launches, probes,
                 max(0, int(time.time()) - first_slot - launches), time.monotonic() - started)


def main():
    parser = argparse.ArgumentParser(description="До часа измерений Chrome. Сетевой замер только раз в минуту.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--offline", action="store_true", help="Только перезапуски пустой вкладки без доступа к карте.")
    mode.add_argument("--owner-pilot-db", type=Path, help="Существующая база активного пилота владельца.")
    parser.add_argument("--log", type=Path, required=True, help="Отдельный журнал измерений.")
    parser.add_argument("--seconds", type=int, default=3600)
    args = parser.parse_args()
    if not 1 <= args.seconds <= 3600:
        parser.error("Допустимая длительность от 1 до 3600 секунд.")
    if args.log.suffix != ".log":
        parser.error("Укажите отдельный файл с расширением .log.")
    profile = LiveProfile.load(Path(CITY_PROFILES[12]))
    if not profile.blocked_selector:
        profile = replace(profile, blocked_selector='form[action*="captcha" i], iframe[src*="captcha" i], .CheckboxCaptcha')
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s",
                        handlers=[logging.FileHandler(args.log, encoding="utf-8")])
    try:
        with ExitStack() as stack:
            stack.enter_context(polling_lock("chrome-review"))
            guard = None
            if not args.offline:
                database = args.owner_pilot_db.resolve()
                check_owner_database(database, int(settings(Path(".env"))["TELEGRAM_ADMIN_ID"]))
                reader = stack.enter_context(closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=.5)))
                guard = PilotGuard(database, reader)
                if not guard.allowed():
                    raise SourceHalted("Пилот остановлен или доступ ограничен.")
            directory = stack.enter_context(TemporaryDirectory(prefix="roadsignal-review-", ignore_cleanup_errors=True))
            playwright = stack.enter_context(sync_playwright())
            LOG.info("review_started seconds=%d offline=%s probe_second=%d", args.seconds, args.offline, PROBE_SECOND)
            review(playwright.chromium, directory, profile, guard, args.seconds)
    except SourceHalted as error:
        LOG.error("review_stopped reason=%s", error)
        return 3
    except (PollingInUse, sqlite3.Error, OSError, PlaywrightError, ValueError) as error:
        LOG.error("review_stopped reason=%s", type(error).__name__)
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
