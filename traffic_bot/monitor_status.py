"""Read-only operational diagnostics. The map and send loops never wait for an admin report."""

import logging
import sqlite3
from collections import Counter
from datetime import datetime, timedelta, timezone
from statistics import median

from .delivery import first_delivery_timing
from .live_report import delivery_deadlines, delivery_records, parser_events, table_columns
from .ui import parse_time
from .watchdog import GENERATION_WARNING_SECONDS

LOG = logging.getLogger(__name__)
VIEWS = {"city": "Город", "center": "Центр", "west": "Запад", "east": "Восток",
         "north": "Север", "south": "Юг"}
STATES = {"full": "полный", "loading": "загрузка", "partial": "частичный", "starting": "запуск",
          "stale": "устарел", "recovering": "восстановление", "stalled": "нет прогресса"}


def window_status(cycle, now=None):
    """Age the last observation on read, even if the worker has stopped updating it."""
    now = now or datetime.now(timezone.utc)
    if not (cycle.get("sector_health") or cycle.get("road_event_layer")):
        return []
    city = cycle.get("road_event_layer") or {}
    city_state = ("stale" if cycle.get("data_freshness") == "stale" else
                  "full" if cycle.get("full_overview") and cycle.get("data_freshness") == "confirmed"
                  else "partial" if city else "loading")
    windows = {"city": dict(city, state=city_state, last_full_at=cycle.get("city_last_full_at")),
               **(cycle.get("sector_health") or {})}
    result = []
    for key, name in VIEWS.items():
        if key not in windows:
            continue
        row = windows[key]
        frame = parse_time(row.get("last_full_at"))
        try:
            layer = datetime.strptime(row.get("version") or "", "%Y.%m.%d.%H.%M.%S").replace(tzinfo=timezone.utc)
        except ValueError:
            layer = None
        age = int((now - frame).total_seconds()) if frame else None
        lag = int((now - layer).total_seconds()) if layer else None
        state = row.get("state")
        if age is not None and age >= (120 if key == "city" else 90):
            state = "stalled"
        elif lag is not None and lag >= GENERATION_WARNING_SECONDS and state == "full":
            state = "stale"
        healthy = state == "full" and age is not None and lag is not None
        frame_age = f"{max(age, 0)} с" if age is not None else "—"
        layer_age = f"{max(lag, 0)} с" if lag is not None else "—"
        label = f"{name} · {row.get('loaded', 0)}/{row.get('required', '—')} · {STATES.get(state, 'нет данных')}"
        result.append((name, healthy, f"{label} · кадр {frame_age} · слой {layer_age}"))
    return result


def boundary_wait(event, now):
    """Distinguish known exclusions from missing observations, without marking a removal."""
    check = event.get("boundary_check") or {}
    seen = parse_time(event.get("last_seen_at") or event.get("observed_at"))
    received = parse_time(check.get("received_at"))
    latest = max((value for value in (seen, received) if value), default=None)
    if latest and now - latest >= timedelta(minutes=10):
        return "unseen"
    generation = parse_time(check.get("generation"))
    current = parse_time(event.get("road_event_generation"))
    if (generation and current and generation >= current
            and check.get("reason") == "outside_live_boundary"):
        return "outside"
    return None


def queue_lines(store, delivery):
    recipient = delivery.recipient_id if delivery else None
    with store.connection() as db:
        rows = db.execute("""
            SELECT event_key, observed_only, initial_text, retry_not_before, count(*)
            FROM telegram_deliveries JOIN telegram_recipients USING (chat_id)
            WHERE event_key GLOB 'live:?*' AND status = 'pending' AND active = 1
              AND (? IS NULL OR chat_id = ?)
            GROUP BY event_key, observed_only, initial_text, retry_not_before
        """, (recipient, recipient)).fetchall()
    counts = Counter()
    now = datetime.now(timezone.utc)
    keys = {key for key, observed, _, retry, _ in rows if not observed and retry is None}
    events = store._live_events(keys)
    exhausted = set()
    if keys:
        with store._live_history() as db:
            if db is not None and "status" in table_columns(db, "parser_refinement_cooldowns"):
                exhausted = {f"live:{row[0]}" for row in db.execute(
                    "SELECT trfev FROM parser_refinement_cooldowns WHERE status = 'exhausted'")}
    for key, observed, initial, retry, count in rows:
        event = events.get(key)
        if retry is not None:
            reason = "retry"
        elif observed:
            reason = "observed"
        elif not delivery or not event or event.get("event_status") != "ACTIVE":
            reason = "other"
        else:
            issue = delivery.early_rejection_reason(key, event)
            if issue in {"live_coordinates_missing", "live_boundary_uncertain", "outside_live_bounds"}:
                reason = boundary_wait(event, now) or ("exhausted" if key in exhausted else "location")
            elif not issue and initial:
                reason = "ready"
            else:
                reason = "other"
        counts[reason] += count
    return ["", "<b>Очередь ДТП · по чатам</b>",
            f"Первичный текст готов · {counts['ready']}   Повтор · {counts['retry']}",
            f"Уточнение места · {counts['location']}   Лимит исчерпан · {counts['exhausted']}",
            f"За границей города · {counts['outside']}   Нет подтверждения 10 мин · {counts['unseen']}",
            f"Повторное наблюдение · {counts['observed']}   Прочие · {counts['other']}",
            f"Ждут фото · {len(store.waiting_detail_identifiers(recipient))} ДТП"]


def daily_speed(store, now):
    with store._live_history() as db:
        if db is None:
            return []
        events = parser_events(db, now - timedelta(days=1), now)
    with store.connection() as db:
        deliveries = delivery_records(db, events)
    results, delays = Counter(), []
    published = 0
    for key, (first, event) in events.items():
        rows = [r for r in deliveries[key] if not r[1]]
        timings, receipts = [], []
        for status, _, _, sent, message, *_ in rows:
            receipt, post = parse_time(sent), parse_time(message)
            if status == "sent" and receipt and post:
                timings.append(first_delivery_timing(event, receipt, post))
                receipts.append(receipt)
        if receipts:
            published += 1
            if min(receipts) >= first:
                delays.append((min(receipts) - first).total_seconds())
        for limit, endpoint, verdict in delivery_deadlines(timings, len(rows), publication=True):
            if endpoint == "first":
                results[limit, verdict] += 1
    lines = ["", "<b>Карточка → первый пост за 24 ч</b>",
             f"Новых ДТП · {len(events)}   С датой Telegram · {published}"]
    for limit in (30, 60):
        lines.append(f"{limit} с · успели {results[limit, 'within']} · позже {results[limit, 'over']} · "
                     f"нет точного ответа {results[limit, 'indeterminate']}")
    if delays:
        lines.append(f"ID → ответ Telegram · медиана {median(delays):.2f} с")
    return lines


def diagnostics(store, delivery):
    try:
        return queue_lines(store, delivery) + daily_speed(store, datetime.now(timezone.utc))
    except (OSError, sqlite3.Error, ValueError) as error:
        LOG.warning("admin_statistics_unavailable error=%s", type(error).__name__)
        return ["Сводка временно недоступна. Обновите диагностику."]
