"""Exercise real Telegram handler dispatch with a local Bot API transport."""

import asyncio
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing, contextmanager, redirect_stderr
from datetime import datetime, timedelta
from io import StringIO
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import cv2 as cv
from telegram import Update
from telegram.ext import Application
from telegram.request import BaseRequest

from experiments.traffic_canvas.core import CycleConfig
from experiments.traffic_canvas.coverage import Bounds
from experiments.traffic_canvas.probe import scaled_templates
from experiments.traffic_canvas.state import event_store
from traffic_parser.browser import open_controller
from traffic_parser.history import ParserState
from traffic_parser.live_profile import LiveProfile
from traffic_parser.test_yandex import OBSERVED_DOM, intercept, pilot_fixture

from .__main__ import main
from .bot import TelegramHandlers, log_update_error
from .delivery import notification
from .live import LiveMonitor
from .storage import TelegramStore
from .ui import today_utc


ADMIN = 101
RECIPIENT = 202
OTHER_RECIPIENT = 303
MOCK_LIVE_BOUNDS = Bounds(38.9, 45, 39.1, 45.1)


def user(identifier, name="Test user"):
    return {"id": identifier, "is_bot": False, "first_name": name}


class MockTelegramAPI(BaseRequest):
    def __init__(self):
        self.messages = []
        self.edits = []
        self.callbacks = []
        self.fail_for = set()
        self.calls = []

    @property
    def read_timeout(self):
        return None

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    async def do_request(self, url, method, request_data=None, **timeouts):
        api_method = url.rsplit("/", 1)[-1]
        self.calls.append(api_method)
        params = request_data.parameters if request_data else {}
        if api_method == "getMe":
            result = {"id": 999, "is_bot": True, "first_name": "Offline bot", "username": "offline_test_bot"}
        elif api_method in ("sendMessage", "editMessageText"):
            chat_id = params["chat_id"]
            if chat_id in self.fail_for:
                response = {"ok": False, "error_code": 403, "description": "Forbidden: test transport error"}
                return 403, json.dumps(response).encode()
            messages = self.edits if api_method == "editMessageText" else self.messages
            messages.append(params)
            result = {
                "message_id": params.get("message_id", len(messages)), "date": 1_700_000_000,
                "chat": {"id": chat_id, "type": "private"}, "text": params["text"],
            }
        elif api_method == "answerCallbackQuery":
            self.callbacks.append(params)
            result = True
        else:
            raise AssertionError(f"Unexpected mock API method {api_method}")
        return 200, json.dumps({"ok": True, "result": result}).encode()

    def notifications(self):
        return [msg for msg in self.messages
                if msg["text"].startswith(("<b>🧪 Проверка доставки</b>", "<b>🚨 Новое ДТП</b>"))]


class TelegramBotTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "state.db"
        self.sequence = 0
        await self.open_app()

    async def asyncTearDown(self):
        await self.app.shutdown()

    async def open_app(self, live_bounds=None):
        self.store = TelegramStore(self.path)
        self.api = MockTelegramAPI()
        self.handlers = TelegramHandlers(ADMIN, self.store, live_bounds, live_enabled=live_bounds is not None)
        self.app = (Application.builder().token("12345:offline-mock")
                    .request(self.api).get_updates_request(self.api).concurrent_updates(False)
                    .post_init(self.handlers.recover_pending).build())
        self.handlers.register(self.app)
        self.app.add_error_handler(log_update_error)
        await self.app.initialize()
        await self.app.post_init(self.app)

    async def restart(self, live_bounds=None):
        await self.app.shutdown()
        await self.open_app(live_bounds)

    def enqueue_live(self, identifier, **fields):
        event = {
            "trfev": identifier, "source": "yandex_live", "origin": "live", "confirmed": True,
            "location": {"coordinates": {"latitude": 45.0349, "longitude": 38.9752}},
        }
        return self.store.enqueue(f"live:{identifier}", event | fields)

    async def update(self, data):
        self.sequence += 1
        update = Update.de_json({"update_id": self.sequence, **data}, self.app.bot)
        await self.app.process_update(update)

    async def command(self, identifier, text, *, group=False, name="Test user"):
        chat = {"id": -800, "type": "group"} if group else {"id": identifier, "type": "private"}
        await self.update({"message": {
            "message_id": self.sequence + 1, "date": 1_700_000_000,
            "from": user(identifier, name), "chat": chat, "text": text,
            "entities": [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}],
        }})

    async def callback(self, identifier, action, *, section="admin", group=False):
        chat = {"id": -800, "type": "group"} if group else {"id": identifier, "type": "private"}
        await self.update({"callback_query": {
            "id": str(self.sequence + 1), "from": user(identifier), "chat_instance": "test-chat",
            "message": {"message_id": 90, "date": 1_700_000_000, "chat": chat},
            "data": f"{section}:{action}",
        }})

    async def test_admin_start_status_and_callback(self):
        await self.command(ADMIN, "/start")
        first = self.api.messages[-1]
        self.assertIn("<b>ROADSignal Control</b>", first["text"])
        self.assertIn("<b>OFFLINE</b>", first["text"])
        self.assertNotIn("🟢", first["text"])
        self.assertIn("admin:recipients", str(first["reply_markup"]))
        self.assertNotIn("diagnostic_test", str(first["reply_markup"]))
        await self.callback(ADMIN, "status")
        self.assertIn("Активных получателей · 0", self.api.edits[-1]["text"])
        self.assertEqual(len(self.api.messages), 1)
        self.assertEqual(len(self.api.callbacks), 1)
        await self.callback(ADMIN, "sources")
        self.assertIn("Яндекс Карты", self.api.edits[-1]["text"])
        self.assertIn("Telegram-каналы · Не подключены", self.api.edits[-1]["text"])
        await self.callback(ADMIN, "diagnostics")
        self.assertIn("admin:diagnostic_test", str(self.api.edits[-1]["reply_markup"]))
        self.assertIn("admin:diagnostic_replay", str(self.api.edits[-1]["reply_markup"]))

    async def test_recipient_cannot_run_commands_or_callbacks(self):
        self.store.add(RECIPIENT)
        await self.command(RECIPIENT, "/start")
        welcome = self.api.messages[-1]
        self.assertIn("Подписка активна", welcome["text"])
        self.assertIn("Мониторинг временно недоступен", welcome["text"])
        self.assertNotIn("admin:", str(welcome["reply_markup"]))
        for word in ("DEMO", "Replay", "RES-001", "демо", "симулятор"):
            self.assertNotIn(word, welcome["text"])
        await self.callback(RECIPIENT, "status", section="user")
        self.assertIn("Подписка активна", self.api.edits[-1]["text"])
        for cmd in ("/admin", "/status", f"/add {OTHER_RECIPIENT}", f"/remove {RECIPIENT}",
                    f"/disable {RECIPIENT}", "/demo", "/replay", "/test", "/retry", "/pause", "/resume"):
            await self.command(RECIPIENT, cmd)
            self.assertIn("Доступ только", self.api.messages[-1]["text"])
        for action in ("status", "demo", "demo_confirm", "replay", "test", "retry", "pause", "resume",
                       "diagnostic_test", "diagnostic_replay",
                       "recipients:active:0", f"approve:{OTHER_RECIPIENT}", f"disable_confirm:{RECIPIENT}"):
            await self.callback(RECIPIENT, action)
            self.assertTrue(self.api.callbacks[-1]["show_alert"])
        before = len(self.api.messages)
        await self.command(ADMIN, f"/add {OTHER_RECIPIENT}", group=True)
        self.assertEqual(len(self.api.messages), before)
        self.assertTrue(self.store.is_active(RECIPIENT))
        self.assertFalse(self.store.is_active(OTHER_RECIPIENT))
        self.assertEqual(self.api.notifications(), [])

    async def test_subscription_request_approval_and_decline(self):
        await self.command(RECIPIENT, "/start", name="Аня <b>&")
        request, welcome = self.api.messages
        self.assertEqual(request["chat_id"], ADMIN)
        self.assertIn("Новый запрос на подключение", request["text"])
        self.assertIn("Аня &lt;b&gt;&amp;", request["text"])
        self.assertIn(f"admin:approve:{RECIPIENT}", str(request["reply_markup"]))
        self.assertEqual(welcome["chat_id"], RECIPIENT)
        self.assertIn("Ожидает подключения", welcome["text"])
        self.assertFalse(self.store.is_active(RECIPIENT))
        self.assertTrue(self.enqueue_live("while-pending"))
        self.assertFalse(self.store.counts())
        await self.restart()
        await self.command(RECIPIENT, "/start")
        self.assertEqual([message["chat_id"] for message in self.api.messages], [RECIPIENT])
        await self.callback(ADMIN, "recipients:pending:0")
        self.assertIn(f"admin:recipient:{RECIPIENT}", str(self.api.edits[-1]["reply_markup"]))
        await self.callback(ADMIN, f"approve:{RECIPIENT}", group=True)
        self.assertTrue(self.api.callbacks[-1]["show_alert"])
        self.assertFalse(self.store.is_active(RECIPIENT))
        await self.callback(ADMIN, f"approve:{RECIPIENT}")
        self.assertTrue(self.store.is_active(RECIPIENT))
        self.assertIn("Подключение к ROADSignal подтверждено", self.api.messages[-1]["text"])
        self.assertEqual(self.api.messages[-1]["chat_id"], RECIPIENT)
        await self.callback(ADMIN, f"approve:{RECIPIENT}")
        self.assertEqual(len(self.api.messages), 2)
        self.assertIn("Запрос уже обработан", self.api.edits[-1]["text"])
        await self.command(OTHER_RECIPIENT, "/start")
        await self.callback(ADMIN, f"decline:{OTHER_RECIPIENT}")
        await self.restart()
        await self.command(OTHER_RECIPIENT, "/start")
        self.assertEqual([message["chat_id"] for message in self.api.messages], [OTHER_RECIPIENT])
        self.assertIn("Запрос отклонён", self.api.messages[-1]["text"])
        self.assertFalse(self.store.is_active(OTHER_RECIPIENT))
        self.assertTrue(self.store.is_active(RECIPIENT))

    async def test_add_disable_and_cancel_queued_delivery(self):
        await self.command(ADMIN, f"/add {RECIPIENT}")
        self.assertTrue(self.store.is_active(RECIPIENT))
        self.assertTrue(self.enqueue_live("queued"))
        await self.command(ADMIN, f"/remove {RECIPIENT}")
        self.assertTrue(self.store.is_active(RECIPIENT))
        self.assertIn("Подтвердить отключение", str(self.api.messages[-1]["reply_markup"]))
        await self.callback(ADMIN, f"disable_confirm:{RECIPIENT}")
        self.assertFalse(self.store.is_active(RECIPIENT))
        await self.command(ADMIN, "/retry")
        self.assertEqual(self.api.notifications(), [])
        self.assertEqual(self.store.counts(), {"cancelled": 1})
        await self.callback(ADMIN, "recipients:disabled:0")
        self.assertIn(f"admin:recipient:{RECIPIENT}", str(self.api.edits[-1]["reply_markup"]))
        await self.callback(ADMIN, f"enable:{RECIPIENT}")
        self.assertTrue(self.store.is_active(RECIPIENT))
        await self.command(ADMIN, "/retry")
        self.assertEqual(self.api.notifications(), [])
        await self.callback(ADMIN, "diagnostic_test")
        received, = self.api.notifications()
        self.assertEqual(received["chat_id"], ADMIN)
        self.assertIn("Проверка доставки", received["text"])
        self.assertEqual(received["parse_mode"], "HTML")
        self.assertEqual(self.store.counts(), {"cancelled": 1})
        button = received["reply_markup"]["inline_keyboard"][0][0]
        self.assertEqual(urlsplit(button["url"]).hostname, "yandex.ru")

    async def test_engineering_replay_reports_only_to_admin(self):
        self.store.add(RECIPIENT)
        await self.callback(ADMIN, "diagnostic_replay")
        self.assertEqual(self.api.messages, [])
        report, = self.api.edits
        self.assertEqual(report["chat_id"], ADMIN)
        self.assertIn("кадров 12", report["text"])
        self.assertIn("Новых записей · 4", report["text"])
        self.assertEqual(self.store.counts(), {})
        with closing(sqlite3.connect(self.path.with_name("state-parser.db"))) as db:
            self.assertEqual(db.execute("SELECT name FROM parser_source").fetchone(), ("replay",))
            events = {identifier: json.loads(payload) for identifier, payload
                      in db.execute("SELECT trfev, payload FROM parser_events")}
        self.assertEqual(set(events), {"A", "B", "D", "E"})
        self.assertEqual(events["A"]["location"]["coordinates"], events["B"]["location"]["coordinates"])
        self.assertEqual(events["D"]["location"]["method"], "simulated_projection")
        await self.restart()
        await self.callback(ADMIN, "diagnostics")
        self.assertIn("Последний Replay · кадров 12", self.api.edits[-1]["text"])

    async def test_synthetic_actions_are_isolated_and_live_queue_fans_out(self):
        await self.command(ADMIN, f"/add {RECIPIENT}")
        await self.command(ADMIN, f"/add {OTHER_RECIPIENT}")
        for command in ("/demo", "/test", "/replay"):
            await self.command(ADMIN, command)
            self.assertIn("<b>Диагностика</b>", self.api.messages[-1]["text"])
        for action in ("demo", "demo_confirm", "tools", "test", "replay"):
            await self.callback(ADMIN, action)
            self.assertIn("<b>Диагностика</b>", self.api.edits[-1]["text"])
        self.assertFalse(self.store.enqueue("demo:example", {"source": "client_demo", "origin": "synthetic"}))
        self.assertFalse(self.store.enqueue("test:example", {"origin": "delivery_test"}))
        self.assertFalse(self.enqueue_live("not-live", origin="synthetic"))
        self.assertEqual(self.api.notifications(), [])
        self.assertEqual(self.store.counts(), {})
        with self.store.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM telegram_events").fetchone()[0], 0)
        self.assertTrue(self.enqueue_live("production-alert"))
        await self.restart(MOCK_LIVE_BOUNDS)
        self.assertEqual([msg["chat_id"] for msg in self.api.notifications()], [RECIPIENT, OTHER_RECIPIENT])
        self.assertEqual(self.store.counts(), {"sent": 2})
        await self.restart(MOCK_LIVE_BOUNDS)
        await self.callback(ADMIN, "demo_confirm")
        await self.command(ADMIN, "/retry")
        self.assertEqual(self.api.notifications(), [])
        self.assertEqual(self.store.counts(), {"sent": 2})

    async def test_legacy_synthetic_deliveries_are_cancelled_and_history_is_preserved(self):
        self.store.add(RECIPIENT)
        old = (
            ("replay:pending", "pending"),
            ("demo:failed", "failed"),
            ("test:pending", "pending"),
            ("demo:sent", "sent"),
        )
        with self.store.connection() as db:
            db.executemany("INSERT INTO telegram_events VALUES (?, '{}')", [(key,) for key, _ in old])
            db.executemany("INSERT INTO telegram_deliveries (event_key, chat_id, status) VALUES (?, ?, ?)",
                           [(key, RECIPIENT, status) for key, status in old])
        await self.restart(MOCK_LIVE_BOUNDS)
        self.assertTrue(self.store.is_active(RECIPIENT))
        self.assertEqual(self.api.notifications(), [])
        self.assertEqual(self.store.counts(), {"cancelled": 3, "sent": 1})
        self.assertFalse(self.store.enqueue("replay:late", {"source": "replay"}))
        await self.command(ADMIN, "/retry")
        self.assertEqual(self.api.notifications(), [])
        self.assertEqual(self.store.counts(), {"cancelled": 3, "sent": 1})
        with self.store.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM telegram_events").fetchone()[0], len(old))

    async def test_live_delivery_checks_bounds_and_requires_an_event_point(self):
        self.store.add(RECIPIENT)
        self.enqueue_live("inside")
        self.enqueue_live("outside", location={"coordinates": {"latitude": 85.05, "longitude": -179.99}})
        self.enqueue_live("swapped", location={"coordinates": {"latitude": 38.9752, "longitude": 45.0349}})
        self.enqueue_live("fixture-with-link", location=None, event_url=(
            "https://yandex.ru/maps/35/krasnodar/probki/?ll=38.975200,45.034900&trfev=fixture-with-link"
        ))
        self.assertFalse(self.enqueue_live("saved", source="real_capture", origin="real"))
        self.assertFalse(self.enqueue_live("unconfirmed", confirmed=False))
        await self.restart(MOCK_LIVE_BOUNDS)
        received, = self.api.messages
        self.assertEqual(received["chat_id"], RECIPIENT)
        self.assertTrue(received["text"].startswith("<b>🚨 Новое ДТП</b>"))
        await self.callback(ADMIN, "demo_confirm")
        self.assertIn("<b>Диагностика</b>", self.api.edits[-1]["text"])
        self.assertEqual(self.store.counts(), {"cancelled": 3, "sent": 1})

    async def test_status_history_and_delivery_statistics(self):
        await self.restart(Bounds(38.9, 45, 39.1, 45.1))
        self.handlers.set_monitor_status("running", {
            "frame_available": True, "application_ready": True, "status": "events",
            "data_freshness": "unverified", "confirmed": 1, "read_errors": 0,
        })
        await self.callback(ADMIN, "status")
        status = self.api.edits[-1]["text"]
        self.assertIn("<b>LIVE</b>", status)
        self.assertIn("Свежесть дорожных данных · Не подтверждена", status)
        self.assertIn("ДТП в последнем наблюдении · 1", status)
        self.assertNotIn("🟢", status)
        self.store.add(RECIPIENT)
        await self.callback(RECIPIENT, "status", section="user")
        self.assertIn("Мониторинг временно недоступен", self.api.edits[-1]["text"])
        self.handlers.set_monitor_status("running", self.handlers.latest_cycle | {"data_freshness": "confirmed"})
        await self.callback(RECIPIENT, "status", section="user")
        self.assertIn("Уведомления будут поступать автоматически", self.api.edits[-1]["text"])

        start = datetime.fromisoformat(today_utc()[0])
        with event_store(self.store.live_parser_path) as db, db:
            ParserState(db, None, "yandex_live")
            for index in range(7):
                timestamp = (start + timedelta(minutes=index - 1)).isoformat()
                payload = json.dumps({"location": {"address": f"Улица <{index}>"}})
                status = "REMOVED" if index == 1 else "ACTIVE"
                db.execute("""
                    INSERT INTO parser_events (trfev, payload, first_seen_at, status) VALUES (?, ?, ?, ?)
                """, (str(index), payload, timestamp, status))
        await self.callback(ADMIN, "history:today:0")
        self.assertIn("Улица &lt;6&gt;", self.api.edits[-1]["text"])
        self.assertIn("admin:history:today:1", str(self.api.edits[-1]["reply_markup"]))
        self.assertNotIn("Активная отметка ДТП", self.api.edits[-1]["text"])
        await self.callback(ADMIN, "history:today:1")
        self.assertIn("Отметка снята с карты", self.api.edits[-1]["text"])
        self.assertNotIn("Улица &lt;0&gt;", self.api.edits[-1]["text"])

        self.store.add(RECIPIENT)
        for identifier in ("old", "today"):
            self.assertTrue(self.enqueue_live(identifier))
            self.store.finish_attempt(f"live:{identifier}", RECIPIENT, None)
        with self.store.connection() as db:
            db.execute("UPDATE telegram_deliveries SET sent_at = NULL WHERE event_key = 'live:old'")
        await self.callback(ADMIN, "stats")
        stats = self.api.edits[-1]["text"]
        self.assertIn("Доставлено сегодня · 1", stats)
        self.assertIn("Доставлено всего · 2", stats)
        self.assertIn("Прежних отправок без даты · 1", stats)

    async def test_one_run_connects_local_chromium_cards_to_telegram_and_persists_ids(self):
        config_path, image = pilot_fixture(Path(self.directory.name))
        profile = LiveProfile.load(config_path)
        detector = profile.detector_config.detector([image])
        scope = Bounds(38.9, 45, 39.1, 45.1)
        self.store.add(RECIPIENT)
        marks = []
        for x, y, scale, title, identifier in (
            (60, 40, .75, "ДТП", "fixture-a"),
            (130, 110, 1.0, "Дорожные работы", "works"),
            (210, 70, 1.5, "ДТП", "fixture-b"),
        ):
            pixels, = scaled_templates([image], (scale,))
            height, width = pixels.shape
            marks.append({"id": identifier, "title": title, "x": x, "y": y, "width": width, "height": height,
                          "rgba": cv.cvtColor(pixels, cv.COLOR_GRAY2RGBA).ravel().tolist()})

        async def run_monitor(response_status=200, *, cycles=2):
            document = OBSERVED_DOM.replace(
                'aria-checked="true">Дорожные события',
                'aria-checked="false" onclick="this.setAttribute(\'aria-checked\', \'true\')">Дорожные события',
            ).replace(
                "let marks = [{x:80, y:65, title:'ДТП', id:'fixture-trfev'}];",
                f"let marks = {json.dumps(marks)};",
            ).replace(
                '<div class="traffic-road-event-content-view__title"></div>',
                '<div class="traffic-road-event-content-view__title"></div>'
                '<div class="traffic-road-event-content-view__description">Тест (45.0349, 38.9752)</div>'
                '<div class="traffic-road-event-content-view__time">1 января, 08:15</div>'
                '<a class="traffic-road-event-content-view__source-link">Тестовый автор</a>',
            )

            @contextmanager
            def browser(_, width, height, wait_ms, *, adapter, live_permit):
                channel = os.environ.get("PARSER_TEST_CHANNEL")
                with open_controller(channel, width, height, wait_ms, adapter=adapter) as controller:
                    intercept(controller, adapter, status=response_status, document=document)
                    yield controller

            handlers = TelegramHandlers(ADMIN, self.store, scope)
            job = LiveMonitor(profile, profile.authorize("локальная фикстура"), detector, CycleConfig(cycles, 1), handlers)
            with (patch("traffic_bot.live.open_controller", side_effect=browser),
                  self.assertLogs("traffic_bot.live", level="INFO") as logs):
                await job.start(self.app)
                await asyncio.wait_for(job.task, timeout=25)
            return logs.output

        logs = await run_monitor()
        self.assertIn("кандидатов 3 · подтверждено 2 · новых 2 · дубликатов 0 · доставлено 2 · ошибок 0", logs[0])
        self.assertIn("новых 0 · дубликатов 2 · доставлено 0", logs[1])
        self.assertEqual(len(self.api.messages), 2)
        parsed_ids = set()
        for message in self.api.messages:
            self.assertEqual(message["chat_id"], RECIPIENT)
            self.assertTrue(message["text"].startswith("<b>🚨 Новое ДТП</b>"))
            self.assertIn("Время в карточке: 1 января, 08:15", message["text"])
            self.assertIn("Источник: Яндекс Карты", message["text"])
            self.assertNotIn("Тестовый автор", message["text"])
            link = message["reply_markup"]["inline_keyboard"][0][0]["url"]
            parsed_ids.add(parse_qs(urlsplit(link).query)["trfev"][0])
        self.assertEqual(parsed_ids, {"fixture-a", "fixture-b"})

        await self.restart(scope)
        marks[-1]["id"] = "fixture-c"
        logs = await run_monitor()
        self.assertIn("новых 1 · дубликатов 1 · доставлено 1", logs[0])
        self.assertEqual(len(self.api.messages), 1)
        self.assertEqual(self.store.counts(), {"sent": 3})
        with closing(sqlite3.connect(self.path.with_name("state-live-parser.db"))) as db:
            saved = db.execute("""
                SELECT trfev, payload, status, observations FROM parser_events ORDER BY trfev
            """).fetchall()
        self.assertEqual([(identifier, status, count) for identifier, _, status, count in saved],
                         [("fixture-a", "ACTIVE", 4), ("fixture-b", "ACTIVE", 2), ("fixture-c", "ACTIVE", 2)])
        for _, payload, _, _ in saved:
            event = json.loads(payload)
            self.assertIsNone(event["card"]["source"])
            self.assertLessEqual(event["first_seen_at"], event["last_seen_at"])

        await self.restart(scope)
        await run_monitor(response_status=lambda request: 503 if request <= 2 else 200, cycles=3)
        diagnostic, recovery = self.api.messages
        self.assertTrue(all(message["chat_id"] == ADMIN for message in (diagnostic, recovery)))
        self.assertIn("Проблема с источником", diagnostic["text"])
        self.assertIn("Чтение источника восстановлено", recovery["text"])
        self.assertIn("Свежесть дорожных данных пока не подтверждена", recovery["text"])

    async def test_pause_and_pending_recovery_after_restarts(self):
        await self.restart(MOCK_LIVE_BOUNDS)
        self.store.add(RECIPIENT)
        await self.callback(ADMIN, "pause")
        self.assertIn("Возобновить рассылку", str(self.api.edits[-1]["reply_markup"]))
        self.assertTrue(self.enqueue_live("while-paused"))
        await self.restart(MOCK_LIVE_BOUNDS)
        self.assertEqual(self.api.notifications(), [])
        self.assertEqual(self.store.counts(), {"pending": 1})
        await self.callback(ADMIN, "resume")
        self.assertIn("Приостановить рассылку", str(self.api.edits[-1]["reply_markup"]))
        self.assertEqual([m["chat_id"] for m in self.api.notifications()], [RECIPIENT])
        self.assertTrue(self.enqueue_live("before-shutdown"))
        await self.restart(MOCK_LIVE_BOUNDS)
        self.assertEqual([m["chat_id"] for m in self.api.notifications()], [RECIPIENT])
        self.assertEqual(self.store.counts(), {"sent": 2})
        await self.restart(MOCK_LIVE_BOUNDS)
        self.assertEqual(self.api.notifications(), [])

    async def test_error_isolated_and_retry_after_restart(self):
        await self.restart(MOCK_LIVE_BOUNDS)
        self.store.add(RECIPIENT)
        self.store.add(OTHER_RECIPIENT)
        self.assertTrue(self.enqueue_live("retry"))
        self.api.fail_for.add(RECIPIENT)
        with self.assertLogs("traffic_bot.delivery", "WARNING") as log:
            await self.command(ADMIN, "/retry")
        self.assertIn("Forbidden", log.output[0])
        self.assertNotIn("test transport error", log.output[0])
        self.assertEqual([m["chat_id"] for m in self.api.notifications()], [OTHER_RECIPIENT])
        self.assertEqual(self.store.counts(), {"failed": 1, "sent": 1})
        await self.restart(MOCK_LIVE_BOUNDS)
        await self.callback(ADMIN, "retry")
        self.assertEqual([m["chat_id"] for m in self.api.notifications()], [RECIPIENT])
        self.assertEqual(self.store.counts(), {"sent": 2})

    async def test_idempotent_enqueue_retains_initial_recipients(self):
        await self.restart(MOCK_LIVE_BOUNDS)
        self.store.add(RECIPIENT)
        self.assertTrue(self.enqueue_live("one"))
        self.store.add(OTHER_RECIPIENT)
        self.assertFalse(self.enqueue_live("one"))
        await self.command(ADMIN, "/retry")
        self.assertEqual([m["chat_id"] for m in self.api.notifications()], [RECIPIENT])


class NotificationTests(unittest.TestCase):
    def test_live_launch_requires_access_before_starting_telegram_or_browser(self):
        with tempfile.TemporaryDirectory() as directory:
            config, _ = pilot_fixture(Path(directory))
            argv = ["traffic_bot", "--live-profile", str(config)]
            with (patch.object(sys, "argv", argv), patch("traffic_bot.__main__.Application.builder") as builder,
                  patch("traffic_bot.__main__.settings", return_value={
                      "TELEGRAM_BOT_TOKEN": "12345:offline-mock", "TELEGRAM_ADMIN_ID": "101",
                      "TELEGRAM_DB_PATH": "", "TELEGRAM_LIVE_BOUNDS": "38.9,45,39.1,45.1",
                  }), redirect_stderr(StringIO()) as stderr, self.assertRaises(SystemExit) as action):
                main()
            self.assertEqual(action.exception.code, 2)
            self.assertIn("подтверждение допустимого режима", stderr.getvalue())
            builder.assert_not_called()

    def test_missing_fields(self):
        text, markup = notification({
            "source": "yandex_live", "card": {"address": None, "shown_time": None, "description": None},
        })
        self.assertEqual(text, "<b>🚨 Новое ДТП</b>\n\nИсточник: Яндекс Карты")
        self.assertIsNone(markup)

    def test_approximate_location_and_time_label(self):
        text, markup = notification({
            "source": "yandex_live",
            "card": {"shown_time": "2 декабря, 10:28", "description": "Средний ряд"},
            "location": {"coordinates": {"latitude": 45.03, "longitude": 39.03}, "accuracy": "approximate"},
        })
        self.assertIn("45.030000, 39.030000 (приблизительно)", text)
        self.assertIn("Время в карточке: 2 декабря, 10:28", text)
        self.assertIn("📝 Средний ряд", text)
        button = markup.inline_keyboard[0][0]
        self.assertEqual(button.text, "📍 Открыть на карте")
        query = parse_qs(urlsplit(button.url).query)
        self.assertEqual(query["ll"], ["39.030000,45.030000"])
        self.assertEqual(query["pt"], query["ll"])

    def test_live_event_html_timestamp_and_event_url(self):
        event = {
            "source": "yandex_live", "trfev": "fixture-id", "first_seen_at": "2026-12-02T21:43:00+00:00",
            "card": {"address": "Ростовское <шоссе>", "shown_time": "2 декабря, 17:41",
                     "description": "<b>Средний ряд</b> & " + "😀" * 2000, "source": "Тестовый автор"},
            "event_url": "https://yandex.com/maps/35/krasnodar/traffic/?ll=39.01,45.04&trfev=fixture-id",
        }
        text, markup = notification(event)
        self.assertIn("<b>Ростовское &lt;шоссе&gt;</b>", text)
        self.assertIn("&lt;b&gt;Средний ряд&lt;/b&gt; &amp;", text)
        self.assertLess(len(text.encode("utf-16-le")) // 2, 4096)
        self.assertIn("Время в карточке: 2 декабря, 17:41", text)
        self.assertNotIn("00:43", text)
        self.assertNotIn("Тестовый автор", text)
        self.assertNotIn("fixture-id", text)
        self.assertEqual(markup.inline_keyboard[0][0].url, event["event_url"])

        text, link_markup = notification({**event, "card": {"shown_time": "2026-12-02T14:41:00Z"}})
        self.assertNotIn("📍", text)
        self.assertEqual(link_markup.inline_keyboard[0][0].url, event["event_url"])
        self.assertIn("Время в карточке: 17:41 МСК", text)
        self.assertNotIn("45.04", text)
        text, markup = notification({**event, "card": {}, "status": "REMOVED", "trfev": "different-id"})
        self.assertIn("🟢 Отметка снята с карты", text)
        self.assertNotIn("Время в карточке", text)
        self.assertIsNone(markup)
