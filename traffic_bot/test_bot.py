"""Exercise real Telegram handler dispatch with a local Bot API transport."""

import asyncio
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing, contextmanager, redirect_stderr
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
from traffic_parser.browser import open_controller
from traffic_parser.live_profile import LiveProfile
from traffic_parser.test_yandex import OBSERVED_DOM, intercept, pilot_fixture

from .__main__ import main
from .bot import TelegramHandlers, log_update_error
from .delivery import notification
from .live import LiveMonitor
from .storage import TelegramStore


ADMIN = 101
RECIPIENT = 202
OTHER_RECIPIENT = 303


def user(identifier):
    return {"id": identifier, "is_bot": False, "first_name": "Test user"}


class MockTelegramAPI(BaseRequest):
    def __init__(self):
        self.messages = []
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
        elif api_method == "sendMessage":
            chat_id = params["chat_id"]
            if chat_id in self.fail_for:
                response = {"ok": False, "error_code": 403, "description": "Forbidden: test transport error"}
                return 403, json.dumps(response).encode()
            self.messages.append(params)
            result = {
                "message_id": len(self.messages), "date": 1_700_000_000,
                "chat": {"id": chat_id, "type": "private"}, "text": params["text"],
            }
        elif api_method == "answerCallbackQuery":
            self.callbacks.append(params)
            result = True
        else:
            raise AssertionError(f"Unexpected mock API method {api_method}")
        return 200, json.dumps({"ok": True, "result": result}).encode()

    def notifications(self):
        return [msg for msg in self.messages if msg["text"].startswith("🧪 ДЕМО")]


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
        handlers = TelegramHandlers(ADMIN, self.store, live_bounds)
        self.app = (Application.builder().token("12345:offline-mock")
                    .request(self.api).get_updates_request(self.api).concurrent_updates(False)
                    .post_init(handlers.recover_pending).build())
        handlers.register(self.app)
        self.app.add_error_handler(log_update_error)
        await self.app.initialize()
        await self.app.post_init(self.app)

    async def restart(self, live_bounds=None):
        await self.app.shutdown()
        await self.open_app(live_bounds)

    async def update(self, data):
        self.sequence += 1
        update = Update.de_json({"update_id": self.sequence, **data}, self.app.bot)
        await self.app.process_update(update)

    async def command(self, identifier, text, *, group=False):
        chat = {"id": -800, "type": "group"} if group else {"id": identifier, "type": "private"}
        await self.update({"message": {
            "message_id": self.sequence + 1, "date": 1_700_000_000,
            "from": user(identifier), "chat": chat, "text": text,
            "entities": [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}],
        }})

    async def callback(self, identifier, action):
        await self.update({"callback_query": {
            "id": str(self.sequence + 1), "from": user(identifier), "chat_instance": "test-chat",
            "message": {"message_id": 90, "date": 1_700_000_000, "chat": {"id": identifier, "type": "private"}},
            "data": f"admin:{action}",
        }})

    async def test_admin_start_status_and_callback(self):
        await self.command(ADMIN, "/start")
        first = self.api.messages[-1]
        self.assertIn("Меню администратора", first["text"])
        self.assertIn("admin:demo", str(first["reply_markup"]))
        await self.callback(ADMIN, "status")
        self.assertIn("Активных получателей · 0", self.api.messages[-1]["text"])
        self.assertEqual(len(self.api.callbacks), 1)

    async def test_recipient_cannot_run_commands_or_callbacks(self):
        self.store.add(RECIPIENT)
        await self.command(RECIPIENT, "/start")
        self.assertIn("Рассылка активна", self.api.messages[-1]["text"])
        self.assertNotIn("reply_markup", self.api.messages[-1])
        for cmd in ("/admin", "/status", f"/add {OTHER_RECIPIENT}", f"/remove {RECIPIENT}",
                    f"/disable {RECIPIENT}", "/demo", "/replay", "/test", "/retry", "/pause", "/resume"):
            await self.command(RECIPIENT, cmd)
            self.assertIn("Доступ только", self.api.messages[-1]["text"])
        for action in ("status", "demo", "replay", "test", "retry", "pause", "resume"):
            await self.callback(RECIPIENT, action)
            self.assertTrue(self.api.callbacks[-1]["show_alert"])
        before = len(self.api.messages)
        await self.command(ADMIN, f"/add {OTHER_RECIPIENT}", group=True)
        self.assertEqual(len(self.api.messages), before)
        self.assertTrue(self.store.is_active(RECIPIENT))
        self.assertFalse(self.store.is_active(OTHER_RECIPIENT))
        self.assertEqual(self.api.notifications(), [])

    async def test_add_disable_and_cancel_queued_delivery(self):
        await self.command(ADMIN, f"/add {RECIPIENT}")
        self.assertTrue(self.store.is_active(RECIPIENT))
        self.store.enqueue("test:queued", {})
        await self.command(ADMIN, f"/remove {RECIPIENT}")
        self.assertFalse(self.store.is_active(RECIPIENT))
        await self.command(ADMIN, "/retry")
        self.assertEqual(self.api.notifications(), [])
        self.assertEqual(self.store.counts(), {"cancelled": 1})
        await self.command(ADMIN, f"/add {RECIPIENT}")
        await self.command(ADMIN, "/retry")
        self.assertEqual(self.api.notifications(), [])
        await self.callback(ADMIN, "test")
        received, = self.api.notifications()
        self.assertEqual(received["chat_id"], RECIPIENT)
        self.assertIn("проверка доставки", received["text"])
        button = received["reply_markup"]["inline_keyboard"][0][0]
        self.assertEqual(urlsplit(button["url"]).hostname, "yandex.ru")

    async def test_engineering_replay_reports_only_to_admin(self):
        self.store.add(RECIPIENT)
        await self.callback(ADMIN, "replay")
        report, = self.api.messages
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
        await self.command(ADMIN, "/status")
        self.assertIn("Последний Replay · кадров 12", self.api.messages[-1]["text"])

    async def test_client_demo_fans_out_and_restart_does_not_resend(self):
        await self.command(ADMIN, "/demo")
        self.assertIn("Сначала добавьте", self.api.messages[-1]["text"])
        await self.command(ADMIN, f"/add {RECIPIENT}")
        await self.command(ADMIN, f"/add {OTHER_RECIPIENT}")
        await self.callback(ADMIN, "demo")
        self.assertIn("новых примеров 2", self.api.messages[-1]["text"])
        received = self.api.notifications()
        self.assertEqual(len(received), 4)
        for chat_id in (RECIPIENT, OTHER_RECIPIENT):
            pairs = set()
            for message in received:
                if message["chat_id"] != chat_id:
                    continue
                self.assertIn("Краснодар", message["text"])
                self.assertIn("Вымышленный сценарий", message["text"])
                query = parse_qs(urlsplit(message["reply_markup"]["inline_keyboard"][0][0]["url"]).query)
                self.assertEqual(query["pt"], query["ll"])
                pairs.add(query["pt"][0])
            self.assertEqual(pairs, {"38.975200,45.034900", "39.027400,45.046800"})
        self.assertEqual(self.store.counts(), {"sent": 4})
        await self.restart()
        await self.command(ADMIN, "/demo")
        await self.command(ADMIN, "/retry")
        self.assertEqual(self.api.notifications(), [])
        self.assertEqual(self.store.counts(), {"sent": 4})

    async def test_legacy_replay_is_cancelled_on_restart_and_retry(self):
        self.store.add(RECIPIENT)
        arctic = {"source": "replay", "location": {"coordinates": {"latitude": 85.05, "longitude": -179.99}}}
        for identifier in ("pending", "failed", "sent"):
            self.store.enqueue(f"replay:{identifier}", arctic)
        self.store.finish_attempt("replay:failed", RECIPIENT, "Forbidden")
        self.store.finish_attempt("replay:sent", RECIPIENT, None)
        await self.restart()
        self.assertEqual(self.api.notifications(), [])
        self.assertEqual(self.store.counts(), {"cancelled": 2, "sent": 1})
        self.store.enqueue("replay:late", arctic)
        await self.command(ADMIN, "/retry")
        self.assertEqual(self.api.notifications(), [])
        self.assertEqual(self.store.counts(), {"cancelled": 3, "sent": 1})

    async def test_live_delivery_checks_bounds_and_requires_an_event_point(self):
        self.store.add(RECIPIENT)
        live = {"source": "yandex_live", "origin": "live", "confirmed": True}
        inside = {**live, "location": {"coordinates": {"latitude": 45.0349, "longitude": 38.9752}}}
        self.store.enqueue("live:no-bounds", inside)
        await self.command(ADMIN, "/retry")
        self.store.enqueue("live:inside", inside)
        self.store.enqueue("live:outside", {
            **live, "location": {"coordinates": {"latitude": 85.05, "longitude": -179.99}},
        })
        self.store.enqueue("live:swapped", {
            **live, "location": {"coordinates": {"latitude": 38.9752, "longitude": 45.0349}},
        })
        self.store.enqueue("live:link-with-center-only", {
            **live, "trfev": "fixture-with-link",
            "event_url": "https://yandex.ru/maps/35/krasnodar/probki/?ll=38.975200,45.034900&trfev=fixture-with-link",
        })
        self.store.enqueue("live:saved", {**inside, "source": "real_capture", "origin": "real"})
        await self.restart(Bounds(38.9, 45, 39.1, 45.1))
        received, = self.api.messages
        self.assertEqual(received["chat_id"], RECIPIENT)
        self.assertTrue(received["text"].startswith("🚨 ДТП — Краснодар"))
        self.assertEqual(self.store.counts(), {"cancelled": 5, "sent": 1})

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

        async def run_monitor(response_status=200):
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
            job = LiveMonitor(profile, profile.authorize("локальная фикстура"), detector, CycleConfig(2, 1), handlers)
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
            self.assertTrue(message["text"].startswith("🚨 ДТП — Краснодар"))
            self.assertIn("Время в карточке · 1 января, 08:15", message["text"])
            self.assertNotIn("Впервые обнаружено", message["text"])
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
        await run_monitor(response_status=503)
        diagnostic, = self.api.messages
        self.assertEqual(diagnostic["chat_id"], ADMIN)
        self.assertIn("Ошибка чтения Яндекс Карт", diagnostic["text"])

    async def test_pause_and_pending_recovery_after_restarts(self):
        self.store.add(RECIPIENT)
        await self.callback(ADMIN, "pause")
        await self.command(ADMIN, "/test")
        await self.restart()
        self.assertEqual(self.api.notifications(), [])
        self.assertEqual(self.store.counts(), {"pending": 1})
        await self.callback(ADMIN, "resume")
        self.assertEqual([m["chat_id"] for m in self.api.notifications()], [RECIPIENT])
        self.store.enqueue("test:before_shutdown", {"origin": "delivery_test"})
        await self.restart()
        self.assertEqual([m["chat_id"] for m in self.api.notifications()], [RECIPIENT])
        self.assertEqual(self.store.counts(), {"sent": 2})
        await self.restart()
        self.assertEqual(self.api.notifications(), [])

    async def test_error_isolated_and_retry_after_restart(self):
        self.store.add(RECIPIENT)
        self.store.add(OTHER_RECIPIENT)
        self.api.fail_for.add(RECIPIENT)
        with self.assertLogs("traffic_bot.delivery", "WARNING") as log:
            await self.command(ADMIN, "/test")
        self.assertIn("Forbidden", log.output[0])
        self.assertNotIn("test transport error", log.output[0])
        self.assertEqual([m["chat_id"] for m in self.api.notifications()], [OTHER_RECIPIENT])
        self.assertEqual(self.store.counts(), {"failed": 1, "sent": 1})
        await self.restart()
        await self.callback(ADMIN, "retry")
        self.assertEqual([m["chat_id"] for m in self.api.notifications()], [RECIPIENT])
        self.assertEqual(self.store.counts(), {"sent": 2})

    async def test_idempotent_enqueue_retains_initial_recipients(self):
        self.store.add(RECIPIENT)
        self.store.enqueue("test:one", {})
        self.store.add(OTHER_RECIPIENT)
        self.store.enqueue("test:one", {})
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
        text, markup = notification({"card": {"address": None, "shown_time": None, "description": None}})
        self.assertTrue(text.startswith("🧪 ДЕМО"))
        self.assertIn("Местоположение не указано", text)
        self.assertNotIn("🕒", text)
        self.assertNotIn("📝", text)
        self.assertIsNone(markup)

    def test_approximate_location_and_time_label(self):
        text, markup = notification({
            "card": {"shown_time": "2 декабря, 10:28", "description": "Средний ряд"},
            "location": {"coordinates": {"latitude": 45.03, "longitude": 39.03}, "accuracy": "approximate"},
        })
        self.assertIn("45.030000, 39.030000 (приблизительно)", text)
        self.assertIn("Время в карточке · 2 декабря, 10:28", text)
        self.assertIn("📝 Средний ряд", text)
        button = markup.inline_keyboard[0][0]
        self.assertEqual(button.text, "Открыть на карте")
        query = parse_qs(urlsplit(button.url).query)
        self.assertEqual(query["ll"], ["39.030000,45.030000"])
        self.assertEqual(query["pt"], query["ll"])
