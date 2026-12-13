"""Time bounds, partial broadcasts and session attribution for the city report."""

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from .view_report import layer_lines, local_time, report


class ViewReportTests(unittest.TestCase):
    def setUp(self):
        area = tempfile.TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.path = Path(area.name) / "traffic.db"
        self.start = local_time("2026-12-13 23:58:30")
        self.end = local_time("2026-12-14 00:02:00")
        event = json.dumps({
            "card": {"shown_time": "13 декабря, 23:59"},
            "vector_signal": {"view": "north", "received_at": "2026-12-13T20:59:07+00:00",
                              "decoded_at": "2026-12-13T20:59:08+00:00"},
            "first_by_view": {"city": {"candidate_at": "2026-12-13T20:59:00+00:00",
                                       "confirmed_at": "2026-12-13T20:59:18+00:00"}},
        })
        with closing(sqlite3.connect(self.path.with_name("traffic-live-parser.db"))) as db, db:
            db.execute("CREATE TABLE parser_events (trfev, registered_at, payload)")
            db.execute("INSERT INTO parser_events VALUES ('test', '2026-12-13 20:59:09', ?)", (event,))
            db.execute("INSERT INTO parser_events VALUES ('excluded', '2026-12-13 21:02:00', ?)", (event,))
            db.execute("CREATE TABLE parser_coverage_minutes (minute_utc, full_frames)")
            db.executemany("INSERT INTO parser_coverage_minutes VALUES (?, ?)",
                           [(int(self.end.timestamp()) // 60 - delay, 1) for delay in (1, 3, 4)])
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""CREATE TABLE telegram_deliveries (
                event_key, observed_only, status, sent_at, telegram_message_at, message_details_at, message_kind)""")
            db.executemany("INSERT INTO telegram_deliveries VALUES ('live:test', ?, 'sent', ?, ?, ?, 'photo')", [
                (0, "2026-12-13 20:59:10", "2026-12-13 20:59:10", "2026-12-13 21:00:10"),
                (0, "2026-12-13 21:00:31", "2026-12-13 21:00:31", "2026-12-13 21:02:00"),
                (1, "2026-12-13 21:00:10", "2026-12-13 21:00:10", None),
            ])

    def test_midnight_and_receipt_bounds(self):
        before = self.path.read_bytes()
        text = report(self.path, self.start, self.end)
        self.assertIn("Новых ДТП 1", text)
        self.assertIn("с квитанцией 2/2 · фото добавлено к тексту 1/2", text)
        self.assertIn("пределах 0–11 с", text)
        self.assertIn("пределах 31–92 с", text)
        self.assertIn("в срок 1 · опоздали 0", text)
        self.assertIn("в срок 0 · опоздали 1", text)
        self.assertIn("север 1", text)
        self.assertIn("раньше подтвердили тот же ID 1 из 1 раз · n=1 · медиана 10.00 с", text)
        self.assertIn("медиана 3.00 с", text)
        self.assertIn("медиана 1.00 с", text)
        self.assertIn("медиана 60.00 с", text)
        self.assertIn("карточка 23:59", text)
        self.assertIn("Telegram 23:59:10", text)
        self.assertIn("фото 00:00:10", text)
        self.assertIn("2/3 · без записи 1", text)
        self.assertEqual(self.path.read_bytes(), before)

    def test_report_tracks_first_boundary_signal_without_moving_registration(self):
        with closing(sqlite3.connect(self.path.with_name("traffic-live-parser.db"))) as db, db:
            event = json.loads(db.execute("SELECT payload FROM parser_events WHERE trfev = 'test'").fetchone()[0])
            event["initial_vector_signal"] = {"view": "south", "timing_source": "browser",
                                              "received_at": "2026-12-13T20:59:01+00:00",
                                              "decoded_at": "2026-12-13T20:59:02+00:00"}
            db.execute("UPDATE parser_events SET payload = ? WHERE trfev = 'test'", (json.dumps(event),))
        text = report(self.path, self.start, self.end)
        self.assertIn("Вид при первом учёте ID · юг 1", text)
        self.assertIn("ждали подтверждения точки", text)
        self.assertIn("обработчик 23:59:01.000", text)
        self.assertIn("учёт ID 23:59:09.000", text)
        self.assertIn("Вектор → первый ответ API за текст · n=1 · медиана 9.00 с", text)

    def test_missing_receipt_is_not_success_for_everyone(self):
        text = report(self.path, self.start, local_time("2026-12-14 00:00:20"))
        self.assertIn("с квитанцией 1/2", text)
        self.assertIn("в срок 1 · опоздали 0", text)
        self.assertIn("в срок 0 · опоздали 0 · неопределённо 1", text)

    def test_neighbour_from_detail_is_separate_from_fixed_views(self):
        event = {"first_by_view": {
            "detail": {"confirmed_at": "2026-12-13T20:59:08+00:00"},
            "city": {"confirmed_at": "2026-12-13T20:59:19+00:00"},
            "south": {"confirmed_at": "2026-12-13T20:59:15+00:00"},
        }}
        with closing(sqlite3.connect(self.path.with_name("traffic-live-parser.db"))) as db, db:
            db.execute("UPDATE parser_events SET payload = ? WHERE trfev = 'test'", (json.dumps(event),))
        text = report(self.path, self.start, self.end)
        self.assertIn("Вид при первом учёте ID · крупный план 1", text)
        self.assertIn("раньше подтвердили тот же ID 1 из 1 раз · n=1 · медиана 4.00 с", text)

    def test_layer_versions_compare_within_session_across_rotated_files(self):
        path = self.path.with_suffix(".log")
        launch = "2026-12-13 23:59:00,000 vector_monitor_enabled views=city,center,west,east,north,south\n"
        layer = "2026-12-13 23:59:30,000 vector_layer view={} version=2026.12.13.20.58.00 age_at_receipt_s={}\n"
        path.with_suffix(".log.1").write_text(launch + layer.format("south", 81), encoding="utf-8")
        path.write_text(layer.format("city", 90) + launch + layer.format("west", 74), encoding="utf-8")
        text = "\n".join(layer_lines(path, self.start, self.end))
        self.assertIn("в нескольких окнах 1", text)
        self.assertIn("юг 1", text)
        self.assertIn("медиана 9.00 с", text)

    def test_empty_interval_rejected(self):
        with self.assertRaises(ValueError):
            report(self.path, self.start, self.start)
