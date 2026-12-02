"""Run the shared parser loop with a local Simulator or Replay source."""

import argparse
import json
import logging
import sys
import tempfile
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

from .core import CycleConfig, DetectorConfig, Frame, Processor, monitor
from .probe import ROOT
from .replay import ReplaySource
from .stand import SimulatorSource
from .state import SQLiteState, event_store


LOG = logging.getLogger(__name__)
DEFAULT_MANIFEST = ROOT / "artifacts" / "stand" / "recording" / "manifest.json"


class YandexMapsSource:
    """Reserved FrameSource adapter. No network operations are implemented."""

    def frames(self) -> Iterator[Frame]:
        raise NotImplementedError("Для Яндекс Карт ещё нет подтверждённого допустимого LIVE-адаптера.")


class JsonLogFormatter(logging.Formatter):
    def format(self, record):
        return json.dumps({
            "timestamp": self.formatTime(record),
            "level": record.levelname,
            "event": record.getMessage(),
            **getattr(record, "fields", {}),
        }, ensure_ascii=False)


def configure_logging():
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JsonLogFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)


@contextmanager
def open_simulator(channel, seed, card_timeout_ms):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=channel)
        try:
            yield SimulatorSource(browser, seed, card_timeout_ms)
        finally:
            browser.close()


def run(args, detector_config, cycle_config):
    notifications = []
    notification_source = args.source

    def notify(event):
        identifier = event["trfev"]
        notifications.append(identifier)
        LOG.info("notification_mock", extra={"fields": {"trfev": identifier, "source": notification_source}})

    summary = {
        "source": args.source, "cycles": cycle_config.cycles, "frames": 0, "available_frames": 0,
        "duplicates": 0, "unknown": 0, "read_errors": 0, "delivery_errors": 0,
        "notifications": notifications,
    }
    with ExitStack() as stack:
        if args.source == "simulator":
            source = stack.enter_context(open_simulator(args.channel, args.seed, args.card_timeout_ms))
        else:
            source = ReplaySource(args.manifest, args.speed)
            if source.capture:
                summary["origin"] = source.manifest["origin"]
                notification_source = source.source
        state_path = args.state
        if state_path is None:
            state_path = Path(stack.enter_context(tempfile.TemporaryDirectory())) / "seen.db"
        database = stack.enter_context(event_store(state_path))
        processor = Processor(detector_config.detector(source.templates()), SQLiteState(database), notify)
        for _, _, result in monitor(source, processor, cycle_config):
            summary["frames"] += 1
            summary["available_frames"] += result["available"]
            summary["duplicates"] += len(result["duplicates"])
            for key in ("unknown", "read_errors", "delivery_errors"):
                summary[key] += result[key]
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", choices=("replay", "simulator"), default="replay")
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--speed", type=float, default=0, help="Скорость Replay, 0 без задержек")
    parser.add_argument("--channel", choices=("chrome", "msedge"))
    parser.add_argument("--seed", type=int, default=47)
    parser.add_argument("--state", type=Path)
    parser.add_argument("--threshold", type=float, default=DetectorConfig().threshold)
    parser.add_argument("--scale", type=float, action="append", help="Множитель размера шаблона")
    parser.add_argument("--cycles", type=int, default=1)
    parser.add_argument("--interval-ms", type=float, default=0, help="Пауза между циклами")
    parser.add_argument("--card-timeout-ms", type=int, default=320)
    args = parser.parse_args()
    try:
        detector_config = DetectorConfig(args.threshold, tuple(args.scale or DetectorConfig().scales))
        cycle_config = CycleConfig(args.cycles, args.interval_ms)
        if args.card_timeout_ms <= 0:
            raise ValueError("Тайм-аут карточки должен быть положительным.")
    except ValueError as error:
        parser.error(str(error))
    configure_logging()
    try:
        summary = run(args, detector_config, cycle_config)
    except Exception as error:
        LOG.error("monitor_failed", extra={"fields": {
            "source": args.source, "error_type": type(error).__name__, "detail": str(error),
        }})
        return 1
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if not summary["delivery_errors"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
