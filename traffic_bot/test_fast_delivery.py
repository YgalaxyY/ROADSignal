"""Verify recipient isolation using temporary SQLite stores, without live traffic."""

import asyncio
import json
import os
import tempfile
import unittest
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter

from experiments.traffic_canvas.coverage import Bounds
from experiments.traffic_canvas.state import event_store
from traffic_parser.city_boundary import CityBoundary
from traffic_parser.geo import vector_margin_m
from traffic_parser.history import ParserState
from traffic_parser.live_profile import CITY_MAP_PATH
from traffic_parser.road_event_tiles import RoadEventTile
from traffic_parser.road_event_vector import VectorAccident
from traffic_parser.vector_alerts import tile_point

from .bot import TelegramHandlers
from .delivery import Delivery
from .health import MonitorHealth
from .live import LiveDeliveryQueue, LiveMonitor
from .monitor_status import boundary_wait, diagnostics
from .storage import TelegramStore
from .telegram_transport import configure_telegram


class TelegramRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_admin_start_retries_unavailable_chat_menu_once(self):
        with tempfile.TemporaryDirectory() as folder:
            handlers = TelegramHandlers(1, TelegramStore(Path(folder, "new.db")))
            monitor = SimpleNamespace(handlers=handlers, stop_event=Event())
            monitor.configure_owner_menu = LiveMonitor.configure_owner_menu.__get__(monitor)
            bot = SimpleNamespace(set_my_commands=AsyncMock(side_effect=[BadRequest("Chat not found"), True]),
                                  send_message=AsyncMock(return_value=SimpleNamespace(message_id=7)))
            app = SimpleNamespace(bot=bot)
            await monitor.configure_owner_menu(app)
            update = SimpleNamespace(effective_chat=SimpleNamespace(type="private", id=1),
                                     effective_user=SimpleNamespace(id=1))
            for _ in range(2):
                await handlers.start(update, SimpleNamespace(bot=bot, application=app))
            self.assertEqual(bot.set_my_commands.await_count, 2)
            self.assertIsNone(handlers.retry_owner_menu)

    async def test_host_local_opt_in_is_limited_to_telegram_clients(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"LOCALAPPDATA": folder}):
            marker = Path(folder, "ROADSignal", "telegram-direct.enabled")
            for direct in (False, True):
                if direct:
                    marker.parent.mkdir()
                    marker.touch()
                before = dict(os.environ)
                builder = Mock()
                configure_telegram(builder)
                outgoing = builder.request.call_args.args[0]
                polling = builder.get_updates_request.call_args.args[0]
                self.assertIsNot(outgoing, polling)
                for request in (outgoing, polling):
                    self.addAsyncCleanup(request.shutdown)
                    self.assertEqual(request._client.trust_env, not direct)
                self.assertEqual(dict(os.environ), before)


class FirstTextTests(unittest.IsolatedAsyncioTestCase):
    def test_outside_marker_and_stale_sighting_are_not_telegram_failures(self):
        now = datetime.now(timezone.utc)
        event = dict(last_seen_at=now.isoformat(), road_event_generation=now.isoformat(),
                     boundary_check=dict(reason="outside_live_boundary", generation=now.isoformat(),
                                         received_at=now.isoformat()))
        self.assertEqual(boundary_wait(event, now), "outside")
        self.assertEqual(boundary_wait(event, now + timedelta(minutes=11)), "unseen")
        event["road_event_generation"] = (now + timedelta(minutes=1)).isoformat()
        self.assertIsNone(boundary_wait(event, now + timedelta(minutes=2)))

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = TelegramStore(Path(temp.name) / "bot.db")
        for chat in (1, 2, 3):
            self.store.add(chat)
        self.delivery = Delivery(self.store, Bounds(38.9, 45, 39.1, 45.1),
                                 attach_map_preview=True, require_complete_live_alerts=True)

    def add_event(self, identifier, **fields):
        event = {
            "trfev": identifier, "source": "yandex_live", "origin": "live", "confirmed": True,
            "observation_valid": True, "location": {"coordinates": {"latitude": 45.03, "longitude": 38.98}},
            "event_url": f"https://yandex.com{CITY_MAP_PATH}/traffic/?ll=39.01,45.04&trfev={identifier}",
            **fields,
        }
        with event_store(self.store.live_parser_path) as db, db:
            ParserState(db, None, "yandex_live")
            db.execute("INSERT INTO parser_events (trfev, payload) VALUES (?, ?)", (identifier, json.dumps(event)))
        self.assertTrue(self.store.enqueue("live:" + identifier, event, initial_text=True))

    @patch("traffic_bot.bot.CITY_SLUG", "novorossiysk")
    @patch("traffic_bot.delivery.CITY_SLUG", "novorossiysk")
    async def test_owner_start_recovers_only_fresh_explicit_chat_not_found(self):
        handlers = TelegramHandlers(1, self.store, self.delivery.live_bounds)
        handlers.delivery.wake_retry_queue = Mock()
        now = datetime.now(timezone.utc)
        for key in ("fresh", "old", "gone", "blocked", "unknown", "bad"):
            version = now - timedelta(minutes=11 if key == "old" else 1)
            self.add_event(key, data_freshness="confirmed", road_event_generation=version.isoformat())

        async def reject(chat_id, reply_markup, **kwargs):
            url = reply_markup.inline_keyboard[0][0].url
            if "trfev=blocked" in url:
                raise Forbidden("Forbidden: bot was blocked by the user")
            if "trfev=unknown" in url:
                raise NetworkError("read timeout")
            if "trfev=bad" in url:
                raise BadRequest("Bad Request: wrong file")
            raise BadRequest("Bad Request: chat not found")

        bot = SimpleNamespace(send_message=reject)
        self.assertEqual(await handlers.delivery.send(bot, early=True), (0, 18))
        with event_store(self.store.live_parser_path) as db, db:
            db.execute("UPDATE parser_events SET status='REMOVED' WHERE trfev='gone'")
        bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=7))
        update = SimpleNamespace(effective_chat=SimpleNamespace(type="private", id=1), effective_user=SimpleNamespace(id=1))
        for _ in range(2):
            await handlers.start(update, SimpleNamespace(bot=bot))
        handlers.delivery.wake_retry_queue.assert_called_once()
        self.assertEqual([(key, chat) for key, chat, *_ in self.store.outstanding(False)], [("live:fresh", 1)])
        self.assertEqual(await handlers.delivery.send(bot, early=True), (1, 0))
        self.assertEqual(await handlers.delivery.send(bot, early=True), (0, 0))

    def test_old_ordinary_row_needs_a_current_layer_before_its_first_send(self):
        now = datetime.now(timezone.utc)
        old = (now - timedelta(hours=2)).isoformat()
        self.add_event("old", data_freshness="confirmed", road_event_generation=old)
        self.add_event("fresh", data_freshness="confirmed", road_event_generation=now.isoformat())
        with self.store.connection() as db:
            db.execute("UPDATE telegram_deliveries SET queued_at = ?", (old,))
        self.assertEqual([row[0] for row in self.store.outstanding(False)], ["live:fresh"] * 3)
        self.assertTrue(self.store.has_unattempted_delivery("live:old", None))

    def test_only_corroborated_inside_points_can_use_a_tighter_margin(self):
        point = asdict(tile_point(RoadEventTile(39870, 23620, 16), VectorAccident("edge", 128, 128, None)))
        lon, lat = point["longitude"], point["latitude"]
        bounds = self.delivery.live_bounds = Bounds(lon - .05, lat - .05, lon + .05, lat + .05)
        pair = {f"z{zoom}": dict(trfev="edge", point=point, zoom=zoom, anchor_offset_m=1,
                               version="2026.12.14.16.00.00") for zoom in (16, 17)}
        loc = dict(method="map_detail_vector", coordinates=point, accuracy_m=10, detail_pair=pair)
        event = dict(trfev="edge", source="yandex_live", origin="live", data_freshness="confirmed",
                     event_url=f"https://yandex.com{CITY_MAP_PATH}/traffic/?trfev=edge",
                     observation_valid=True, confirmed=True, card={}, location=loc)

        def check(west):
            ring = ((west, bounds.south), (bounds.east, bounds.south), (bounds.east, bounds.north),
                    (west, bounds.north), (west, bounds.south))
            self.delivery.live_boundary = CityBoundary(((ring,),), bounds)
            return self.delivery.early_rejection_reason("live:edge", event)

        self.assertIsNone(check(lon - .00025))
        for west in (lon - .0001, lon, lon + .00025):
            self.assertEqual(check(west), "live_boundary_uncertain")
        pair["z16"]["trfev"] = "other"
        self.assertEqual(check(lon - .00025), "live_boundary_uncertain")
        pair["z16"]["trfev"] = "edge"
        pair["z17"]["version"] = "2026.12.14.16.05.00"
        self.assertEqual(check(lon - .00025), "live_boundary_uncertain")
        loc.pop("detail_pair")
        self.assertEqual(check(lon - .00025), "live_boundary_uncertain")

    async def test_verified_vector_promotes_pending_boundary_text_only_once(self):
        tile = RoadEventTile(2491, 1474, 12)
        hit = VectorAccident("near", 128, 128, None)
        coords = asdict(tile_point(tile, hit))
        lat, lon = coords["latitude"], coords["longitude"]
        bounds = Bounds(lon - .05, lat - .05, lon + .05, lat + .05)
        self.delivery.live_bounds = bounds

        def boundary(west):
            ring = ((west, bounds.south), (bounds.east, bounds.south), (bounds.east, bounds.north),
                    (west, bounds.north), (west, bounds.south))
            return CityBoundary(((ring,),), bounds)

        self.delivery.live_boundary = boundary(lon - .002)
        old = dict(trfev="near", source="yandex_live", origin="live", data_freshness="confirmed",
                   event_url=f"https://yandex.com/maps/35/krasnodar/traffic/?ll={lon},{lat}&trfev=near",
                   observation_valid=True, confirmed=True, overview_point=coords, card={},
                   location=dict(method="map_overview_projection", coordinates=coords, accuracy_m=800))
        key = "live:near"
        self.assertTrue(self.store.enqueue(key, old))
        self.assertEqual(self.delivery.early_rejection_reason(key, old), "live_boundary_uncertain")
        proof = dict(trfev="near", tile_x=tile.x, tile_y=tile.y, x=hit.x, y=hit.y)
        update = dict(old, location=dict(old["location"], accuracy_m=vector_margin_m(tile.z, lat)),
                      map_observation=dict(vector=True, zoom=tile.z, vector_point=proof))
        self.assertIsNone(self.delivery.early_rejection_reason(key, update))
        proof["trfev"] = "other"
        self.assertEqual(self.delivery.early_rejection_reason(key, update), "live_boundary_uncertain")
        proof["trfev"] = "near"
        self.delivery.live_boundary = boundary(lon + .002)
        self.assertEqual(self.delivery.early_rejection_reason(key, update), "outside_live_boundary")
        self.delivery.live_boundary = boundary(lon - .0001)
        self.assertEqual(self.delivery.early_rejection_reason(key, update), "live_boundary_uncertain")
        self.delivery.live_boundary = boundary(lon - .002)
        with event_store(self.store.live_parser_path) as db, db:
            ParserState(db, None, "yandex_live")
            db.execute("INSERT INTO parser_events (trfev, payload) VALUES (?, ?)", ("near", json.dumps(update)))
        self.assertTrue(self.store.enqueue(key, update, initial_text=True))
        self.assertFalse(self.store.enqueue(key, update, initial_text=True))
        chats = []

        async def send_message(chat_id, **kwargs):
            chats.append(chat_id)
            return SimpleNamespace(message_id=7)

        bot = SimpleNamespace(send_message=send_message)
        self.assertEqual(await self.delivery.send(bot, early=True), (3, 0))
        self.assertEqual(await self.delivery.send(bot, early=True), (0, 0))
        self.assertEqual(sorted(chats), [1, 2, 3])

    async def test_slow_chat_cannot_block_peers_or_duplicate_initial_text(self):
        self.add_event("first")
        self.assertIn("текст готов · 3", "\n".join(diagnostics(self.store, self.delivery)))
        seen, release, others = [], asyncio.Event(), asyncio.Event()

        async def send_message(chat_id, **kwargs):
            seen.append((chat_id, kwargs["text"]))
            if chat_id == 1:
                await release.wait()
            elif len(seen) == 3:
                others.set()
            return SimpleNamespace(message_id=100 + chat_id)

        bot = SimpleNamespace(send_message=send_message)
        work = asyncio.create_task(self.delivery.send(bot, early=True))
        try:
            await asyncio.wait_for(others.wait(), 2)
        finally:
            release.set()
            await work
        self.assertEqual(work.result(), (3, 0))
        self.assertEqual(len({text for _, text in seen}), 1)
        self.assertEqual(await self.delivery.send(bot, early=True), (0, 0))
        self.assertEqual(len(seen), 3)
        with self.store.connection() as db:
            rows = db.execute("SELECT queued_at, first_attempt_at, last_attempt_at, sent_at "
                              "FROM telegram_deliveries").fetchall()
        self.assertEqual(len(rows), 3)
        for queued, first, last, sent in rows:
            self.assertLessEqual(queued, first)
            self.assertEqual(first, last)
            self.assertLessEqual(last, sent)

    async def test_media_in_flight_does_not_hold_next_text(self):
        self.add_event("first")
        gate, editing, done = asyncio.Event(), asyncio.Event(), asyncio.Event()
        texts, edits = [], []

        async def send_message(chat_id, **kwargs):
            texts.append(chat_id)
            if len(texts) == 6:
                done.set()
            return SimpleNamespace(message_id=len(texts))

        async def edit_message_media(chat_id, message_id, **kwargs):
            editing.set()
            await gate.wait()
            edits.append((chat_id, message_id))
            return SimpleNamespace(message_id=message_id, photo=True)

        bot = SimpleNamespace(send_message=send_message, edit_message_media=edit_message_media)
        self.assertEqual(await self.delivery.send(bot, early=True), (3, 0))
        with event_store(self.store.live_parser_path) as db, db:
            db.execute("INSERT INTO parser_map_previews (trfev, image, kind) VALUES (?, ?, 'detail')",
                       ("first", b"\xff\xd8\xff\xd9"))
        queue = LiveDeliveryQueue(self.delivery, Event(), fast_overview=True)
        queue.access_allowed = lambda: True
        task = asyncio.create_task(queue.run(bot))
        try:
            queue.notify_cycle((), True)
            await asyncio.wait_for(editing.wait(), 2)
            self.add_event("second")
            queue.notify_initial()
            await asyncio.wait_for(done.wait(), 2)
            self.assertEqual(edits, [])
        finally:
            gate.set()
            queue.stop_event.set()
            queue.ready.set()
            await asyncio.wait_for(task, 2)
        self.assertEqual(sorted(edits), [(1, 1), (2, 2), (3, 3)])
        self.assertEqual(self.store.counts(), {"sent": 6})

    async def test_retry_after_stops_new_reservations(self):
        self.add_event("first")
        calls = []

        async def send_message(chat_id, **kwargs):
            calls.append(chat_id)
            raise RetryAfter(30)

        bot = SimpleNamespace(send_message=send_message)
        self.assertEqual(await self.delivery.send(bot, early=True), (0, 1))
        self.assertEqual(calls, [1])
        self.assertFalse(self.store.delivery_ready())
        self.assertEqual(self.store.counts(), {"pending": 3})

    async def test_failed_connection_only_defers_the_unsent_chat(self):
        self.add_event("first")
        calls = []

        async def send_message(chat_id, **kwargs):
            calls.append(chat_id)
            if chat_id == 1 and calls.count(1) == 1:
                raise NetworkError("offline") from httpx.ConnectError("offline")
            return SimpleNamespace(message_id=len(calls))

        bot = SimpleNamespace(send_message=send_message)
        with patch("traffic_bot.storage.time.time", return_value=100) as now:
            self.assertEqual(await self.delivery.send(bot, early=True), (2, 1))
            self.assertTrue(self.store.delivery_ready())
            self.assertEqual(self.store.next_live_retry_at(0, None), 101)
            self.assertIsNone(self.store.next_live_retry_at(0, 2))
            now.return_value = 101
            self.assertEqual(await self.delivery.send(bot, early=True), (1, 0))
            self.assertEqual(sorted(calls), [1, 1, 2, 3])

    async def test_five_connect_timeouts_retry_only_unsent_text_in_seven_seconds_of_backoff(self):
        self.add_event("first")
        self.delivery.recipient_id = 1
        calls = []

        async def send_message(chat_id, **kwargs):
            calls.append(chat_id)
            self.assertEqual(kwargs["connect_timeout"], 2)
            if len(calls) <= 5:
                raise NetworkError("offline") from httpx.ConnectTimeout("offline")
            return SimpleNamespace(message_id=7)

        bot = SimpleNamespace(send_message=send_message)
        with patch("traffic_bot.storage.time.time", return_value=100) as now:
            for deadline in (101, 102, 103, 105, 107):
                self.assertEqual(await self.delivery.send(bot, early=True), (0, 1))
                self.assertEqual(self.store.next_live_retry_at(0, 1), deadline)
                self.assertEqual(await self.delivery.send(bot, early=True), (0, 0))
                now.return_value = deadline
            self.assertEqual(await self.delivery.send(bot, early=True), (1, 0))
            self.assertEqual(await self.delivery.send(bot, early=True), (0, 0))
        self.assertEqual(calls, [1] * 6)

    async def test_read_timeout_does_not_repeat_a_possibly_delivered_text(self):
        self.add_event("first")
        self.delivery.recipient_id = 1

        async def send_message(**kwargs):
            raise NetworkError("no response") from httpx.ReadTimeout("no response")

        bot = SimpleNamespace(send_message=send_message)
        self.assertEqual(await self.delivery.send(bot, early=True), (0, 1))
        self.assertIsNone(self.store.next_live_retry_at(0, 1))
        self.assertEqual(await self.delivery.send(bot, early=True), (0, 0))

    async def test_retrying_one_photo_never_holds_other_edits_or_new_text(self):
        self.add_event("first")
        sent, edits = [], []
        wake = asyncio.Event()
        self.delivery.wake_retry_queue = wake.set

        async def send_message(chat_id, **kwargs):
            sent.append(chat_id)
            return SimpleNamespace(message_id=len(sent))

        async def edit_message_media(chat_id, message_id, **kwargs):
            edits.append(chat_id)
            if chat_id == 1 and edits.count(1) < 3:
                raise NetworkError("offline") from httpx.ConnectError("offline")
            return SimpleNamespace(message_id=message_id, photo=True)

        bot = SimpleNamespace(send_message=send_message, edit_message_media=edit_message_media)
        self.assertEqual(await self.delivery.send(bot, early=True), (3, 0))
        with event_store(self.store.live_parser_path) as db, db:
            db.execute("INSERT INTO parser_map_previews (trfev, image, kind) VALUES (?, ?, 'detail')",
                       ("first", b"\xff\xd8\xff\xd9"))
        with patch("traffic_bot.storage.time.time", return_value=100) as now:
            stale = self.store.pending_message_edits(recipient_id=1)[0]
            self.assertEqual(await self.delivery.update_live_messages(bot), 2)
            self.assertTrue(wake.is_set())
            self.assertFalse(self.store.can_edit_message(stale))
            self.assertEqual(self.store.pending_message_edits(), [])
            reopened = TelegramStore(self.store.path)
            self.assertEqual(reopened.next_live_retry_at(0, None), 101)
            self.assertIsNone(reopened.next_live_retry_at(0, 2))
            self.add_event("second")
            self.assertEqual(await self.delivery.send(bot, early=True), (3, 0))
            now.return_value = 101
            self.assertEqual(await self.delivery.update_live_messages(bot), 0)
            self.assertEqual(reopened.next_live_retry_at(101, 1), 103)
            now.return_value = 103
            self.assertEqual(await self.delivery.update_live_messages(bot), 1)
            self.assertIsNone(reopened.next_live_retry_at(0, None))
            self.assertIsNone(self.store.defer_message_edit(stale))
        self.assertEqual(sorted(edits), [1, 1, 1, 2, 3])
        self.assertEqual(self.store.counts(), {"sent": 6})

    async def test_health_notices_only_on_transitions(self):
        with patch("traffic_bot.health.monotonic", return_value=0) as clock:
            health = MonitorHealth()
            self.add_event("first")
            self.assertIsNone(health.check(self.store, None))
            clock.return_value = 65
            self.assertIn("минуты", health.check(self.store, None))
            clock.return_value = 80
            self.assertIsNone(health.check(self.store, None))
            clock.return_value = 310
            health.observe({"full_overview": True, "data_freshness": "confirmed"})
            self.assertIn("слоя", health.check(self.store, None))
            self.store.set_sending(False)
            clock.return_value = 316
            health.observe({"full_overview": True, "data_freshness": "confirmed",
                            "road_event_layer": {"version": "2026.12.13.12.10.00"}})
            self.assertIn("🟢", health.check(self.store, None))
