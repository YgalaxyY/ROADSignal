"""Compare timed city runs, including sessions that cross midnight. Read only."""

import argparse
import re
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from statistics import median

from .delivery import first_delivery_timing
from .live_report import delivery_deadlines, open_read_only, parser_events, report_event_id, table_columns
from .ui import KRASNODAR_TIME, parse_time


VIEWS = {"city": "город", "center": "центр", "west": "запад", "east": "восток",
         "north": "север", "south": "юг"}
BASE = {"city", "center", "west", "east"}
LAYER = re.compile(r"vector_layer view=(\w+) version=([.\d]+) age_at_receipt_s=([.\d]+)")


def local_time(value):
    return datetime.strptime(value, "%Y-%m-%d %H:%M:%S").replace(tzinfo=KRASNODAR_TIME)


def seconds(values):
    if not values:
        return "нет замеров"
    return f"n={len(values)} · медиана {median(values):.2f} с · максимум {max(values):.2f} с"


def by_view(counts):
    labels = {**VIEWS, "detail": "крупный план", "tie": "одновременно"}
    return ", ".join(f"{labels.get(name, 'неизвестно')} {count}" for name, count in counts.most_common()) or "—"


def layer_lines(path, start, end):
    # A restart can observe the last generation again. Do not compare across launches.
    versions = defaultdict(dict)
    modes = set()
    session = 0
    files = [path, *(p for p in path.parent.glob(path.name + ".*") if p.suffix[1:].isdigit())]
    for log in sorted(files, key=lambda p: int(p.suffix[1:]) if p != path else 0, reverse=True):
        if not log.is_file():
            continue
        with log.open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                if "vector_monitor_enabled views=" not in line and "vector_layer view=" not in line:
                    continue
                try:
                    stamp = datetime.strptime(line[:23], "%Y-%m-%d %H:%M:%S,%f").replace(tzinfo=KRASNODAR_TIME)
                except ValueError:
                    continue
                if not start <= stamp < end:
                    continue
                if "vector_monitor_enabled views=" in line:
                    session += 1
                    modes.add(len(line.partition("views=")[2].strip().split(",")))
                elif match := LAYER.search(line):
                    view, version, age = match.groups()
                    if view in VIEWS:
                        versions[session, version].setdefault(view, float(age))
    if not versions:
        return ["В доступных журналах нет версий слоя за интервал."]
    first, wins, savings = [], Counter(), []
    for views in versions.values():
        if len(views) < 2:
            continue
        best = min(views.values())
        first.append(best)
        winners = [name for name, age in views.items() if age == best]
        wins[winners[0] if len(winners) == 1 else "tie"] += 1
        if BASE.intersection(views) and {"north", "south"}.intersection(views):
            savings.append(min(views[name] for name in BASE.intersection(views)) - best)
    launches = "/".join(map(str, sorted(modes))) if modes else "нет начала в журнале"
    lines = [f"Видов по запускам · {launches} · версий в журнале {len(versions)} · в нескольких окнах {len(first)}",
             f"Раньше получили одну версию · {by_view(wins)}",
             f"Возраст слоя при первом получении для сопоставленных версий · {seconds(first)}"]
    if savings:
        lines.append(f"Север и юг опередили доступные основные виды по слою {sum(x > 0 for x in savings)} "
                     f"из {len(savings)} раз · {seconds(savings)}")
    lines.append("Сравнение версий слоя по сохранившимся журналам не измеряет задержку уведомлений.")
    return lines


def _signals(event, first, end):
    samples = []
    for key in ("initial_vector_signal", "vector_signal"):
        signal = event.get(key) or {}
        seen = parse_time(signal.get("received_at"))
        if seen and seen <= first and seen < end and signal.get("view") in VIEWS:
            samples.append((seen, signal))
    return sorted(samples, key=lambda pair: pair[0])


def id_views(event, first, end):
    samples = _signals(event, first, end)
    reads = {name: stamp for name, row in (event.get("first_by_view") or {}).items()
             if name in VIEWS and (stamp := parse_time(row.get("confirmed_at"))) and stamp < end}
    for seen, signal in samples:
        # Compare actual ID decoding to card confirmations, not tile receipt or nearby pixels.
        decoded = parse_time(signal.get("decoded_at"))
        if decoded and seen <= decoded < end:
            reads[signal["view"]] = min(reads.get(signal["view"], decoded), decoded)
    if samples:
        seen, signal = samples[0]
        return signal["view"], seen, reads
    # A close-up can discover a neighbouring incident. Attribute its first ID
    # without counting a temporary photo window as a permanent comparison view.
    origins = [(ts, name) for name, ts in reads.items() if ts <= first]
    detail = (event.get("first_by_view") or {}).get("detail") or {}
    confirmed = parse_time(detail.get("confirmed_at"))
    if confirmed and confirmed <= first and confirmed < end:
        origins.append((confirmed, "detail"))
    return min(origins, default=(None, None))[1], None, reads


def timeline(key, event, first, row, end):
    """Keep local observations distinct from Telegram's whole-second publication time."""
    _, sent, message, edited, kind, queued, attempt, last_attempt = row
    samples = _signals(event, first, end)
    signal = samples[0][1] if samples else {}
    timing = first_delivery_timing(event, parse_time(sent), parse_time(message))
    stamps = [("карточка", timing["card_minute"])]
    stamps.extend((label, signal.get(column)) for label, column in (
        ("запрос", "request_started_at"), ("отправлен", "request_sent_at"),
        ("ответ", "response_started_at"), ("загружен", "response_finished_at"),
        ("заголовки в Python", "headers_received_at"), ("обработчик", "received_at"),
        ("чтение", "read_started_at"), ("декодирование", "decode_started_at"),
        ("декодирован", "decoded_at")))
    stamps.extend([("учёт ID", first.isoformat()), ("очередь", queued), ("резерв", attempt)])
    if last_attempt and last_attempt != attempt:
        stamps.append(("повтор", last_attempt))
    stamps.extend([("Telegram", message), ("квитанция", sent),
                   ("фото", edited or (sent if kind == "photo" else None))])
    pieces = []
    for label, value in stamps:
        stamp = parse_time(value)
        if stamp is None or stamp >= end:
            continue
        pattern = "%H:%M" if label == "карточка" else "%H:%M:%S" if label == "Telegram" else "%H:%M:%S.%f"
        pieces.append(label + " " + stamp.astimezone(KRASNODAR_TIME).strftime(pattern)[:12])
    if timing["card_delay_min_s"] is not None:
        pieces.append(f'от карточки {timing["card_delay_min_s"]}–{timing["card_delay_max_s"]} с')
    waiting = "ждали подтверждения точки · " if signal is event.get("initial_vector_signal") else ""
    return f"{report_event_id(key)} · {waiting}{signal.get('timing_source') or 'без сетевых меток'} · " + " · ".join(pieces)


def delivery_lines(db, events, end):
    times, totals, verdicts, views = defaultdict(list), Counter(), Counter(), Counter()
    traces = []
    columns = table_columns(db, "telegram_deliveries")
    extra = ", ".join(name if name in columns else "NULL"
                      for name in ("queued_at", "first_attempt_at", "last_attempt_at"))
    for key, (first, event) in events.items():
        view, signal, reads = id_views(event, first, end)
        views[view] += 1
        if BASE.intersection(reads) and {"north", "south"}.intersection(reads):
            best_base = min(reads[name] for name in BASE.intersection(reads))
            times["lead"].append((best_base - min(reads.values())).total_seconds())
        rows = db.execute(f"""
            SELECT status, sent_at, telegram_message_at, message_details_at, message_kind, {extra}
            FROM telegram_deliveries WHERE event_key = ? AND observed_only = 0
        """, (key,)).fetchall()
        totals["assigned"] += len(rows)
        published, texts = [], []
        earliest = None
        for row in rows:
            status, sent, message, edited, kind = row[:5]
            receipt, post, photo = map(parse_time, (sent, message, edited))
            if status != "sent" or not receipt or receipt >= end:
                continue
            totals["sent"] += 1
            if post and post < end:
                published.append(first_delivery_timing(event, receipt, post))
                if earliest is None or (post, receipt) < earliest[:2]:
                    earliest = (post, receipt, row)
            if kind == "text" or photo:
                texts.append(receipt)
                if photo and receipt <= photo < end:
                    times["photo"].append((photo - receipt).total_seconds())
            elif kind == "photo":
                totals["photo_first"] += 1
        if earliest:
            traces.append((first, timeline(key, event, first, earliest[2], end)))
        totals["texts"] += len(texts)
        totals["published"] += bool(published)
        totals["no_task"] += not rows
        if rows:
            verdicts.update((endpoint, result) for limit, endpoint, result in
                            delivery_deadlines(published, len(rows), publication=True) if limit == 30)
        # Both endpoints require exact Telegram dates for all assigned chats.
        if published and len(published) == len(rows) and all(t["card_delay_min_s"] is not None for t in published):
            for endpoint, select in (("first", min), ("last", max)):
                for bound in ("min", "max"):
                    times[endpoint, bound].append(select(t[f"card_delay_{bound}_s"] for t in published))
        if texts:
            stamp = min(texts)
            if stamp >= first:
                times["id"].append((stamp - first).total_seconds())
            if signal and stamp >= signal:
                times["vector"].append((stamp - signal).total_seconds())
    lines = [f"Новых ДТП {len(events)} · без обычного задания {totals['no_task']} · с датой Telegram {totals['published']}",
             f"Обычные отправки с квитанцией {totals['sent']}/{totals['assigned']} · "
             f"фото добавлено к тексту {len(times['photo'])}/{totals['texts']} · сразу с фото {totals['photo_first']}",
             f"Вид при первом учёте ID · {by_view(views)}"]
    if times["lead"]:
        lines.append(f"Север и юг раньше подтвердили тот же ID {sum(x > 0 for x in times['lead'])} "
                     f"из {len(times['lead'])} раз · {seconds(times['lead'])}")
    for endpoint, label in (("first", "первый чат"), ("last", "все назначенные чаты")):
        low, high = times[endpoint, "min"], times[endpoint, "max"]
        bounds = f"медиана в пределах {median(low):g}–{median(high):g} с" if low else "нет замеров"
        lines.append(f"Карточка → Telegram, {label} · полных замеров {len(low)} · {bounds}")
        lines.append(f"  30 с · в срок {verdicts[endpoint, 'within']} · опоздали {verdicts[endpoint, 'over']} · "
                     f"неопределённо {verdicts[endpoint, 'indeterminate']}")
    lines.extend([f"Вектор → первый ответ API за текст · {seconds(times['vector'])}",
                  f"Учёт ID → первый ответ API за текст · {seconds(times['id'])}",
                  f"Текст → фото в том же чате по квитанциям API · {seconds(times['photo'])}"])
    if traces:
        lines.append("Последние 10 публикаций · первый чат · время МСК · резерв до вызова Telegram")
        lines.extend(line for _, line in sorted(traces)[-10:])
    return lines


def report(path, start, end):
    if start >= end:
        raise ValueError("Начало должно предшествовать концу интервала.")
    with open_read_only(path.with_name(path.stem + "-live-parser.db")) as db:
        events = parser_events(db, start, end)
        # Count only whole minutes inside the requested interval, including outages at either edge.
        lo, hi = -(-int(start.timestamp()) // 60), int(end.timestamp()) // 60
        measured, full = db.execute("""
            SELECT count(DISTINCT minute_utc), count(DISTINCT CASE WHEN full_frames > 0 THEN minute_utc END)
            FROM parser_coverage_minutes WHERE minute_utc >= ? AND minute_utc < ?
        """, (lo, hi)).fetchone()
    complete = max(0, hi - lo)
    with open_read_only(path) as db:
        deliveries = delivery_lines(db, events, end)
    return "\n".join([f"ROADSignal · {start:%d.%m.%Y %H:%M:%S} — {end:%d.%m.%Y %H:%M:%S} МСК",
                      "ДТП по первому учёту, квитанции до конца интервала. Догоняющие отправки исключены.",
                      *deliveries, f"Минуты с полным кадром города {full}/{complete} · без записи {complete - measured}",
                      *layer_lines(path.with_suffix(".log"), start, end)])


def main(argv=None):
    parser = argparse.ArgumentParser(description="Сравнение городских окон и скорости доставки за один интервал МСК")
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--since", type=local_time, required=True, metavar="YYYY-MM-DD HH:MM:SS")
    parser.add_argument("--until", type=local_time, metavar="YYYY-MM-DD HH:MM:SS")
    args = parser.parse_args(argv)
    try:
        print(report(args.db, args.since, args.until or datetime.now(KRASNODAR_TIME)))
    except (OSError, sqlite3.Error, ValueError):
        parser.exit(2, "Проверьте интервал, доступность журнала и обеих действующих баз ROADSignal.\n")


if __name__ == "__main__":
    main()
