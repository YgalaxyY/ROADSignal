"""Replay captured Canvas frames and the independently recorded card responses."""

import argparse
import json
import math
import tempfile
import time
from functools import partial
from pathlib import Path

from .capture import FORMAT, capture_origin, local_asset, read_capture
from .core import DetectorConfig, Frame, Processor, monitor
from .coverage import projected_location
from .probe import decode_image
from .state import SQLiteState, event_store


def differences(frame, result):
    return {
        key: {"expected": value, "actual": result[key]}
        for key, value in frame["expected"].items() if result[key] != value
    }


def recorded_reader(responses, tolerance=6, *, require_unique=False):
    def read_card(x, y):
        nearby = [row for row in responses if math.hypot(x - row["x"], y - row["y"]) <= tolerance]
        if nearby and (not require_unique or len(nearby) == 1):
            return min(nearby, key=lambda row: math.hypot(x - row["x"], y - row["y"]))
        return {"status": "card_error", "trfev": None, "card": None}

    return read_card


def recorded_location(reader, x, y):
    return reader(x, y).get("location")


class ReplaySource:
    def __init__(self, manifest_path, speed=1):
        if not math.isfinite(speed) or speed < 0:
            raise ValueError("Скорость воспроизведения должна быть конечной и неотрицательной.")
        self.manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.root = manifest_path.parent
        self.speed = speed
        self.capture = self.manifest.get("format") == FORMAT
        if self.capture:
            kind = capture_origin(self.manifest)
            self.source = "real_capture" if kind == "real" else "capture_fixture"
        elif "origin" in self.manifest or "format" in self.manifest:
            raise ValueError(f"Для записи с происхождением требуется формат {FORMAT}.")
        else:
            self.source = "replay"

    def templates(self):
        return [decode_image(local_asset(self.root, file).read_bytes()) for file in self.manifest["templates"]]

    def frames(self):
        previous_ms = 0
        for item in self.manifest["frames"]:
            at_ms = item["at_ms"]
            if not math.isfinite(at_ms) or at_ms < previous_ms:
                raise ValueError("Время кадра должно быть конечным и не убывать.")
            delay_ms = (at_ms - previous_ms) / self.speed if self.speed else 0
            previous_ms = at_ms
            if self.capture:
                available = item["available"]
                if type(available) is not bool:
                    raise ValueError("available должен быть логическим значением.")
                image, rows = read_capture(self.root, item) if available else (None, [])
                reader = recorded_reader(rows, require_unique=True)
                locate = partial(recorded_location, reader)
            else:
                image = decode_image(local_asset(self.root, item["frame"]).read_bytes()) if item["available"] else None
                reader = recorded_reader(item["responses"])
                locate = partial(projected_location, item["view"])
            yield Frame(item["name"], self.source, image, reader, locate, delay_ms)


def replay(manifest_path, database_path, speed=1, sleep=time.sleep, detector_config=DetectorConfig()):
    source = ReplaySource(manifest_path, speed)
    results = []
    notifications = []
    started = time.perf_counter()
    with event_store(database_path) as database:
        processor = Processor(
            detector_config.detector(source.templates()), SQLiteState(database),
            lambda event: notifications.append(event["trfev"]),
        )
        for frame, (_, name, result) in zip(source.manifest["frames"], monitor(source, processor, sleep=sleep),
                                            strict=True):
            checked_frame = {
                "name": name, "at_ms": frame["at_ms"], "result": result,
                "differences": differences(frame, result),
            }
            if source.capture:
                checked_frame["observed_at"] = frame.get("observed_at")
            results.append(checked_frame)
    report = {
        "frames": results, "notifications": notifications,
        "passed": all(not frame["differences"] for frame in results),
        "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
    }
    if source.capture:
        report["origin"] = source.manifest["origin"]
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--speed", type=float, default=1, help="0 пропускает ожидание, 2 ускоряет вдвое.")
    parser.add_argument("--state", type=Path)
    args = parser.parse_args()
    try:
        if args.state:
            result = replay(args.manifest, args.state, args.speed)
        else:
            with tempfile.TemporaryDirectory() as directory:
                result = replay(args.manifest, Path(directory) / "seen.db", args.speed)
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.exit(2, f"Ошибка записи Replay: {error}\n")
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
