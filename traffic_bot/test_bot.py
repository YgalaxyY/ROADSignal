"""Exercise real Telegram handler dispatch with a local Bot API transport."""

import asyncio
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing, contextmanager, nullcontext, redirect_stderr
from dataclasses import replace
from datetime import datetime, timedelta
from functools import partial
from io import StringIO
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import cv2 as cv
from playwright.sync_api import Error as PlaywrightError
from telegram import Update
from telegram.ext import Application
from telegram.request import BaseRequest

from experiments.traffic_canvas.core import CycleConfig
from experiments.traffic_canvas.coverage import Bounds
from experiments.traffic_canvas.probe import scaled_templates
from experiments.traffic_canvas.state import event_store
from traffic_parser.__main__ import run as run_parser
from traffic_parser.browser import open_controller
from traffic_parser.history import ParserState
from traffic_parser.live_profile import LiveProfile
from traffic_parser.test_yandex import OBSERVED_DOM, intercept, pilot_fixture

from .__main__ import main
from .bot import TelegramHandlers, log_update_error
from .delivery import notification
from .live import LiveMapAdapter, LiveMonitor, ManagedLiveExit
from .map_pause import incident_id, pause_notice
from .storage import TelegramStore
from .ui import today_utc


ADMIN = 101
RECIPIENT = 202
OTHER_RECIPIENT = 303
MOCK_LIVE_BOUNDS = Bounds(38.9, 45, 39.1, 45.1)


def user(identifier, name="Test user"):
    return {"id": identifier, "is_bot": False, "first_name": name}


def admin_button(screen, prefix):
    """Press a button actually rendered by the bot, including its revision or nonce."""
    data, = [button["callback_data"] for row in screen["reply_markup"]["inline_keyboard"]
             for button in row if button.get("callback_data", "").startswith(f"admin:{prefix}")]
    if len(data.encode()) > 64:
        raise AssertionError("Telegram callback data exceeds 64 bytes")
    return data.removeprefix("admin:")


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
                if msg["text"].startswith(("<b>🧪 Проверка доставки</b>", "<b>🚨 ДТП · Краснодар</b>"))]


class TelegramBotTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "state.db"
        self.sequence = 0
        await self.open_app()

    async def asyncTearDown(self):
        await self.app.shutdown()

    async def open_app(self, live_bounds=None, *, owner_only=False):
        self.store = TelegramStore(self.path)
        self.api = MockTelegramAPI()
        self.handlers = TelegramHandlers(ADMIN, self.store, live_bounds, live_enabled=live_bounds is not None,
                                         owner_only=owner_only)
        self.app = (Application.builder().token("12345:offline-mock")
                    .request(self.api).get_updates_request(self.api).concurrent_updates(False)
                    .post_init(self.handlers.recover_pending).build())
        self.handlers.register(self.app)
        self.app.add_error_handler(partial(log_update_error, recipient_id=ADMIN if owner_only else None))
        await self.app.initialize()
        await self.app.post_init(self.app)

    async def restart(self, live_bounds=None, *, owner_only=False):
        await self.app.shutdown()
        await self.open_app(live_bounds, owner_only=owner_only)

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

    async def plain_text(self, identifier, text, *, group=False):
        chat = {"id": -800, "type": "group"} if group else {"id": identifier, "type": "private"}
        await self.update({"message": {
            "message_id": self.sequence + 1, "date": 1_700_000_000,
            "from": user(identifier), "chat": chat, "text": text,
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

    async def test_admin_add_by_id_needs_private_confirmation_and_can_be_cancelled(self):
        self.store.add(ADMIN)
        await self.command(RECIPIENT, "/id")
        self.assertIn(str(RECIPIENT), self.api.messages[-1]["text"])
        self.assertIsNone(self.store.recipient(RECIPIENT))
        await self.command(ADMIN, "/admin")
        home = self.api.messages[-1]
        self.assertIn("Активных получателей · 0 без владельца", home["text"])
        self.assertIn("Владелец · подключён", home["text"])
        await self.callback(ADMIN, admin_button(home, "add"))
        await self.plain_text(RECIPIENT, str(RECIPIENT))
        await self.plain_text(ADMIN, str(RECIPIENT), group=True)
        self.assertIs(self.api.messages[-1], home)
        await self.plain_text(ADMIN, "123abc")
        self.assertIn("только цифры", self.api.messages[-1]["text"])
        await self.plain_text(ADMIN, str(ADMIN))
        self.assertIn("Владелец", self.api.messages[-1]["text"])
        await self.plain_text(ADMIN, str(RECIPIENT))
        confirm = admin_button(self.api.messages[-1], "add_confirm:")
        self.assertIsNone(self.store.recipient(RECIPIENT))
        await self.callback(ADMIN, "home")
        await self.callback(ADMIN, confirm)
        self.assertIn("устарела", self.api.edits[-1]["text"])
        self.assertIsNone(self.store.recipient(RECIPIENT))
        await self.callback(ADMIN, "add")
        await self.plain_text(ADMIN, str(RECIPIENT))
        confirm = admin_button(self.api.messages[-1], "add_confirm:")
        await self.callback(RECIPIENT, confirm)
        self.assertFalse(self.store.is_active(RECIPIENT))
        await self.callback(ADMIN, confirm)
        self.assertTrue(self.store.is_active(RECIPIENT))
        self.assertTrue(self.store.is_active(ADMIN))
        self.assertEqual(self.store.recipient_counts(ADMIN), {"active": 1})

    async def test_admin_delete_is_atomic_and_old_buttons_cannot_manage_new_request(self):
        self.store.add(ADMIN)
        await self.command(RECIPIENT, "/start")
        approve = admin_button(self.api.messages[-2], "approve:")
        await self.callback(ADMIN, approve)
        delete = admin_button(self.api.edits[-1], "delete:")
        self.assertTrue(self.enqueue_live("old-event"))
        await self.callback(ADMIN, delete)
        confirm = admin_button(self.api.edits[-1], "delete_confirm:")
        self.assertTrue(self.store.is_active(RECIPIENT))
        await self.callback(ADMIN, admin_button(self.api.edits[-1], "recipient:"))
        await self.callback(ADMIN, confirm)
        self.assertTrue(self.store.is_active(RECIPIENT))
        await self.callback(ADMIN, delete)
        await self.callback(ADMIN, admin_button(self.api.edits[-1], "delete_confirm:"))
        self.assertIsNone(self.store.recipient(RECIPIENT))
        self.assertTrue(self.store.is_active(ADMIN))
        with self.store.connection() as db:
            self.assertEqual(db.execute("SELECT event_key, chat_id FROM telegram_deliveries").fetchall(),
                             [("live:old-event", ADMIN)])
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        await self.command(RECIPIENT, "/start")
        approve_new = admin_button(self.api.messages[-2], "approve:")
        await self.callback(ADMIN, approve)
        await self.callback(ADMIN, f"approve:{RECIPIENT}")
        self.assertEqual(self.store.recipient(RECIPIENT).status, "pending")
        await self.callback(ADMIN, approve_new)
        await self.callback(ADMIN, delete)
        self.assertIn("устарела", self.api.edits[-1]["text"])
        self.assertTrue(self.store.is_active(RECIPIENT))
        self.assertFalse(self.enqueue_live("old-event"))
        self.assertTrue(self.enqueue_live("new-event"))
        await self.restart(MOCK_LIVE_BOUNDS)
        self.assertCountEqual([item["chat_id"] for item in self.api.notifications()], [ADMIN, ADMIN, RECIPIENT])

    async def test_admin_readd_ignores_reply_for_previous_delivery(self):
        self.store.add(RECIPIENT)
        key = "live:in-flight"
        self.assertTrue(self.enqueue_live("in-flight"))
        self.assertTrue(self.store.begin_attempt(key, RECIPIENT))
        revision = self.store.recipient(RECIPIENT).revision
        self.assertTrue(self.store.delete_recipient(RECIPIENT, owner_id=ADMIN, revision=revision))
        self.store.add(RECIPIENT)
        observed_at = (datetime.fromisoformat(today_utc()[1]) + timedelta(minutes=5)).isoformat()
        observed = {key: {"observed_at": observed_at, "event_status": "ACTIVE"}}
        with patch.object(self.store, "_live_events", return_value=observed):
            self.assertEqual(self.store.enqueue_observed(["in-flight"], observed_at=observed_at), 1)
        self.store.finish_attempt(key, RECIPIENT, None, message_id=28, message_kind="text",
                                  event_status="ACTIVE", details_pending=True)
        self.store.finish_attempt(key, RECIPIENT, "Forbidden")
        query = "SELECT status, attempts, message_id, message_details_pending FROM telegram_deliveries"
        with self.store.connection() as db:
            self.assertEqual(db.execute(query).fetchall(), [("pending", 0, None, 0)])
        self.assertTrue(self.store.begin_attempt(key, RECIPIENT))
        self.store.finish_attempt(key, RECIPIENT, None, message_id=29, message_kind="text",
                                  event_status="ACTIVE", details_pending=True)
        with self.store.connection() as db:
            self.assertEqual(db.execute(query).fetchall(), [("sent", 1, 29, 1)])

    async def test_admin_protected_owner_pagination_declined_and_expiration(self):
        self.store.add(ADMIN)
        owner = self.store.recipient(ADMIN)
        await self.command(ADMIN, f"/remove {ADMIN}")
        self.assertIn("Владелец", self.api.messages[-1]["text"])
        await self.callback(ADMIN, f"delete:{ADMIN}:{owner.revision}:active:0")
        self.assertIn("Владелец", self.api.edits[-1]["text"])
        self.assertFalse(self.store.delete_recipient(ADMIN, owner_id=ADMIN, revision=owner.revision))
        for identifier in range(500, 506):
            self.store.add(identifier)
        await self.callback(ADMIN, "recipients")
        self.assertIn("Страница 1 из 2", self.api.edits[-1]["text"])
        await self.callback(ADMIN, admin_button(self.api.edits[-1], "recipients:active:1"))
        page = self.api.edits[-1]
        self.assertNotIn(f"recipient:{ADMIN}:", str(page["reply_markup"]))
        await self.callback(ADMIN, admin_button(page, "recipient:500:"))
        await self.callback(ADMIN, admin_button(self.api.edits[-1], "recipients:active:1"))
        self.assertIn("Страница 2 из 2", self.api.edits[-1]["text"])
        await self.command(RECIPIENT, "/start")
        await self.callback(ADMIN, admin_button(self.api.messages[-2], "decline:"))
        await self.callback(ADMIN, "recipients:declined:0")
        await self.callback(ADMIN, admin_button(self.api.edits[-1], f"recipient:{RECIPIENT}:"))
        await self.callback(ADMIN, admin_button(self.api.edits[-1], "enable:"))
        self.assertTrue(self.store.is_active(RECIPIENT))
        await self.callback(ADMIN, admin_button(self.api.edits[-1], "disable:"))
        confirm = admin_button(self.api.edits[-1], "disable_confirm:")
        self.handlers.pending_action = replace(self.handlers.pending_action, expires=0)
        await self.callback(ADMIN, confirm)
        self.assertTrue(self.store.is_active(RECIPIENT))
        self.assertEqual(self.store.recipient_counts(ADMIN), {"active": 7})

    async def test_auto_map_recovery_has_no_manual_restart_even_on_old_buttons(self):
        adapter = LiveMapAdapter(Mock(), None, self.store)
        adapter.east_page = object()
        adapter.guard_navigation("https://yandex.ru/showcaptcha?secret=hidden", False, adapter.east_page)
        self.handlers.set_monitor_status("failed")
        resume = self.handlers.request_map_resume = Mock(return_value=True)
        await self.command(ADMIN, "/admin")
        screen = self.api.messages[-1]
        self.assertIn("восток", screen["text"])
        self.assertIn("вложенном", screen["text"])
        self.assertNotIn("secret", screen["text"])
        self.assertIn("Проверю карту автоматически не раньше", screen["text"])
        self.assertNotIn("map_help:", str(screen))
        record = self.store.live_restriction()
        notice, markup = pause_notice({**record, "other_city": True})
        self.assertIn("Жду восстановления карты другого города", notice)
        self.assertIsNone(markup)
        self.assertNotIn("Chrome", notice)
        await self.callback(ADMIN, f"map_help:{incident_id(record)}")
        self.assertIsNone(self.handlers.pending_action)
        self.assertIn("Проверю карту автоматически", self.api.edits[-1]["text"])
        self.store.set_live_restriction("HTTP 429", retry_after="120")
        await self.callback(ADMIN, "map_confirm:old")
        resume.assert_not_called()
        self.assertIn("HTTP 429", self.api.edits[-1]["text"])
        self.assertIn("Проверю карту автоматически", self.api.edits[-1]["text"])
        self.assertNotIn("map_confirm:", str(self.api.edits[-1]))
        await self.callback(ADMIN, "status")
        self.assertNotIn("map_help:", str(self.api.edits[-1]))

    async def test_manual_map_recovery_requires_owner_confirmation_for_current_pause(self):
        self.store.set_live_restriction("HTTP 403")
        self.handlers.set_monitor_status("failed")
        resume = self.handlers.request_map_resume = Mock(return_value=True)
        await self.command(ADMIN, "/admin")
        screen = self.api.messages[-1]
        help_action = admin_button(screen, "map_help:")
        await self.callback(ADMIN, help_action)
        confirm = admin_button(self.api.edits[-1], "map_confirm:")
        await self.callback(RECIPIENT, confirm)
        await self.callback(ADMIN, confirm, group=True)
        resume.assert_not_called()
        self.store.set_live_restriction("HTTP 403", retry_after="120")
        await self.callback(ADMIN, confirm)
        resume.assert_not_called()
        await self.callback(ADMIN, admin_button(self.api.edits[-1], "map_help:"))
        self.assertNotIn("map_confirm:", str(self.api.edits[-1]))
        self.store.set_live_restriction("HTTP 403")
        await self.callback(ADMIN, help_action)
        self.assertNotIn("map_confirm:", str(self.api.edits[-1]))
        await self.callback(ADMIN, admin_button(self.api.edits[-1], "map_help:"))
        confirm = admin_button(self.api.edits[-1], "map_confirm:")
        await self.callback(ADMIN, confirm)
        await self.callback(ADMIN, confirm)
        resume.assert_called_once_with(self.store.live_restriction())

    async def test_map_resume_reserves_one_worker_and_keeps_restriction(self):
        config, image = pilot_fixture(Path(self.directory.name))
        profile = LiveProfile.load(config)
        monitor = LiveMonitor(profile, profile.authorize(), profile.detector_config.detector([image]),
                              CycleConfig(None, profile.min_interval_ms), self.handlers)
        monitor.managed = True
        monitor.managed_exit = ManagedLiveExit.RESTRICTED
        app = Mock(running=True, bot=self.app.bot)
        stop = self.path.with_suffix(".stop")
        self.store.set_live_restriction("HTTP 429", retry_after="300")
        old = self.store.live_restriction()
        self.assertFalse(monitor.resume_from_admin(app, stop, old))
        self.store.set_live_restriction("CAPTCHA")
        self.assertFalse(monitor.resume_from_admin(app, stop, self.store.live_restriction()))
        self.store.set_live_restriction("HTTP 403")
        record = self.store.live_restriction()
        self.assertFalse(monitor.resume_from_admin(app, stop, old))
        monitor.scan = Mock()
        monitor.ensure_delivery_queue(app)
        delivery = monitor.delivery_task
        try:
            self.assertTrue(monitor.resume_from_admin(app, stop, record))
            self.assertFalse(monitor.resume_from_admin(app, stop, record))
            await monitor.task
            monitor.scan.assert_called_once()
            self.assertIs(delivery, monitor.delivery_task)
            self.assertEqual(self.store.live_restriction(), record)
        finally:
            await monitor.stop(app)

    async def test_map_pause_read_error_keeps_stop_watcher_and_does_not_restart_map(self):
        monitor = LiveMonitor(Mock(attach_map_preview=False), Mock(), Mock(), Mock(), self.handlers)
        monitor.managed_exit = ManagedLiveExit.RESTRICTED
        monitor.task = asyncio.get_running_loop().create_future()
        monitor.task.set_result(None)
        application = Mock(running=True)
        stop = self.path.with_suffix(".stop")
        self.store.set_live_restriction("CAPTCHA")
        record = self.store.live_restriction()
        monitor.send_diagnostic = Mock(side_effect=lambda *_: stop.touch())
        with (patch.object(self.store, "live_restriction", side_effect=[sqlite3.OperationalError(), record]),
              patch.object(monitor, "scan") as scan):
            await asyncio.wait_for(monitor.watch_managed(application, stop), 4)
        scan.assert_not_called()
        monitor.send_diagnostic.assert_called_once()
        application.stop_running.assert_called_once()
        self.assertEqual(self.store.live_restriction(), record)

    async def test_continuous_live_keeps_http_429_stop_across_restarts(self):
        config, image = pilot_fixture(Path(self.directory.name))
        profile = LiveProfile.load(config)
        detector = profile.detector_config.detector([image])
        handlers = TelegramHandlers(ADMIN, self.store, MOCK_LIVE_BOUNDS)
        monitor = LiveMonitor(profile, profile.authorize(), detector,
                              CycleConfig(None, profile.min_interval_ms), handlers)
        calls = []

        @contextmanager
        def browser(_, width, height, wait_ms, *, headless, adapter, live_permit):
            channel = os.environ.get("PARSER_TEST_CHANNEL")
            with open_controller(channel, width, height, wait_ms, headless=headless, adapter=adapter) as controller:
                calls.append(intercept(controller, adapter, status=429, headers={"Retry-After": "60"}))
                yield controller

        with (patch("traffic_bot.live.open_controller", side_effect=browser),
              patch.object(Application, "stop_running", autospec=True) as stop_app,
              self.assertLogs("traffic_bot.live", level="INFO") as logs):
            await asyncio.wait_for(monitor.start(self.app), timeout=25)
            await asyncio.wait_for(monitor.task, timeout=25)
        stop_app.assert_not_called()
        self.assertEqual([len(requests) for requests in calls], [1])
        self.assertIn("LIVE HTTP · статус 429", "\n".join(logs.output))

        reopened = TelegramStore(self.path)
        self.assertEqual(reopened.live_restriction()["reason"], "HTTP 429")
        handlers = TelegramHandlers(ADMIN, reopened, MOCK_LIVE_BOUNDS)
        monitor = LiveMonitor(profile, profile.authorize(), detector,
                              CycleConfig(None, profile.min_interval_ms), handlers)
        with (patch("traffic_bot.live.open_controller") as launch,
              self.assertLogs("traffic_bot.live", level="INFO") as logs):
            await monitor.start(self.app)
        launch.assert_not_called()
        self.assertIsNone(monitor.task)
        self.assertEqual(handlers.monitor_phase, "failed")
        self.assertIn("--resume-live", "\n".join(logs.output))

        monitor = LiveMonitor(profile, profile.authorize(), detector,
                              CycleConfig(1, profile.min_interval_ms), handlers, resume_live=True)
        with (patch("traffic_bot.live.open_controller") as launch,
              self.assertLogs("traffic_bot.live", level="WARNING") as logs):
            await monitor.start(self.app)
        launch.assert_not_called()
        self.assertIn("Retry-After", "\n".join(logs.output))
        after = reopened.live_restriction()["retry_not_before"]
        monitor = LiveMonitor(profile, profile.authorize(), detector,
                              CycleConfig(1, profile.min_interval_ms), handlers, resume_live=True)
        with (patch("traffic_bot.live.open_controller", side_effect=browser),
              patch("traffic_bot.live.time", return_value=after + 1),
              self.assertLogs("traffic_bot.live", level="INFO")):
            await monitor.start(self.app)
            await asyncio.wait_for(monitor.task, timeout=25)
        self.assertEqual([len(requests) for requests in calls], [1, 1])
        self.assertEqual(reopened.live_restriction()["reason"], "HTTP 429")

    async def test_shutdown_during_chromium_start_does_not_signal_a_restart(self):
        config, image = pilot_fixture(Path(self.directory.name))
        profile = LiveProfile.load(config)
        detector = profile.detector_config.detector([image])
        handlers = TelegramHandlers(ADMIN, self.store, MOCK_LIVE_BOUNDS)
        monitor = LiveMonitor(profile, profile.authorize(), detector,
                              CycleConfig(None, profile.min_interval_ms), handlers)
        loop = asyncio.get_running_loop()
        launch_entered = asyncio.Event()

        def fail_launch(*args, **kwargs):
            loop.call_soon_threadsafe(launch_entered.set)
            if not monitor.stop_event.wait(5):
                raise AssertionError("Monitor shutdown did not reach the browser worker")
            raise PlaywrightError("browser stopped during startup")

        with (patch("traffic_bot.live.open_controller", side_effect=fail_launch),
              patch.object(Application, "stop_running", autospec=True) as stop_app,
              self.assertLogs("traffic_bot.live", level="ERROR") as logs):
            startup = asyncio.create_task(monitor.start(self.app))
            await asyncio.wait_for(launch_entered.wait(), timeout=5)
            await monitor.stop(self.app)
            await startup
        stop_app.assert_not_called()
        self.assertEqual(self.api.messages, [])
        self.assertNotIn("Служба завершится с кодом 1", "\n".join(logs.output))

    async def test_owner_only_pilot_ignores_other_chats_and_never_delivers_to_them(self):
        self.store.add(ADMIN)
        self.store.add(RECIPIENT)
        self.enqueue_live("before-restart")
        await self.restart(MOCK_LIVE_BOUNDS, owner_only=True)
        self.assertEqual([msg["chat_id"] for msg in self.api.notifications()], [ADMIN])

        calls = list(self.api.calls)
        await self.command(OTHER_RECIPIENT, "/start")
        await self.command(RECIPIENT, "/admin")
        await self.callback(RECIPIENT, "status", section="user")
        await self.callback(ADMIN, "status", group=True)
        self.assertEqual(self.api.calls, calls)
        self.assertIsNone(self.store.recipient(OTHER_RECIPIENT))

        await self.command(ADMIN, f"/add {OTHER_RECIPIENT}")
        self.assertIn("только владельцу", self.api.messages[-1]["text"])
        self.assertIsNone(self.store.recipient(OTHER_RECIPIENT))

        self.enqueue_live("new-during-pilot")
        self.assertEqual(await self.handlers.delivery.send(self.app.bot), (1, 0))
        self.enqueue_live("retry-by-owner")
        self.assertTrue(self.store.begin_attempt("live:retry-by-owner", ADMIN))
        self.store.finish_attempt("live:retry-by-owner", ADMIN, "TimedOut")
        await self.command(ADMIN, "/retry")
        self.assertEqual([msg["chat_id"] for msg in self.api.notifications()], [ADMIN] * 3)
        self.assertTrue(self.store.enqueue("live:owner-target", {
            "trfev": "owner-target", "source": "yandex_live", "origin": "live", "confirmed": True,
        }, recipient_id=ADMIN))
        with self.store.connection() as db:
            self.assertEqual(db.execute("SELECT chat_id FROM telegram_deliveries WHERE event_key = ?",
                                        ("live:owner-target",)).fetchall(), [(ADMIN,)])
            self.assertEqual(db.execute("""
                SELECT count(*) FROM telegram_deliveries
                WHERE chat_id = ? AND status = 'pending' AND attempts = 0
            """, (RECIPIENT,)).fetchone(), (3,))

    async def test_recipient_cannot_run_commands_or_callbacks(self):
        self.store.add(RECIPIENT)
        await self.command(RECIPIENT, "/start")
        welcome = self.api.messages[-1]
        self.assertIn("Подписка активна", welcome["text"])
        self.assertIn("Получение данных с карты на паузе", welcome["text"])
        self.assertNotIn("admin:", str(welcome.get("reply_markup")))
        for word in ("DEMO", "Replay", "RES-001", "демо", "симулятор"):
            self.assertNotIn(word, welcome["text"])
        await self.callback(RECIPIENT, "status", section="user")
        self.assertFalse(self.api.edits)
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
        self.assertIn("Заявка отправлена", welcome["text"])
        self.assertFalse(self.store.is_active(RECIPIENT))
        self.assertTrue(self.enqueue_live("while-pending"))
        self.assertFalse(self.store.counts())
        await self.restart()
        await self.command(RECIPIENT, "/start")
        self.assertEqual([message["chat_id"] for message in self.api.messages], [RECIPIENT])
        await self.callback(ADMIN, "recipients:pending:0")
        self.assertIn(f"admin:recipient:{RECIPIENT}", str(self.api.edits[-1]["reply_markup"]))
        approve = admin_button(request, "approve:")
        await self.callback(ADMIN, approve, group=True)
        self.assertTrue(self.api.callbacks[-1]["show_alert"])
        self.assertFalse(self.store.is_active(RECIPIENT))
        await self.callback(ADMIN, approve)
        self.assertTrue(self.store.is_active(RECIPIENT))
        self.assertIn("Подписка активна", self.api.edits[-2]["text"])
        self.assertEqual(self.api.edits[-2]["chat_id"], RECIPIENT)
        self.assertEqual(self.api.edits[-2]["message_id"], 1)
        await self.callback(ADMIN, approve)
        self.assertEqual(len(self.api.messages), 1)
        self.assertIn("устарела", self.api.edits[-1]["text"])
        await self.command(OTHER_RECIPIENT, "/start")
        await self.callback(ADMIN, admin_button(self.api.messages[-2], "decline:"))
        await self.restart()
        await self.command(OTHER_RECIPIENT, "/start")
        self.assertEqual([message["chat_id"] for message in self.api.messages], [OTHER_RECIPIENT])
        self.assertIn("Заявка отклонена", self.api.messages[-1]["text"])
        self.assertFalse(self.store.is_active(OTHER_RECIPIENT))
        self.assertTrue(self.store.is_active(RECIPIENT))

    async def test_add_disable_and_cancel_queued_delivery(self):
        await self.command(ADMIN, f"/add {RECIPIENT}")
        self.assertTrue(self.store.is_active(RECIPIENT))
        self.assertTrue(self.enqueue_live("queued"))
        await self.command(ADMIN, f"/remove {RECIPIENT}")
        self.assertTrue(self.store.is_active(RECIPIENT))
        self.assertIn("Подтвердить отключение", str(self.api.messages[-1]["reply_markup"]))
        await self.callback(ADMIN, admin_button(self.api.messages[-1], "disable_confirm:"))
        self.assertFalse(self.store.is_active(RECIPIENT))
        await self.command(ADMIN, "/retry")
        self.assertEqual(self.api.notifications(), [])
        self.assertEqual(self.store.counts(), {"cancelled": 1})
        await self.callback(ADMIN, "recipients:disabled:0")
        self.assertIn(f"admin:recipient:{RECIPIENT}", str(self.api.edits[-1]["reply_markup"]))
        await self.callback(ADMIN, admin_button(self.api.edits[-1], f"recipient:{RECIPIENT}:"))
        await self.callback(ADMIN, admin_button(self.api.edits[-1], "enable:"))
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
            ("live:reused-id", "pending"),
            ("demo:sent", "sent"),
        )
        with self.store.connection() as db:
            db.executemany("INSERT INTO telegram_events VALUES (?, '{}')", [(key,) for key, _ in old])
            db.executemany("INSERT INTO telegram_deliveries (event_key, chat_id, status) VALUES (?, ?, ?)",
                           [(key, RECIPIENT, status) for key, status in old])
        with event_store(self.store.live_parser_path) as db, db:
            ParserState(db, None, "yandex_live")
            payload = json.dumps({
                "trfev": "reused-id", "source": "yandex_live", "origin": "live", "confirmed": True,
                "location": {"coordinates": {"latitude": 45.0349, "longitude": 38.9752}},
            })
            db.execute("INSERT INTO parser_events (trfev, payload) VALUES ('reused-id', ?)", (payload,))
        await self.restart(MOCK_LIVE_BOUNDS)
        self.assertTrue(self.store.is_active(RECIPIENT))
        self.assertEqual(self.api.notifications(), [])
        self.assertEqual(self.store.counts(), {"cancelled": 4, "sent": 1})
        self.assertFalse(self.store.enqueue("replay:late", {"source": "replay"}))
        await self.command(ADMIN, "/retry")
        self.assertEqual(self.api.notifications(), [])
        self.assertEqual(self.store.counts(), {"cancelled": 4, "sent": 1})
        with self.store.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM telegram_events").fetchone()[0], len(old))

    async def test_live_delivery_checks_bounds_and_requires_geographic_evidence(self):
        self.store.add(RECIPIENT)
        window = {"west": 38.93, "south": 45.01, "east": 39.03, "north": 45.08}
        url = "https://yandex.ru/maps/35/krasnodar/probki/?ll=38.975200,45.034900&trfev="
        self.enqueue_live("inside")
        self.enqueue_live("outside", location={"coordinates": {"latitude": 85.05, "longitude": -179.99}},
                          verified_window_bounds=window, event_url=url + "outside")
        self.enqueue_live("swapped", location={"coordinates": {"latitude": 38.9752, "longitude": 45.0349}})
        self.enqueue_live("unverified-link", location=None, event_url=url + "unverified-link")
        self.enqueue_live("partial-window", location=None, event_url=url + "partial-window",
                          verified_window_bounds=window | {"west": 38.89})
        self.enqueue_live("wrong-id", location=None, event_url=url + "another-id", verified_window_bounds=window)
        self.enqueue_live("verified-link", location=None, event_url=url + "verified-link", verified_window_bounds=window)
        self.assertFalse(self.enqueue_live("saved", source="real_capture", origin="real"))
        self.assertFalse(self.enqueue_live("unconfirmed", confirmed=False))
        await self.restart(MOCK_LIVE_BOUNDS)
        with_point, with_link = self.api.messages
        self.assertEqual([message["chat_id"] for message in self.api.messages], [RECIPIENT, RECIPIENT])
        self.assertTrue(with_point["text"].startswith("<b>🚨 ДТП · Краснодар</b>"))
        self.assertEqual(with_link["reply_markup"]["inline_keyboard"][0][0]["url"], url + "verified-link")
        self.assertNotIn("45.034900", with_link["text"])
        await self.callback(ADMIN, "demo_confirm")
        self.assertIn("<b>Диагностика</b>", self.api.edits[-1]["text"])
        self.assertEqual(self.store.counts(), {"cancelled": 2, "pending": 3, "sent": 2})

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
        await self.command(RECIPIENT, "/start")
        self.assertIn("Подписка активна", self.api.messages[-1]["text"])
        self.handlers.set_monitor_status("running", self.handlers.latest_cycle | {"data_freshness": "confirmed"})
        await self.command(RECIPIENT, "/start")
        self.assertIn("Подтверждённые ДТП будут появляться", self.api.messages[-1]["text"])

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
        for message_id, identifier in enumerate(("old", "today"), start=1):
            self.assertTrue(self.enqueue_live(identifier))
            self.assertTrue(self.store.begin_attempt(f"live:{identifier}", RECIPIENT))
            self.store.finish_attempt(f"live:{identifier}", RECIPIENT, None, message_id=message_id,
                                      message_kind="text", event_status="ACTIVE")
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
                '<div class="traffic-road-event-content-view__description">Средний ряд (45.0349, 38.9752)</div>'
                '<div class="traffic-road-event-content-view__time">1 января, 08:15</div>'
                '<a class="traffic-road-event-content-view__source-link">Тестовый автор</a>',
            )

            @contextmanager
            def browser(_, width, height, wait_ms, *, headless, adapter, live_permit):
                channel = os.environ.get("PARSER_TEST_CHANNEL")
                with open_controller(channel, width, height, wait_ms, headless=headless, adapter=adapter) as controller:
                    intercept(controller, adapter, status=response_status, document=document)
                    yield controller

            handlers = TelegramHandlers(ADMIN, self.store, scope)
            job = LiveMonitor(profile, profile.authorize(), detector, CycleConfig(cycles, 1), handlers)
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
            self.assertTrue(message["text"].startswith("<b>🚨 ДТП · Краснодар</b>"))
            self.assertNotIn("Время в карточке", message["text"])
            self.assertIn("Средний ряд", message["text"])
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
            self.assertIn("Средний ряд", event["card"]["description"])
            self.assertLessEqual(event["first_seen_at"], event["last_seen_at"])

        await self.restart(scope)
        await run_monitor(response_status=lambda request: 503 if request <= 2 else 200, cycles=3)
        diagnostic, recovery = self.api.messages
        self.assertTrue(all(message["chat_id"] == ADMIN for message in (diagnostic, recovery)))
        self.assertIn("Проблема с источником", diagnostic["text"])
        self.assertIn("Чтение источника восстановлено", recovery["text"])
        self.assertIn("Свежесть дорожных данных пока не подтверждена", recovery["text"])

    async def test_single_event_pilot_isolates_delivery_and_checks_the_same_id(self):
        path = Path(self.directory.name)
        config, image = pilot_fixture(path)
        profile = LiveProfile.load(config)
        detector = profile.detector_config.detector([image])
        height, width = image.shape
        rgba = cv.cvtColor(image, cv.COLOR_GRAY2RGBA).ravel().tolist()
        marks = [dict(x=x, y=65, title="ДТП", id=identifier, width=width, height=height, rgba=rgba)
                 for x, identifier in ((80, "first"), (200, "second"))]
        document = OBSERVED_DOM.replace(
            "let marks = [{x:80, y:65, title:'ДТП', id:'fixture-trfev'}];", f"let marks = {json.dumps(marks)};",
        ).replace(
            '<div class="traffic-road-event-content-view__title"></div>',
            '<div class="traffic-road-event-content-view__title"></div>'
            '<div class="traffic-road-event-content-view__description">Средний ряд (45.0349, 38.9752)</div>',
        )

        for selected_repeat in (True, False):
            with self.subTest(selected_repeat=selected_repeat):
                store = TelegramStore(path / f"pilot-{selected_repeat}.db")
                store.add(ADMIN)
                store.enqueue("live:before-pilot", {
                    "trfev": "before-pilot", "source": "yandex_live", "origin": "live", "confirmed": True,
                    "location": {"coordinates": {"latitude": 45.0349, "longitude": 38.9752}},
                }, recipient_id=ADMIN)
                api = MockTelegramAPI()
                app = Application.builder().token("12345:offline-mock").request(api).get_updates_request(api).build()
                handlers = TelegramHandlers(ADMIN, store, MOCK_LIVE_BOUNDS, owner_only=True)
                monitor = LiveMonitor(profile, profile.authorize(), detector,
                                      CycleConfig(2, 1), handlers, single_event_pilot=True)

                @contextmanager
                def browser(_, width, height, wait_ms, *, headless, adapter, live_permit):
                    channel = os.environ.get("PARSER_TEST_CHANNEL")
                    with open_controller(channel, width, height, wait_ms, headless=headless, adapter=adapter) as ctl:
                        intercept(ctl, adapter, document=document)
                        yield ctl

                def run(source, *args, output, **kwargs):
                    def publish(record):
                        output(record)
                        if record["kind"] == "cycle" and record["cycle"] == 1 and not selected_repeat:
                            message, = api.notifications()
                            button = message["reply_markup"]["inline_keyboard"][0][0]
                            selected, = parse_qs(urlsplit(button["url"]).query)["trfev"]
                            remaining = [mark for mark in marks if mark["id"] != selected]
                            source.controller.page.evaluate("(data) => { marks = data; paint(); }", remaining)

                    return run_parser(source, *args, output=publish, **kwargs)

                with (patch("traffic_bot.live.open_controller", side_effect=browser),
                      patch("traffic_bot.live.run", side_effect=run)):
                    result = await asyncio.wait_for(monitor.run_pilot(app), timeout=25)
                self.assertEqual(result, int(not selected_repeat))
                message, = api.messages
                self.assertEqual(message["chat_id"], ADMIN)
                self.assertIn("Средний ряд", message["text"])
                self.assertEqual(store.counts(), {"pending": 1, "sent": 1})
                self.assertNotIn("getUpdates", api.calls)

    async def test_link_only_card_is_delivered_once_after_verified_window_is_observed(self):
        config_path, image = pilot_fixture(Path(self.directory.name))
        with config_path.open("a", encoding="utf-8") as config:
            config.write("""
[verified_window]
bounds = [38.93, 45.01, 39.03, 45.08]
viewport = [1280, 720]
capture_box_css = [420, 96, 840, 146]
dpr = 1
""")
        verified = LiveProfile.load(config_path)
        detector = verified.detector_config.detector([image])
        self.store.add(RECIPIENT)
        height, width = image.shape
        mark = {"x": 80, "y": 65, "title": "ДТП", "id": "fixture-trfev", "width": width, "height": height,
                "rgba": cv.cvtColor(image, cv.COLOR_GRAY2RGBA).ravel().tolist()}

        async def run_window(offset, cycles=1):
            document = OBSERVED_DOM.replace("left:420px", f"left:{offset}px").replace(
                "let marks = [{x:80, y:65, title:'ДТП', id:'fixture-trfev'}];",
                f"let marks = [{json.dumps(mark)}];",
            )

            @contextmanager
            def browser(_, browser_width, browser_height, wait_ms, *, headless, adapter, live_permit):
                channel = os.environ.get("PARSER_TEST_CHANNEL")
                with open_controller(channel, browser_width, browser_height, wait_ms, headless=headless,
                                     adapter=adapter) as controller:
                    intercept(controller, adapter, document=document)
                    yield controller

            handlers = TelegramHandlers(ADMIN, self.store, MOCK_LIVE_BOUNDS)
            job = LiveMonitor(verified, verified.authorize(), detector,
                              CycleConfig(cycles, 1), handlers)
            with patch("traffic_bot.live.open_controller", side_effect=browser):
                await job.start(self.app)
                await asyncio.wait_for(job.task, timeout=25)

        await run_window(offset=419)
        self.assertEqual(self.api.notifications(), [])
        with self.store.connection() as db:
            row = db.execute("SELECT status, attempts FROM telegram_deliveries").fetchone()
        self.assertEqual(row, ("pending", 0))
        self.store.finish_attempt("live:fixture-trfev", RECIPIENT, "live_coordinates_missing", cancelled=True)
        await self.restart(MOCK_LIVE_BOUNDS)
        self.assertEqual(self.store.counts(), {"pending": 1})
        self.assertEqual(self.api.notifications(), [])

        await run_window(offset=420, cycles=2)
        message, = self.api.notifications()
        self.assertEqual(message["chat_id"], RECIPIENT)
        button = message["reply_markup"]["inline_keyboard"][0][0]
        self.assertEqual(parse_qs(urlsplit(button["url"]).query)["trfev"], ["fixture-trfev"])
        self.assertNotIn("45.035470", message["text"])
        self.assertNotIn("📍", message["text"])
        persisted, = self.store.incidents(0, 1)
        self.assertIsNone(persisted["location"])
        self.assertEqual(persisted["verified_window_bounds"], {
            "west": 38.93, "south": 45.01, "east": 39.03, "north": 45.08,
        })
        with self.store.connection() as db:
            row = db.execute("SELECT status, attempts FROM telegram_deliveries").fetchone()
        self.assertEqual(row, ("sent", 1))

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
    def test_continuous_live_distinguishes_browser_failure_from_process_shutdown(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            profile, _ = pilot_fixture(path)
            argv = ["traffic_bot", "--live-profile", str(profile)]
            original_shutdown = Application.shutdown
            for interrupted, expected_code in ((False, 1), (True, 0)):
                with self.subTest(interrupted=interrupted):
                    api = MockTelegramAPI()
                    builder = Application.builder().request(api).get_updates_request(api)
                    loop = asyncio.new_event_loop()
                    asyncio.set_event_loop(loop)
                    shutdown_entered = Event()

                    async def shutdown(application):
                        if interrupted:
                            shutdown_entered.set()
                            await asyncio.wait_for(application.post_init.__self__.task, timeout=5)
                            await asyncio.sleep(0)
                        await original_shutdown(application)

                    def interrupt_polling():
                        raise SystemExit

                    def fail_launch(*args, **kwargs):
                        if interrupted:
                            loop.call_soon_threadsafe(interrupt_polling)
                            self.assertTrue(shutdown_entered.wait(5))
                        raise PlaywrightError("missing browser")

                    try:
                        with (patch.object(sys, "argv", argv),
                              patch("traffic_bot.__main__.Application.builder", return_value=builder),
                              patch.object(Application, "shutdown", shutdown),
                              patch("traffic_bot.__main__.polling_lock", return_value=nullcontext()),
                              patch("traffic_bot.__main__.settings", return_value={
                                  "TELEGRAM_BOT_TOKEN": "12345:offline-mock", "TELEGRAM_ADMIN_ID": str(ADMIN),
                                  "TELEGRAM_DB_PATH": str(path / "state.db"),
                                  "TELEGRAM_LIVE_BOUNDS": "38.9,45,39.1,45.1",
                              }), patch("traffic_bot.live.open_controller", side_effect=fail_launch),
                              self.assertLogs("traffic_bot", level="ERROR") as logs):
                            self.assertEqual(main(), expected_code)
                        self.assertEqual(asyncio.all_tasks(loop), set())
                    finally:
                        asyncio.set_event_loop(None)
                        loop.close()
                    self.assertEqual(api.calls, ["getMe"])
                    self.assertEqual("Chromium не запустился" in "\n".join(logs.output), not interrupted)

    def test_live_headed_flag_reaches_browser_controller(self):
        with tempfile.TemporaryDirectory() as directory:
            config, _ = pilot_fixture(Path(directory))
            argv = ["traffic_bot", "--live-profile", str(config), "--channel", "chrome", "--headed"]
            with (patch.object(sys, "argv", argv), patch("traffic_bot.__main__.Application.builder") as builder,
                  patch("traffic_bot.__main__.polling_lock", return_value=nullcontext()),
                  patch("traffic_bot.__main__.TelegramStore"), patch("traffic_bot.__main__.TelegramHandlers"),
                  patch("traffic_bot.__main__.settings", return_value={
                      "TELEGRAM_BOT_TOKEN": "12345:offline-mock", "TELEGRAM_ADMIN_ID": str(ADMIN),
                      "TELEGRAM_DB_PATH": str(Path(directory) / "unused.db"),
                      "TELEGRAM_LIVE_BOUNDS": "38.9,45,39.1,45.1",
                  }), patch("traffic_bot.live.open_controller", return_value=nullcontext(None)) as browser,
                  patch("traffic_bot.live.YandexMapsSource"), patch("traffic_bot.live.run", return_value={})):
                self.assertEqual(main(), 0)
                live_builder = builder.return_value.token.return_value.concurrent_updates.return_value
                monitor = live_builder.post_init.call_args.args[0].__self__
                monitor.scan(Mock(), Mock())
            browser.assert_called_once()
            self.assertEqual(browser.call_args.args[0], "chrome")
            self.assertFalse(browser.call_args.kwargs["headless"])

    def test_live_launch_requires_bounds_before_starting_telegram_or_browser(self):
        with tempfile.TemporaryDirectory() as directory:
            config, _ = pilot_fixture(Path(directory))
            argv = ["traffic_bot", "--live-profile", str(config)]
            with (patch.object(sys, "argv", argv), patch("traffic_bot.__main__.Application.builder") as builder,
                  patch("traffic_bot.__main__.settings", return_value={
                      "TELEGRAM_BOT_TOKEN": "12345:offline-mock", "TELEGRAM_ADMIN_ID": "101",
                      "TELEGRAM_DB_PATH": "", "TELEGRAM_LIVE_BOUNDS": "",
                  }), redirect_stderr(StringIO()) as stderr, self.assertRaises(SystemExit) as action):
                main()
            self.assertEqual(action.exception.code, 2)
            self.assertIn("TELEGRAM_LIVE_BOUNDS", stderr.getvalue())
            builder.assert_not_called()

    def test_first_managed_city_launch_accepts_missing_database_for_check_config(self):
        with tempfile.TemporaryDirectory() as directory:
            config, _ = pilot_fixture(Path(directory))
            missing = Path(directory) / "first-run.db"
            argv = ["traffic_bot", "--check-config", "--live-profile", str(config),
                    "--managed-stop-file", str(Path(directory) / "city-live.stop")]
            with (patch.object(sys, "argv", argv), patch("traffic_bot.__main__.Application.builder") as builder,
                  patch("traffic_bot.__main__.settings", return_value={
                      "TELEGRAM_BOT_TOKEN": "12345:offline-mock", "TELEGRAM_ADMIN_ID": str(ADMIN),
                      "TELEGRAM_DB_PATH": str(missing), "TELEGRAM_LIVE_BOUNDS": "38.9,45,39.1,45.1",
                  }), patch("builtins.print")):
                self.assertEqual(main(), 0)
            self.assertFalse(missing.exists())
            builder.assert_not_called()

    def test_owner_pilot_checks_database_before_polling(self):
        with tempfile.TemporaryDirectory() as directory:
            config, _ = pilot_fixture(Path(directory))
            path = Path(directory) / "pilot.db"
            store = TelegramStore(path)
            store.add(ADMIN)
            argv = ["traffic_bot", "--check-config", "--single-event-pilot", "--live-profile", str(config)]
            with (patch.object(sys, "argv", argv), patch("traffic_bot.__main__.Application.builder") as builder,
                  patch("traffic_bot.__main__.settings", return_value={
                      "TELEGRAM_BOT_TOKEN": "12345:offline-mock", "TELEGRAM_ADMIN_ID": str(ADMIN),
                      "TELEGRAM_DB_PATH": str(path), "TELEGRAM_LIVE_BOUNDS": "38.9,45,39.1,45.1",
                  })):
                with patch("builtins.print"):
                    self.assertEqual(main(), 0)
                store.add(RECIPIENT)
                with redirect_stderr(StringIO()) as stderr, self.assertRaises(SystemExit) as action:
                    main()
                self.assertEqual(action.exception.code, 2)
                self.assertIn("только активного получателя-владельца", stderr.getvalue())
                builder.assert_not_called()

    def test_missing_fields(self):
        text, markup = notification({
            "source": "yandex_live", "card": {"address": None, "shown_time": None, "description": None},
        })
        self.assertEqual(text, "<b>🚨 ДТП · Краснодар</b>\n\n🔴 Отметка активна\n\nИсточник: Яндекс Карты")
        self.assertIsNone(markup)

    def test_approximate_location_and_time_label(self):
        text, markup = notification({
            "source": "yandex_live",
            "card": {"shown_time": "2 декабря, 10:28", "description": "Средний ряд"},
            "location": {"coordinates": {"latitude": 45.03, "longitude": 39.03}, "accuracy": "approximate"},
        })
        self.assertNotIn("45.030000", text)
        self.assertNotIn("Время в карточке", text)
        self.assertIn("🚗 Средний ряд", text)
        button = markup.inline_keyboard[0][0]
        self.assertEqual(button.text, "Открыть в Яндекс Картах")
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
        self.assertNotIn("Время в карточке", text)
        self.assertNotIn("00:43", text)
        self.assertNotIn("Тестовый автор", text)
        self.assertNotIn("fixture-id", text)
        self.assertEqual(markup.inline_keyboard[0][0].url, event["event_url"])

        text, link_markup = notification({**event, "card": {"shown_time": "2026-12-02T14:41:00Z"}})
        self.assertNotIn("📍", text)
        self.assertEqual(link_markup.inline_keyboard[0][0].url, event["event_url"])
        self.assertNotIn("Время в карточке", text)
        self.assertNotIn("45.04", text)
        text, markup = notification({**event, "card": {}, "status": "REMOVED", "trfev": "different-id"})
        self.assertIn("✅ ДТП снято с карты", text)
        self.assertNotIn("Время в карточке", text)
        self.assertIsNone(markup)
