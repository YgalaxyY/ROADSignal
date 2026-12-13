"""Read the daily Krasnodar LIVE delivery and overview records from SQLite."""

import argparse
import json
import math
import re
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date, datetime, time, timedelta, timezone
from hashlib import sha256
from itertools import groupby
from operator import itemgetter
from pathlib import Path
from typing import NamedTuple

from .delivery import event_card_minute, first_delivery_timing
from .ui import KRASNODAR_TIME, parse_time


VERDICTS = {"within": "в срок", "over": "опоздание", "indeterminate": "недостаточно данных"}
DEADLINES = (30, 60)
DELIVERY_STATES = {
    "pending": "в очереди",
    "failed": "ошибка",
    "unconfirmed": "исход неизвестен",
    "cancelled": "отменено",
}
PUBLIC_EVENT_ID = re.compile(r"u[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
DELIVERY_QUERY_BATCH = 500


class Receipt(NamedTuple):
    received_at: datetime | None
    message_at: datetime | None
    message_id: int | None


def open_read_only(path):
    return closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True))


def table_columns(db, table):
    return {row[0] for row in db.execute("SELECT name FROM pragma_table_info(?)", (table,))}


def parser_events(db, start, end):
    columns = table_columns(db, "parser_events")
    if not {"trfev", "registered_at", "payload"} <= columns:
        raise ValueError("В базе парсера нет истории ДТП.")
    source_exists = bool(table_columns(db, "parser_source"))
    if source_exists and db.execute("SELECT name FROM parser_source").fetchall() != [("yandex_live",)]:
        raise ValueError("База парсера относится к другому источнику.")
    first_seen = "first_seen_at" if "first_seen_at" in columns else "NULL"
    events = {}
    # julianday normalizes old UTC strings and tolerates offsets. Include a small overlap so
    # SQLite's millisecond rounding cannot lose events at midnight before the exact check below.
    query = f"""
        SELECT trfev, registered_at, {first_seen}, payload FROM parser_events
        WHERE COALESCE(julianday({first_seen}), julianday(registered_at))
            BETWEEN julianday(?) AND julianday(?)
    """
    padding = timedelta(milliseconds=1)
    for identifier, registered, seen, raw in db.execute(query, ((start - padding).isoformat(), (end + padding).isoformat())):
        first = parse_time(seen) or parse_time(registered)
        if first is not None and start <= first < end:
            event = json.loads(raw)
            if not isinstance(event, dict):
                event = {}
            if not isinstance(event.get("card"), dict):
                event["card"] = {}
            # Older payloads may only have a registration timestamp to date the card.
            read_at = parse_time(event.get("processed_at")) or parse_time(event.get("confirmed_at")) or first
            events[f"live:{identifier}"] = (first, {**event, "processed_at": read_at.isoformat()})
    return events


def delivery_records(db, event_keys):
    columns = table_columns(db, "telegram_deliveries")
    if not {"event_key", "status"} <= columns:
        raise ValueError("В базе Telegram нет истории доставок.")
    optional = ("observed_only", "last_error", "sent_at", "telegram_message_at", "message_details_at",
                "message_event_status", "message_id")
    fields = ", ".join(field if field in columns else "NULL" for field in optional)
    records = defaultdict(list)
    keys = tuple(event_keys)
    for start in range(0, len(keys), DELIVERY_QUERY_BATCH):
        batch = keys[start:start + DELIVERY_QUERY_BATCH]
        placeholders = ", ".join("?" for _ in batch)
        query = f"SELECT event_key, status, {fields} FROM telegram_deliveries WHERE event_key IN ({placeholders})"
        for key, *row in db.execute(query, batch):
            records[key].append(row)
    return records


def format_time(moment, report_day):
    if moment is None:
        return "—"
    local = moment.astimezone(KRASNODAR_TIME)
    return local.strftime("%H:%M:%S" if local.date() == report_day else "%d.%m %H:%M:%S")


def format_receipt(receipt, report_day):
    if receipt is None:
        return "—"
    source = "Telegram" if receipt.message_at is not None else "локальная квитанция"
    number = f" №{receipt.message_id}" if receipt.message_id is not None else ""
    return f"{format_time(receipt.message_at or receipt.received_at, report_day)} ({source}{number})"


def report_event_id(key):
    identifier = key.removeprefix("live:")
    if PUBLIC_EVENT_ID.fullmatch(identifier):
        return identifier[:14]
    return sha256(identifier.encode()).hexdigest()[:12]


def delivery_deadlines(timings, assigned_count, *, publication):
    """Classify the earliest and all assigned deliveries from affirmative timing evidence."""
    for limit in DEADLINES:
        verdicts = Counter()
        for timing in timings:
            verdict = timing[f"card_delay_{limit}s"]
            if publication and timing["endpoint"] == "api_response_received" and verdict == "over":
                # The response bounds the time of publication from above.
                verdict = "indeterminate"
            verdicts[verdict] += 1
        first = last = "indeterminate"
        if verdicts["within"]:
            first = "within"
            if verdicts["within"] == assigned_count:
                last = "within"
        if verdicts["over"]:
            last = "over"
            if verdicts["over"] == assigned_count:
                first = "over"
        yield (limit, "first", first)
        yield (limit, "last", last)


def format_delay(timing):
    if timing["card_delay_min_s"] is None:
        return "—"
    return f"{timing['card_delay_min_s']}–{timing['card_delay_max_s']} с"


def vector_line(event, day, first_receipt):
    signal = event.get("vector_signal")
    if not isinstance(signal, dict):
        return None
    received = parse_time(signal.get("received_at"), require_offset=True)
    if received is None:
        return None
    decoded = parse_time(signal.get("decoded_at"), require_offset=True)
    labels = {"city": "город", "center": "центр", "west": "запад", "east": "восток",
              "north": "север", "south": "юг"}
    view = labels.get(str(signal.get("view")), "карта")
    line = f"  Вектор · {view} · получение {format_time(received, day)}"
    minute = event_card_minute(event)
    if minute and received >= minute:
        elapsed = (received - minute).total_seconds()
        line += f" · от минуты карточки до получения {max(0, math.floor(elapsed) - 60)}–{math.ceil(elapsed)} с"
    if decoded and decoded >= received:
        line += f" · до распознавания ID {(decoded - received).total_seconds():.3f} с"
    # Message.date is truncated to a whole second. An API receipt has its
    # own higher-resolution clock and must not stand in for publication.
    if first_receipt:
        message = first_receipt.message_at
        if message:
            seconds = (message - received).total_seconds()
            if seconds + 1 <= 0:
                line += " · публикация до получения вектора"
            else:
                line += f" · от получения до публикации {max(0, seconds):.2f}–{seconds + 1:.2f} с"
        api = first_receipt.received_at
        if api and api >= received:
            line += f" · до ответа API {(api - received).total_seconds():.3f} с"
    return line


def view_lines(event, day):
    """Compare only observations attributed to this ID, never nearby pixels."""
    views = event.get("first_by_view") or {}
    city = parse_time((views.get("city") or {}).get("candidate_at"))
    for name, label in (("city", "город"), ("center", "центр"), ("west", "запад"),
                        ("east", "восток"), ("north", "север"), ("south", "юг"), ("detail", "крупный план")):
        reading = views.get(name)
        if not reading:
            continue
        candidate = parse_time(reading.get("candidate_at"))
        frame = candidate or parse_time(reading.get("frame_at"))
        checked = parse_time(reading.get("confirmed_at"))
        kind = "первый кадр с отметкой" if candidate else "кадр чтения"
        line = f"  {label} · {kind} {format_time(frame, day)} · подтверждение ID {format_time(checked, day)}"
        if reading.get("local_tile_count"):
            line += " · при чтении проверена окрестность метки, сектор неполный"
        if checked and frame and checked >= frame:
            line += f" · до подтверждения {(checked - frame).total_seconds():.2f} с"
        if name not in ("city", "detail") and candidate and city:
            difference = (candidate - city).total_seconds()
            direction = "раньше" if difference < 0 else "позже"
            line += (f" · кадр на {abs(difference):.2f} с {direction} города"
                     if abs(difference) >= 0.005 else " · кадр одновременно с городом")
        yield line


def event_report(events, deliveries, day):
    totals = Counter()
    publication_verdicts, api_verdicts = Counter(), Counter()
    lines = []
    for index, (key, (first, event)) in enumerate(sorted(events.items(), key=lambda row: (row[1][0], row[0])), 1):
        normal = Counter()
        receipts = []
        catchup = edits = 0
        for row in deliveries.get(key, ()):
            status, observed_only, error, sent_at, message_at, details_at, message_state, message_id = row
            catchup += bool(observed_only and status == "sent")
            edits += bool(details_at or message_state == "REMOVED")
            if observed_only:
                continue
            normal["unconfirmed" if error == "delivery_unconfirmed" else status] += 1
            if status == "sent":
                received, message = parse_time(sent_at), parse_time(message_at)
                if received is not None or message is not None:
                    number = message_id if type(message_id) is int and message_id > 0 else None
                    receipts.append(Receipt(received, message, number))
        receipts.sort(key=lambda r: (r.message_at or r.received_at, r.received_at or r.message_at))
        api_receipts = sorted(r.received_at for r in receipts if r.received_at is not None)
        timings = [first_delivery_timing(event, r.received_at or r.message_at, r.message_at) for r in receipts]
        api_timings = [first_delivery_timing(event, received, None) for received in api_receipts]
        assigned_count = normal.total()
        publication = list(delivery_deadlines(timings, assigned_count, publication=True))
        publication_verdicts.update(publication)
        api_verdicts.update(delivery_deadlines(api_timings, assigned_count, publication=False))
        if normal["sent"]:
            totals["sent"] += 1
        elif not normal:
            totals["no_task"] += 1
        else:
            totals["unfinished"] += 1
        if timings:
            timing = timings[0]
            card = parse_time(timing["card_minute"])
            delay_label = "до ответа API" if timing["endpoint"] == "api_response_received" else "до публикации"
            delay = f"{delay_label} {format_delay(timing)}"
        else:
            card = event_card_minute(event)
            delay = "—"
        state = ", ".join(f"{label} {normal[name]}" for name, label in DELIVERY_STATES.items() if normal[name])
        legacy = normal["sent"] - len(receipts)
        extra = [value for value in (state, f"без времени {legacy}" if legacy else "",
                                     f"догоняющих {catchup}" if catchup else "", f"строк с правками {edits}" if edits else "")
                 if value]
        card_label = format_time(card, day).removesuffix(":00") if card is not None else "—"
        begin = format_receipt(receipts[0] if receipts else None, day)
        end = format_receipt(receipts[-1] if receipts else None, day)
        label_suffix = " известная квитанция" if len(receipts) < assigned_count else ""
        api = ""
        if api_timings and (receipts[0].message_at is not None or receipts[0].received_at != api_receipts[0]):
            api = f" · первый ответ API {format_time(api_receipts[0], day)} · {format_delay(api_timings[0])}"
        if not normal:
            extra.insert(0, "без обычного задания")
        note = " · " + ", ".join(extra) if extra else ""
        thresholds = "нет данных для сравнения"
        if timings and card is not None:
            thresholds = " · ".join(f"{limit} с — {VERDICTS[outcome]}" for limit, which, outcome in publication
                                    if which == "first")
        lines.append(f"{index}. ДТП {report_event_id(key)} · учёт {format_time(first, day)} · карточка {card_label} · "
                     f"обычных {normal['sent']}/{assigned_count} · первая{label_suffix} {begin} · "
                     f"последняя{label_suffix} {end} · "
                     f"{delay} · пороги для первой публикации · {thresholds}{api}{note}")
        if vector := vector_line(event, day, receipts[0] if receipts else None):
            lines.append(vector)
        lines.extend(view_lines(event, day))
    return totals, publication_verdicts, api_verdicts, lines


def print_deadlines(verdicts):
    for limit in DEADLINES:
        endpoints = []
        for endpoint, label in (("first", "первая"), ("last", "последняя из назначенных")):
            within, over, uncertain = (verdicts[limit, endpoint, outcome] for outcome in
                                       ("within", "over", "indeterminate"))
            endpoints.append(f"{label} · успели {within}, опоздали {over}, неопределённо {uncertain}")
        print(f"{limit} с · {' | '.join(endpoints)}")


def minute_label(minute_utc):
    return datetime.fromtimestamp(minute_utc * 60, timezone.utc).astimezone(KRASNODAR_TIME).strftime("%H:%M")


def minute_ranges(minutes):
    ranges = []
    for _, consecutive in groupby(enumerate(sorted(minutes)), key=lambda item: item[1] - item[0]):
        first, *rest = map(itemgetter(1), consecutive)
        label = minute_label(first)
        ranges.append(label + "–" + minute_label(rest[-1]) if rest else label)
    return ", ".join(ranges) or "—"


def coverage_lines(db, start, end):
    if not table_columns(db, "parser_coverage_minutes"):
        return ["Нет истории полного обзора в этой базе."]
    grouped = defaultdict(dict)
    totals = Counter()
    query = """
        SELECT area_id, minute_utc, cycles, full_frames, deferred_cycles, error_cycles
        FROM parser_coverage_minutes WHERE minute_utc >= ? AND minute_utc < ? ORDER BY minute_utc
    """
    for area, minute, cycles, full, deferred, errors in db.execute(query, (int(start.timestamp()) // 60,
                                                                          int(end.timestamp()) // 60)):
        grouped[area][minute] = full
        totals.update(cycles=cycles, full=full, deferred=deferred, errors=errors)
    if not grouped:
        return ["Нет истории полного обзора за выбранную дату."]
    lines = [f"Областей {len(grouped)} · циклов {totals['cycles']} · полных кадров {totals['full']} · "
             f"отложено {totals['deferred']} · ошибок {totals['errors']}"]
    start_minute = int(start.timestamp()) // 60
    end_minute = min(int(end.timestamp()) // 60, int(datetime.now(timezone.utc).timestamp()) // 60)
    for area, measured in sorted(grouped.items()):
        first, last = min(measured), max(measured)
        zero = {minute for minute, full in measured.items() if not full}
        missing = set(range(first, last + 1)) - measured.keys()
        lines.append(f"{area} · замеры {minute_label(first)}–{minute_label(last)} · полных кадров {sum(measured.values())}")
        lines.append(f"  Без полного кадра {len(zero)} · {minute_ranges(zero)}")
        lines.append(f"  Нет записи между замерами {len(missing)} · {minute_ranges(missing)}")
        # Report only completed minutes. Before coverage recording was introduced,
        # missing records describe the evidence available, not an actual outage.
        if first > start_minute:
            lines.append(f"  До первого замера нет данных за {first - start_minute} мин")
        if end_minute > last + 1:
            lines.append(f"  После последнего замера нет данных за {end_minute - last - 1} мин")
    return lines


def main(argv=None):
    parser = argparse.ArgumentParser(description="Отчёт ROADSignal о первых доставках и кадрах обзора по МСК.")
    parser.add_argument("--db", type=Path, required=True, help="существующая база Telegram")
    period = parser.add_mutually_exclusive_group()
    period.add_argument("--last-24h", action="store_true", help="последние 1440 завершённых минут")
    period.add_argument("--date", type=date.fromisoformat,
                        metavar="YYYY-MM-DD")
    parser.add_argument("--since", type=lambda value: datetime.strptime(value, "%H:%M").time(),
                        metavar="HH:MM", help="начало интервала в выбранную дату по МСК")
    args = parser.parse_args(argv)
    now = datetime.now(KRASNODAR_TIME)
    if args.last_24h:
        if args.since is not None:
            parser.error("--since задаёт начало внутри календарной даты")
        end = now.replace(second=0, microsecond=0)
        start = end - timedelta(days=1)
    else:
        day = args.date or now.date()
        start = datetime.combine(day, args.since or time.min, tzinfo=KRASNODAR_TIME)
        end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=KRASNODAR_TIME)
    history_path = args.db.with_name(f"{args.db.stem}-live-parser.db")
    try:
        with open_read_only(history_path) as db:
            events = parser_events(db, start, end)
            coverage = coverage_lines(db, start, end)
        with open_read_only(args.db) as db:
            deliveries = delivery_records(db, events)
        totals, publication_verdicts, api_verdicts, lines = event_report(events, deliveries, start.date())
    except (OSError, sqlite3.Error):
        parser.exit(2, "Не удалось прочитать существующие базы Telegram и парсера.\n")
    except ValueError as error:
        parser.exit(2, f"Не удалось сформировать отчёт. {error}\n")
    print(f"ROADSignal · {start:%d.%m.%Y %H:%M} — {end:%d.%m.%Y %H:%M} МСК")
    print(f"Новых ДТП {len(events)} · доставлено хотя бы раз {totals['sent']} · "
          f"без подтверждённой обычной доставки {totals['unfinished']} · без обычного задания {totals['no_task']}")
    print("От минуты карточки до публикации обычных сообщений в Telegram")
    print("Локальная квитанция подтверждает лишь верхнюю границу времени публикации.")
    print_deadlines(publication_verdicts)
    print("От минуты карточки до локального ответа Bot API по обычным сообщениям")
    print_deadlines(api_verdicts)
    if lines:
        print("Разница между кадрами сравнима по скорости только при одновременной работе обоих окон.")
        print("\n".join(lines))
    print("\nПолный обзор карты")
    print("\n".join(coverage))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
