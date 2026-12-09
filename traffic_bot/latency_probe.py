"""Measure a controlled road event through the map reader and the Telegram queue."""

import argparse
import asyncio
import json
import time
from contextlib import AsyncExitStack
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from urllib.parse import urlencode
from uuid import uuid4

from playwright.sync_api import Error as BrowserError
from telegram import Bot
from telegram.error import TelegramError

from experiments.traffic_canvas.core import CycleConfig
from experiments.traffic_canvas.probe import decode_image
from traffic_parser.__main__ import run
from traffic_parser.browser import Measurements, open_controller
from traffic_parser.city_boundary import CityBoundary
from traffic_parser.live_profile import LiveProfile
from traffic_parser.road_event_tiles import ROAD_EVENT_TILE_HOST, tiles_covering
from traffic_parser.yandex import YandexMapAdapter, YandexMapsSource

from .__main__ import settings
from .bot import telegram_id
from .delivery import Delivery
from .live import LiveDeliveryQueue
from .storage import TelegramStore


ROOT = Path(__file__).resolve().parents[1]
TARGET = "latency-probe-dtp"
PRIMER = "latency-probe-existing"
TARGET_SECONDS = 30


def make_fixture(profile, scenario):
    version = datetime.now(timezone.utc).strftime("%Y.%m.%d.%H.%M.%S")
    urls = {
        f"https://{ROAD_EVENT_TILE_HOST}/tile?" + urlencode({
            "l": "trfe", "x": tile.x, "y": tile.y, "z": tile.z, "v": version,
        })
        for tile in tiles_covering(profile.overview, int(profile.camera.zoom))
    }
    scene = (ROOT / "experiments/traffic_canvas/scene.html").read_text(encoding="utf-8")
    primer = json.dumps(PRIMER if scenario == "busy" else None)
    # Keep adding markers independent of the parser and of the open card.
    scene += """
<button id="probe-layer" role="checkbox" aria-checked="true">Дорожные события</button>
<style>#card {position:absolute; left:45px; top:170px; padding:16px; background:white}</style>
<script>
  map.width = 860;
  map.height = 720;
  markers.clear();
  window.probeAppearances = {};
  function drawProbe(id, x, y, label) {
    markers.set(id, {id, x, y, kind:'accident', description:label + ' (45.035470, 38.975313)'});
    drawMap();
    probeAppearances[id] = new Date().toISOString();
  }
  function scheduleProbe(id) {
    setTimeout(() => drawProbe(id, 620, 320, 'Искусственная отметка'), 100);
  }
  const primer = """ + primer + """;
  if (primer) drawProbe(primer, 170, 190, 'Исходная открытая карточка');
  else drawMap();
</script>
"""
    scene += "".join(f'<img hidden src="{url.replace("&", "&amp;")}">' for url in sorted(urls))
    return scene, urls


def scan_map(scenario, channel, headed, profile, store, notify):
    adapter = YandexMapAdapter(profile)
    html, tiles = make_fixture(profile, scenario)
    stop = Event()
    report = {"partial_frames": 0, "confirmed_cards": 0, "read_errors": 0}
    armed = False
    target_event = None

    # The controller aborts HTTP(S) and WebSocket traffic. Only these local responses are added.
    with open_controller(channel, 1040, 900, 4_000, headless=not headed, adapter=adapter) as ctl:
        ctl.context.route(lambda url: url == profile.url or url.startswith(profile.url + "?"),
                          lambda route: route.fulfill(status=200, content_type="text/html", body=html))
        ctl.context.route(lambda url: url in tiles, lambda route: route.fulfill(status=204, content_type="image/png"))
        adapter.configure_context(ctl.context)
        adapter.validate_permit(profile.authorize("Изолированная локальная карта теста задержки"))
        adapter.grid_projection_verified = True  # The fixture camera has known geometry.
        timings = Measurements()
        timings.reset()
        if not ctl.capture(profile.camera, timings).available:
            raise RuntimeError("Локальная карта не загрузилась.")
        template = decode_image(ctl.page.locator("#template").screenshot(scale="css"))
        detector = profile.overview_detector_config.detector([template])
        source = YandexMapsSource(ctl, profile, card_timeout_ms=2_000, direct_overview_reads=True)
        deadline = time.monotonic() + 45

        def arm():
            nonlocal armed
            armed = True
            ctl.page.evaluate("scheduleProbe", TARGET)

        def confirmed(event):
            nonlocal target_event
            if event["trfev"] == PRIMER and scenario == "busy" and not armed:
                arm()
            if event["trfev"] == TARGET and target_event is None:
                target_event = event
                notify(event)

        def record(row):
            if row["kind"] != "cycle":
                return
            if (scenario == "idle" and not armed and row["data_freshness"] == "confirmed"
                    and adapter.action_ready(time.monotonic())):
                arm()
            report["partial_frames"] += row["partial_overview"]
            report["confirmed_cards"] += row["confirmed"]
            report["read_errors"] += row["read_errors"]
            if target_event is not None:
                report["opened_from_partial_frame"] = row["partial_overview"]
                stop.set()
            elif time.monotonic() >= deadline:
                stop.set()

        run(source, detector, CycleConfig(None, profile.frame_interval_ms), store.live_parser_path,
            output=record, stop_event=stop, on_confirmed=confirmed, fast_overview_preview=lambda _: True)
        report["appeared_at"] = ctl.page.evaluate("id => probeAppearances[id] ?? null", TARGET)
    if target_event is None or not report["appeared_at"] or not target_event.get("first_candidate_at"):
        raise RuntimeError("Отметка не прошла обнаружение и чтение ID за 45 секунд.")
    report.update(first_candidate_at=target_event["first_candidate_at"], confirmed_at=target_event["confirmed_at"])
    return report


class ProbeTelegram:
    def __init__(self, bot, admin_id, scenario):
        self.bot = bot
        self.admin_id = admin_id
        self.scenario = scenario
        self.run_id = uuid4().hex[:8]
        self.accepted_at = None
        self.message_id = None

    async def send_message(self, *, chat_id, **_):
        if chat_id != self.admin_id or self.accepted_at is not None:
            raise RuntimeError("Тестовое сообщение допускается один раз в личный чат владельца.")
        label = "при открытой карточке" if self.scenario == "busy" else "на пустой карте"
        if self.bot is None:
            message = SimpleNamespace(message_id=1, photo=(), has_protected_content=True)
        else:
            message = await self.bot.send_message(
                chat_id=self.admin_id, protect_content=True, disable_notification=True,
                text=f"🧪 ТЕСТ ROADSignal\nИскусственная отметка {label}.\nНомер замера {self.run_id}",
            )
        self.accepted_at = datetime.now(timezone.utc).isoformat()
        self.message_id = message.message_id
        return message


async def probe(args, directory):
    profile = replace(LiveProfile.load(ROOT / "traffic_parser/yandex-live.krasnodar.toml"),
                      map_selector="#map", ready_selector="#map", layer_enabled_selector="#probe-layer",
                      layer_disabled_selector=None, close_selector="#close-card", flat_selector="#map",
                      center_marker_location=False, osm_roads=None)
    config = settings(ROOT / ".env") if args.telegram else {}
    admin_id = telegram_id(config["TELEGRAM_ADMIN_ID"]) if args.telegram else 1
    store = TelegramStore(directory / "probe.db")
    store.add(admin_id)
    boundary = CityBoundary.load(ROOT / "captures/krasnodar-city-boundary.geojson")
    delivery = Delivery(store, profile.overview, live_boundary=boundary, recipient_id=admin_id)
    stop = Event()
    loop = asyncio.get_running_loop()
    queue = LiveDeliveryQueue(delivery, stop, fast_overview=True)
    queue.access_allowed = lambda: True

    def notify(event):
        key = f"live:{event['trfev']}"
        if delivery.early_rejection_reason(key, event) is None:
            store.enqueue(key, event, recipient_id=admin_id, initial_text=True)
            loop.call_soon_threadsafe(queue.notify_initial)

    async with AsyncExitStack() as stack:
        bot = (await stack.enter_async_context(Bot(config["TELEGRAM_BOT_TOKEN"]))
               if args.telegram else None)
        transport = ProbeTelegram(bot, admin_id, args.scenario)
        delivery_task = asyncio.create_task(queue.run(transport))
        try:
            report = await asyncio.to_thread(scan_map, args.scenario, args.channel, args.headed, profile, store, notify)
            deadline = loop.time() + 15
            while transport.accepted_at is None and not delivery_task.done() and loop.time() < deadline:
                await asyncio.sleep(.05)
            if transport.accepted_at is None:
                raise RuntimeError("Тестовое уведомление не получило подтверждение доставки.")
        finally:
            stop.set()
            queue.ready.set()
            await delivery_task

    report.update(scenario=args.scenario, transport="telegram" if args.telegram else "local",
                  run_id=transport.run_id, accepted_at=transport.accepted_at, message_id=transport.message_id)
    times = [datetime.fromisoformat(report[key]) for key in (
        "appeared_at", "first_candidate_at", "confirmed_at", "accepted_at",
    )]
    report.update({label: round((end - start).total_seconds(), 3)
                   for label, (start, end) in zip(("appearance_to_candidate_s", "candidate_to_confirmation_s",
                                                  "confirmation_to_delivery_s"), zip(times, times[1:]))})
    elapsed = (times[-1] - times[0]).total_seconds()
    ordered_stamps = all(later >= earlier for earlier, later in zip(times, times[1:]))
    correct_path = args.scenario != "busy" or report["opened_from_partial_frame"]
    report.update(total_s=round(elapsed, 3), target_s=TARGET_SECONDS,
                  passed=ordered_stamps and elapsed <= TARGET_SECONDS and correct_path and not report["read_errors"])
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", choices=("idle", "busy"), default="busy")
    parser.add_argument("--channel", choices=("chrome", "msedge", "chromium"), default="chrome")
    parser.add_argument("--headed", action="store_true", help="Показать локальную карту.")
    parser.add_argument("--telegram", action="store_true", help="Отправить один тест в личный чат владельца.")
    args = parser.parse_args()
    try:
        with TemporaryDirectory(prefix="roadsignal-latency-") as temp:
            report = asyncio.run(probe(args, Path(temp)))
    except (BrowserError, OSError, RuntimeError, TelegramError, ValueError) as error:
        detail = str(error) if isinstance(error, RuntimeError) else type(error).__name__
        parser.exit(2, f"Тест прерван: {detail}\n")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
