"""Compare single- and multi-scale detection on a labelled local corpus."""

import argparse
import json
import statistics
import time
from pathlib import Path

import cv2 as cv
import numpy as np

from .probe import MULTI_SCALES, decode_image, evaluate_markers, find_markers, scaled_templates


def benchmark(manifest_path, output, threshold=0.85, repetitions=7):
    root = manifest_path.parent
    corpus = json.loads(manifest_path.read_text(encoding="utf-8"))
    samples = corpus["samples"]
    calibration = {row["frame"] for row in samples if row["split"] == "calibration"}
    validation = {row["frame"] for row in samples if row["split"] == "validation"}
    if validation & (calibration | set(corpus["templates"])):
        raise ValueError("Кадр независимой проверки используется для подготовки шаблона или калибровки.")
    templates = [decode_image((root / file).read_bytes()) for file in corpus["templates"]]
    variants = {"single": templates, "multi": scaled_templates(templates, MULTI_SCALES)}
    output.mkdir(parents=True, exist_ok=True)
    measurements = []
    for sample in samples:
        image = decode_image((root / sample["frame"]).read_bytes())
        panels = []
        for name, variants_for_run in variants.items():
            find_markers(image, variants_for_run, threshold)
            durations = []
            for _ in range(repetitions):
                start = time.perf_counter()
                detections = find_markers(image, variants_for_run, threshold)
                durations.append((time.perf_counter() - start) * 1000)
            counts = evaluate_markers(detections, sample["expected"], tolerance=5)
            panel = cv.cvtColor(image, cv.COLOR_GRAY2BGR)
            for x, y in sample["expected"]:
                cv.circle(panel, (x, y), 6, (255, 170, 0), 1)
            for hit in detections:
                cv.drawMarker(panel, (hit.x, hit.y), (20, 220, 30), cv.MARKER_CROSS, 7, 1)
            if panel.shape[1] < 180:
                panel = cv.resize(panel, None, fx=6, fy=6, interpolation=cv.INTER_NEAREST)
            panel = cv.copyMakeBorder(panel, 25, 0, 0, 0, cv.BORDER_CONSTANT, value=(32, 32, 32))
            label = f"{name} TP {counts['tp']} FP {counts['fp']} FN {counts['fn']}"
            cv.putText(panel, label, (5, 17), cv.FONT_HERSHEY_SIMPLEX, 0.43, (240, 240, 240), 1)
            panels.append(panel)
            measurements.append({
                **sample, "method": name, **counts, "median_ms": statistics.median(durations),
            })
        encoded = cv.imencode(".png", np.concatenate(panels, axis=1))[1]
        (output / f"{sample['split']}-{sample['name']}.png").write_bytes(encoded.tobytes())

    totals = []
    for split in sorted({sample["split"] for sample in samples}):
        for method in variants:
            rows = [row for row in measurements if row["split"] == split and row["method"] == method]
            counts = {key: sum(row[key] for row in rows) for key in ("tp", "fp", "fn")}
            tp, fp, fn = counts["tp"], counts["fp"], counts["fn"]
            totals.append({
                "split": split, "method": method, "frames": len(rows), **counts,
                "precision": tp / (tp + fp) if tp + fp else None,
                "recall": tp / (tp + fn) if tp + fn else None,
                "median_frame_ms": round(statistics.median(row["median_ms"] for row in rows), 3),
            })
    report = {
        "origin": corpus["origin"], "threshold": threshold, "multiple_scales": MULTI_SCALES,
        "timing": {"opencv": cv.__version__, "threads": cv.getNumThreads(), "repetitions": repetitions},
        "totals": totals, "frames": measurements,
    }
    (output / "benchmark.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--threshold", type=float, default=0.85)
    args = parser.parse_args()
    if not 0 < args.threshold <= 1:
        parser.error("Порог должен быть в диапазоне (0, 1].")
    report = benchmark(args.manifest, args.output, args.threshold)
    print(json.dumps({key: value for key, value in report.items() if key != "frames"}, indent=2))


if __name__ == "__main__":
    main()
