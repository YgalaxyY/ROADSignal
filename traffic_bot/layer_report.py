"""Compare observed vector layer arrivals in local pilot and optional probe logs."""

import argparse
import re
from bisect import bisect_right
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from itertools import pairwise
from math import ceil
from pathlib import Path
from statistics import median

MSK = timezone(timedelta(hours=3))
NAV_WINDOW = timedelta(seconds=10)
RECORD = re.compile(r"\b(vector_layer|vector_accident|sector_(\w+)_navigate|browser_navigation|probe_navigate)\s")


def local_time(value):
    stamp = datetime.fromisoformat(value)
    return stamp.astimezone(MSK) if stamp.tzinfo else stamp.replace(tzinfo=MSK)


def rotated_logs(path):
    base = Path(str(path).removesuffix("*"))
    parts = [p for p in base.parent.glob(base.name + ".*") if p.suffix[1:].isdigit()]
    if not parts and not base.is_file():
        raise FileNotFoundError(base)
    yield from sorted(parts, key=lambda p: int(p.suffix[1:]), reverse=True)
    if base.is_file():
        yield base


def read_log(path, since, until, *, probe=False):
    layers, events, navigations = defaultdict(dict), defaultdict(dict), defaultdict(set)
    for part in rotated_logs(path):
        with part.open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                if "vector_" not in line and "navigat" not in line:
                    continue
                match = RECORD.search(line)
                if not match:
                    continue
                kind, sector = match.groups()
                try:
                    stamp = local_time(line[:23])
                    if stamp < since:
                        continue
                    if not kind.startswith("vector_"):
                        if probe and kind == "browser_navigation":
                            continue  # probe_navigate marks the start, the adapter logs completion
                        if stamp < until:
                            view = sector or ("probe" if probe or kind == "probe_navigate" else "city")
                            navigations[view].add(stamp)
                        continue
                    fields = dict(re.findall(r"(\w+)=(\S+)", line[match.end():]))
                    view = fields["view"]
                    received = stamp - timedelta(milliseconds=int(fields["read_ms"]))
                    if not since <= received < until or (view == "probe") != probe:
                        continue
                    if kind == "vector_layer":
                        version = datetime.strptime(fields["version"], "%Y.%m.%d.%H.%M.%S").replace(tzinfo=timezone.utc)
                        layers[view][version] = min(received, layers[view].get(version, received))
                    else:
                        for key in fields["ids"].split(","):
                            if key:
                                prefix = key[:13]
                                events[view][prefix] = min(received, events[view].get(prefix, received))
                except (KeyError, ValueError, OverflowError):
                    continue  # Incomplete records can occur while the pilot is writing.
    return layers, events, navigations


def first(by_view, views):
    result = {}
    for view in views:
        for key, stamp in by_view[view].items():
            result[key] = min(stamp, result.get(key, stamp))
    return result


def stats(seconds):
    values = sorted(seconds)
    if not values:
        return "—"
    return f"{median(values):.2f}/{values[ceil(.95 * len(values)) - 1]:.2f}/{values[-1]:.2f}"


def summary(label, versions, events):
    ages = [(stamp - version).total_seconds() for version, stamp in versions.items()]
    gaps = [(b - a).total_seconds() for a, b in pairwise(sorted(versions.values()))]
    return f"{label}  версий {len(versions)}, ID {len(events)}, возраст {stats(ages)}, паузы {stats(gaps)}"


def nav_rate(versions, navigations, until):
    # A layer change may also be automatic. Measure proximity, not causality.
    starts = sorted(navigations)
    complete = bisect_right(starts, until - NAV_WINDOW)
    hits = set()
    for stamp in versions.values():
        index = bisect_right(starts, stamp) - 1
        if 0 <= index < complete and stamp - starts[index] < NAV_WINDOW:
            hits.add(index)
    return f"{len(hits)}/{complete} ({len(hits) / complete:.0%})" if complete else "—"


def compare(kind, left, a, right, b):
    shared = a.keys() & b.keys()
    delta = [(b[key] - a[key]).total_seconds() for key in shared]
    earlier = [d for d in delta if d > 0]
    later = [-d for d in delta if d < 0]
    return (f"{kind}  общих {len(shared)}, только {left} {len(a) - len(shared)}, только {right} {len(b) - len(shared)}. "
            f"Раньше {left} {len(earlier)} ({stats(earlier)}), {right} {len(later)} ({stats(later)}), "
            f"одновременно {delta.count(0)}")


def main():
    parser = argparse.ArgumentParser(description="Сравнить первые получения слоя за интервал [since, until) по Москве.")
    parser.add_argument("--log", required=True, help="Основной файл журнала с автоматическим учётом ротаций .1, .2, …")
    parser.add_argument("--probe-log", help="Отдельный журнал Chrome с view=probe")
    parser.add_argument("--since", type=local_time, required=True)
    parser.add_argument("--until", type=local_time, default=datetime.now(MSK))
    parser.add_argument("--details", action="store_true", help="Время первого получения каждой версии по окнам")
    args = parser.parse_args()
    if args.until <= args.since:
        parser.error("--until должен быть позже --since")
    try:
        layers, events, nav = read_log(args.log, args.since, args.until)
        if args.probe_log:
            for dest, src in zip((layers, events, nav), read_log(args.probe_log, args.since, args.until, probe=True)):
                dest["probe"] = src["probe"]
    except OSError as error:
        parser.error(str(error))
    districts = sorted((layers.keys() | events.keys() | nav.keys()) - {"city", "probe"})
    views = ["city", *districts]
    pilot = first(layers, views), first(events, views)
    print(f"МСК [{args.since:%Y-%m-%d %H:%M:%S}, {args.until:%Y-%m-%d %H:%M:%S}). Секунды p50/p95/max.")
    print("Возраст слоя считается от UTC-версии до приёма за вычетом read_ms. Паузы измерены между первыми получениями версий.")
    print("Доля навигаций с новой версией в следующие 10 с оценочная. Слой мог обновиться самостоятельно.")
    print("ID сравниваются по префиксу журнала при первом наблюдении за интервал. В выборке возможны ранее известные ДТП.")
    print(summary("Пилот", *pilot))
    for view in views + (["probe"] if args.probe_log else []):
        wins = sum(stamp == pilot[0].get(key) for key, stamp in layers[view].items())
        rate = nav_rate(layers[view], nav[view], args.until)
        place = f", первых в пилоте {wins}" if view != "probe" else ""
        print(f"{summary(view, layers[view], events[view])}, навигации {rate}{place}")
    for kind, records, baseline in zip(("Версии", "ID"), (layers, events), pilot):
        if districts:
            print(compare(kind, "районы", first(records, districts), "город", records["city"]))
        if args.probe_log:
            print(compare(kind, "probe", records["probe"], "пилот", baseline))
            print(compare(kind, "probe", records["probe"], "город", records["city"]))
    if args.details:
        for version in sorted(pilot[0].keys() | layers["probe"].keys()):
            times = sorted((by_version[version], view) for view, by_version in layers.items() if version in by_version)
            print(f"{version.astimezone(MSK):%Y-%m-%d %H:%M:%S}",
                  *(f"{view}={t.time().isoformat('milliseconds')}" for t, view in times))


if __name__ == "__main__":
    main()
