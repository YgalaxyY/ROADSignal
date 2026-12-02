"""Monitor one viewport of the existing, network-isolated local test scene."""

import argparse
import json
import logging
import math
import sqlite3
import statistics
import sys
import time
from collections import defaultdict, deque
from dataclasses import asdict
from hashlib import sha256
from itertools import cycle as repeat
from pathlib import Path

import cv2 as cv
import numpy as np
from playwright.sync_api import Error as PlaywrightError

from experiments.traffic_canvas.core import CycleConfig, DetectorConfig, Processor, monitor
from experiments.traffic_canvas.coverage import Bounds
from experiments.traffic_canvas.monitor import DEFAULT_MANIFEST
from experiments.traffic_canvas.probe import ROOT, decode_image
from experiments.traffic_canvas.replay import ReplaySource
from experiments.traffic_canvas.stand import seeded_scenario
from experiments.traffic_canvas.state import event_store

from .browser import open_controller
from .canvas import BrowserSource
from .history import ParserState, utc_now
from .live_profile import LiveProfile
from .sources import CITY_SCENARIO, PILOT, RecordedSource, pilot_steps, plan_report
from .yandex import YandexMapAdapter, YandexMapsSource


DEFAULT_TEMPLATE = ROOT / "artifacts" / "stand" / "recording" / "template-light.png"


def emit(record):
    print(json.dumps(record, ensure_ascii=False), flush=True)


def emit_text(record):
    if record["kind"] == "cycle":
        print(f"{record['cycle']} · {record['frame']} · {record['status']} · "
              f"кандидаты {len(record['candidates'])} · новые {record['new']} · {record['ms']['total']} мс", flush=True)
    else:
        emit(record)


def diagnostics(directory, sequence, snapshot, candidates):
    if snapshot.png is None:
        return
    (directory / f"{sequence:04d}-raw.png").write_bytes(snapshot.png)
    if not snapshot.available:
        return
    overlay = cv.imdecode(np.frombuffer(snapshot.png, dtype=np.uint8), cv.IMREAD_COLOR)
    for hit in candidates:
        if hit.width and hit.height:
            top_left = hit.x - hit.width // 2, hit.y - hit.height // 2
            bottom_right = top_left[0] + hit.width - 1, top_left[1] + hit.height - 1
            cv.rectangle(overlay, top_left, bottom_right, (0, 40, 255), 2)
        else:
            cv.circle(overlay, (hit.x, hit.y), 14, (0, 40, 255), 2)
        cv.putText(overlay, f"{hit.score:.3f}", (hit.x + 15, max(hit.y - 4, 10)),
                   cv.FONT_HERSHEY_SIMPLEX, 0.4, (0, 40, 255), 1, cv.LINE_AA)
    encoded, data = cv.imencode(".png", overlay)
    if not encoded:
        raise ValueError("Не удалось сохранить диагностическое изображение.")
    (directory / f"{sequence:04d}-candidates.png").write_bytes(data.tobytes())


def run(source, detector, cycle_config, state_path, output_directory=None, output=emit, *, bounds=None,
        max_errors=5, diagnostic_limit=40, startup_ms=None):
    if output_directory is not None:
        output_directory.mkdir(parents=True, exist_ok=True)
    timings = source.timings
    summary = {"kind": "summary", "source": source.name, "cycles": 0, "new": 0,
               "duplicates": 0, "unavailable": 0, "read_errors": 0, "delivery_errors": 0,
               "candidates": 0, "confirmed": 0, "started_at": utc_now(), "last_success_at": None,
               "last_successful_frame_at": None, "consecutive_unavailable": 0, "startup_ms": startup_ms}
    measurements = defaultdict(lambda: deque(maxlen=256))

    def detect(image):
        source.candidates = timings.measure("detect", detector, image)
        return source.candidates

    with event_store(state_path) as db:
        state = ParserState(db, timings, source.name)

        def publish(event):
            timings.measure("terminal", output, {"kind": "new_event", "source": source.name, **event})

        def wait(seconds):
            failures = summary["consecutive_unavailable"]
            time.sleep(max(seconds, min(8, 0.25 * 2 ** min(failures, 5))) if failures else seconds)

        processor = Processor(detect, state, publish, bounds, measure=timings.measure)
        for cycle, name, result in monitor(source, processor, cycle_config, sleep=wait):
            status = "events" if result["events"] else "empty"
            if not result["available"]:
                status = "unavailable"
            elif result["read_errors"] or result["delivery_errors"]:
                status = "degraded" if result["events"] else "read_error"
            timings.measure("sqlite", state.record_area, source.area_id, status)
            if output_directory is not None and cycle <= diagnostic_limit:
                timings.measure("diagnostics", diagnostics, output_directory, cycle, source.snapshot, source.candidates)
            ms = timings.report()
            for stage, duration in ms.items():
                measurements[stage].append(duration)
            if result["available"]:
                summary["last_successful_frame_at"] = utc_now()
            if status in ("empty", "events"):
                summary["last_success_at"] = utc_now()
            summary["consecutive_unavailable"] = 0 if result["available"] else summary["consecutive_unavailable"] + 1
            output({
                "kind": "cycle", "source": source.name, "cycle": cycle, "frame": name, "status": status,
                "area_id": source.area_id, "observed_at": source.snapshot.observed_at,
                "source_state": "degraded" if status in ("degraded", "read_error") else source.snapshot.source_state,
                "camera": source.snapshot.camera, "source_error": source.snapshot.error,
                "candidates": [asdict(hit) for hit in source.candidates], "rejected": source.rejected,
                "detail_checks": getattr(source, "detail_checks", 0),
                "confirmed": len(result["events"]), "new": len(result["notified"]),
                "duplicates": len(result["duplicates"]), "unknown": result["unknown"],
                "read_errors": result["read_errors"], "delivery_errors": result["delivery_errors"],
                "last_success_at": summary["last_success_at"],
                "consecutive_unavailable": summary["consecutive_unavailable"],
                "ms": ms,
            })
            summary["cycles"] += 1
            summary["new"] += len(result["notified"])
            summary["duplicates"] += len(result["duplicates"])
            summary["unavailable"] += not result["available"]
            summary["candidates"] += len(source.candidates)
            summary["confirmed"] += len(result["events"])
            for key in ("read_errors", "delivery_errors"):
                summary[key] += result[key]
            if summary["consecutive_unavailable"] >= max_errors:
                summary["stop_reason"] = "source_unavailable"
                break
    summary["performance_ms"] = {}
    for stage, samples in measurements.items():
        ordered = sorted(samples)
        summary["performance_ms"][stage] = {
            "samples": len(ordered), "min": ordered[0], "median": round(statistics.median(ordered), 2),
            "p95": ordered[math.ceil(0.95 * len(ordered)) - 1], "max": ordered[-1],
            "mean": round(statistics.fmean(ordered), 2),
        }
    output(summary)
    return summary


def prepare_pilot(state_path, steps, resume):
    route = sha256("\n".join(step["area_id"] for step in steps).encode()).hexdigest()
    with event_store(state_path) as db:
        ParserState(db, None, "local_pilot")
        with db:
            db.execute("""CREATE TABLE IF NOT EXISTS parser_pilot_routes (
                route TEXT PRIMARY KEY NOT NULL, started_at TEXT NOT NULL
            )""")
            started = db.execute("SELECT started_at FROM parser_pilot_routes WHERE route = ?", (route,)).fetchone()
            if resume and started:
                completed = {row[0] for row in db.execute("""
                    SELECT area_id FROM parser_areas
                    WHERE status IN ('events', 'empty') AND last_success_at >= ?
                """, started)}
                remaining = [step for step in steps if step["area_id"] not in completed]
                if remaining:
                    return remaining
            db.execute("""
                INSERT INTO parser_pilot_routes VALUES (?, ?)
                ON CONFLICT(route) DO UPDATE SET started_at = excluded.started_at
            """, (route, utc_now()))
        return steps


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--channel", choices=("chrome", "msedge"))
    parser.add_argument("--source", choices=("local", "replay", "live"), default="local")
    parser.add_argument("--live-profile", type=Path)
    parser.add_argument("--confirm-live-access", metavar="BASIS")
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--replay-speed", type=float, default=0)
    parser.add_argument("--state", type=Path)
    count = parser.add_mutually_exclusive_group()
    count.add_argument("--cycles", type=int)
    count.add_argument("--continuous", action="store_true")
    parser.add_argument("--interval-ms", type=float)
    parser.add_argument("--timeout-ms", type=int, default=1500)
    parser.add_argument("--card-timeout-ms", type=int, default=320)
    parser.add_argument("--width", type=int, default=1280)
    parser.add_argument("--height", type=int, default=720)
    parser.add_argument("--seed", type=int, default=47)
    parser.add_argument("--headed", action="store_true")
    parser.add_argument("--theme", choices=("light", "dark"), default="light")
    parser.add_argument("--template", type=Path, action="append")
    parser.add_argument("--threshold", type=float)
    parser.add_argument("--scale", type=float, action="append")
    parser.add_argument("--diagnostics", type=Path)
    parser.add_argument("--diagnostic-limit", type=int, default=40)
    parser.add_argument("--max-source-errors", type=int, default=5)
    parser.add_argument("--format", choices=("json", "text"), default="json")
    parser.add_argument("--log-level", choices=("ERROR", "WARNING", "INFO"), default="ERROR")
    parser.add_argument("--check-config", action="store_true")
    parser.add_argument("--plan", choices=("pilot", "city"))
    parser.add_argument("--pilot", action="store_true")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--two-level", action="store_true")
    parser.add_argument("--bounds", type=float, nargs=4, metavar=("WEST", "SOUTH", "EAST", "NORTH"))
    parser.add_argument("--zoom", type=float)
    parser.add_argument("--overlap", type=float, default=0.25)
    args = parser.parse_args()
    try:
        started = time.perf_counter()
        logging.basicConfig(level=args.log_level)
        live = args.source == "live"
        if live and (args.live_profile is None or (not args.check_config and not args.confirm_live_access)):
            raise ValueError("LIVE отключён. Нужны профиль карты и подтверждение допустимого режима доступа.")
        if live and args.plan:
            raise ValueError("Модельный расчёт --plan запускается отдельно от LIVE.")
        if not live and (args.live_profile or args.confirm_live_access):
            raise ValueError("Профиль и подтверждение используются только с --source live.")
        if min(args.width, args.height, args.timeout_ms, args.card_timeout_ms,
               args.max_source_errors, args.diagnostic_limit) <= 0:
            raise ValueError("Размеры окна, тайм-ауты и пределы должны быть положительными.")
        if args.resume and (not args.pilot or args.continuous):
            raise ValueError("--resume доступен только для конечного локального пилота.")
        bounds = Bounds(*args.bounds) if args.bounds else None
        if args.plan:
            zooms = [args.zoom] if args.zoom is not None else range(13, 17)
            area = bounds or (CITY_SCENARIO if args.plan == "city" else PILOT)
            emit(plan_report(area, zooms, args.overlap, (args.width, args.height)))
            return 0
        if not args.pilot and (args.zoom is not None or args.overlap != 0.25):
            raise ValueError("Масштаб и перекрытие задаются в --plan или --pilot.")
        replay_source = None
        profile = permit = None
        if live:
            if args.manifest or args.pilot or args.resume or args.plan:
                raise ValueError("Для LIVE используются камера и сетка профиля. Локальные сценарии неприменимы.")
            profile = LiveProfile.load(args.live_profile)
            if not args.check_config:
                permit = profile.authorize(args.confirm_live_access)
            if args.two_level and (profile.detail_zoom is None or not profile.calibrations):
                raise ValueError("Детальный LIVE-режим требует детального масштаба и проверенной калибровки.")
            available_cycles = 2
            templates = [] if args.template else [decode_image(profile.template.read_bytes())]
        elif args.source == "replay":
            if args.continuous or args.pilot or args.two_level:
                raise ValueError("Replay выполняет конечный проход по сохранённой записи.")
            replay_source = ReplaySource(args.manifest or DEFAULT_MANIFEST, args.replay_speed)
            available_cycles = len(replay_source.manifest["frames"])
            if args.cycles and args.cycles > available_cycles:
                raise ValueError("Запрошено больше циклов, чем кадров в записи.")
            templates = replay_source.templates()
        else:
            if args.manifest is not None:
                raise ValueError("Манифест используется только с --source replay.")
            steps = pilot_steps(bounds or PILOT, args.zoom if args.zoom is not None else 15, args.overlap) if args.pilot else seeded_scenario(args.seed)
            available_cycles = len(steps)
            templates = [decode_image(DEFAULT_TEMPLATE.with_name(f"template-{args.theme}.png").read_bytes())]
        if args.template:
            templates = [decode_image(path.read_bytes()) for path in args.template]
        defaults = profile.detector_config if profile is not None else DetectorConfig()
        config = DetectorConfig(
            args.threshold if args.threshold is not None else defaults.threshold,
            tuple(args.scale) if args.scale is not None else defaults.scales,
        )
        detector = config.detector(templates)
        cycles = None if args.continuous else available_cycles if args.cycles is None else args.cycles
        interval_ms = args.interval_ms if args.interval_ms is not None else profile.min_interval_ms if live else 250
        if live and interval_ms < profile.min_interval_ms:
            raise ValueError("Интервал цикла ниже согласованного минимума профиля.")
        cycle_config = CycleConfig(cycles, interval_ms)
        mode = "yandex_live" if live else replay_source.source if replay_source is not None else "local_pilot" if args.pilot else "local_canvas"
        state_path = args.state or Path({"local_canvas": "parser-demo.db", "local_pilot": "parser-pilot.db"}.get(mode, f"parser-{mode}.db"))
        if args.check_config:
            if not state_path.parent.is_dir():
                raise ValueError("Папка для SQLite не существует.")
            if replay_source is not None:
                for _ in replay_source.frames():
                    pass
            emit({"kind": "config", "source": mode, "valid": True, "state": str(state_path),
                  "threshold": config.threshold, "scales": config.scales, "cycles": cycles,
                  **({"network_used": False, "profile": str(args.live_profile)} if live else {})})
            return 0
        output = emit_text if args.format == "text" else emit
        options = {"bounds": (bounds or PILOT) if args.pilot else bounds,
                   "max_errors": args.max_source_errors, "diagnostic_limit": args.diagnostic_limit}
        if replay_source is not None:
            source = RecordedSource(replay_source, bool(args.diagnostics))
            summary = run(source, detector, cycle_config, state_path, args.diagnostics, output, **options)
        elif live:
            with open_controller(args.channel, args.width, args.height, args.timeout_ms, bool(args.diagnostics),
                                 headless=not args.headed, theme=args.theme, adapter=YandexMapAdapter(profile),
                                 live_permit=permit) as ctl:
                source = YandexMapsSource(ctl, profile, args.card_timeout_ms, detector if args.two_level else None)
                summary = run(source, detector, cycle_config, state_path, args.diagnostics, output,
                              startup_ms=round((time.perf_counter() - started) * 1000, 2), **options)
        else:
            if args.pilot and not args.continuous:
                if args.cycles is not None and args.cycles > len(steps):
                    raise ValueError("В конечном пилоте число циклов ограничено числом окон.")
                steps = prepare_pilot(state_path, steps, args.resume)
                if args.cycles is None or args.cycles > len(steps):
                    cycle_config = CycleConfig(len(steps), interval_ms)
            with open_controller(args.channel, args.width, args.height, args.timeout_ms, bool(args.diagnostics),
                                 headless=not args.headed, theme=args.theme) as ctl:
                source = BrowserSource(ctl, repeat(steps) if args.pilot else steps, args.card_timeout_ms,
                                       estimate=ctl.adapter.estimate, detail_detector=detector if args.two_level else None)
                source.name = mode
                summary = run(source, detector, cycle_config, state_path, args.diagnostics, output,
                              startup_ms=round((time.perf_counter() - started) * 1000, 2), **options)
        return int(bool(summary["delivery_errors"] or summary.get("stop_reason")))
    except KeyboardInterrupt:
        emit({"kind": "stopped", "source": "local_canvas"})
        return 130
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, PlaywrightError, cv.error) as error:
        print(f"Ошибка парсера: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
