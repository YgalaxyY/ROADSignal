"""Offline contract of the first Telegram text and edits of the same LIVE alert."""

import json
import unittest
from pathlib import Path
from unittest.mock import Mock

from traffic_parser.city import CITY_CENTER, CITY_NAME, CITY_SLUG
from traffic_parser.geo import vector_margin_m
from traffic_parser.live_profile import CITY_MAP_PATH
from traffic_parser.osm_roads import OsmRoads

from .delivery import live_event_url, notification, photo_caption
from .map_pause import recovery_prompt
from .ui import local_place_hint, message_place_key, recipient_view, retained_message_location


class AlertTests(unittest.TestCase):
    def setUp(self):
        self.event = {
            "source": "yandex_live", "trfev": "test-alert",
            "event_url": f"https://yandex.ru{CITY_MAP_PATH}/traffic/?trfev=test-alert",
            "location": {
                "coordinates": {"latitude": CITY_CENTER[0], "longitude": CITY_CENTER[1]},
                "accuracy": "approximate", "accuracy_m": 264,
            },
            "card": {"shown_time": "12 декабря, 16:10", "description": "Left lane, middle lane."},
        }

    def test_current_city_in_alerts_links_subscription_and_pause(self):
        other = "35/krasnodar" if CITY_SLUG == "novorossiysk" else "970/novorossiysk"
        text, links = notification(self.event)
        self.assertIn(f"🚨 ДТП · {CITY_NAME}", text)
        self.assertIn(CITY_MAP_PATH, links.inline_keyboard[0][0].url)
        self.assertIn(CITY_NAME, recipient_view("active", True, True)[0])
        record = {"reason": "CAPTCHA", "observed_at": "2026-12-14T20:59:30+00:00"}
        notice, markup = recovery_prompt(record, "test")
        self.assertIn(CITY_NAME, notice)
        self.assertIn("не раньше 15.12 00:01:30 МСК", notice)
        self.assertIsNone(markup)
        self.event["event_url"] = f"https://yandex.ru/maps/{other}/traffic/?trfev=test-alert"
        self.assertIsNone(live_event_url(self.event))
        self.assertNotIn(other, notification(self.event)[1].inline_keyboard[0][0].url)

    def test_initial_landmark_is_approximate_and_same_for_current_delivery(self):
        roads = Mock()
        roads.place_near.return_value = "Ростовское шоссе"
        self.event["place_hint"] = local_place_hint(self.event, roads)
        text, keyboard = notification(self.event)
        self.assertIn("📍 Ориентир · <b>Ростовское шоссе</b>", text)
        self.assertIn("🚗 Левый и средний ряды", text)
        self.assertIn("🔴 Отметка активна", text)
        for value in ("16:10", "радиус", "264", "45.03", "39.03"):
            self.assertNotIn(value, text)
        self.assertEqual(len(keyboard.inline_keyboard), 1)
        self.assertIn("trfev=test-alert", keyboard.inline_keyboard[0][0].url)
        self.assertEqual(notification(dict(self.event, current_delivery=True)), (text, keyboard))

    def test_sector_frame_keeps_vector_landmark_for_photo_and_removal(self):
        roads = Mock()
        roads.place_near.return_value = "Трамвайная улица"
        pin = self.event["location"]["coordinates"]
        self.event["location"].update(method="map_overview_projection", accuracy_m=vector_margin_m(13, pin["latitude"]))
        self.event.update(origin="live", observation_valid=True, confirmed=True, data_freshness="confirmed",
                          overview_point=pin, vector_signal={"point": pin, "zoom": 13})
        self.event["place_hint"] = local_place_hint(self.event, roads)
        original = message_place_key(self.event)
        self.assertIn("Ориентир · <b>Трамвайная улица</b>", notification(self.event)[0])
        frame = dict(pin, latitude=pin["latitude"] + .0007)
        self.event.update(overview_point=frame, map_observation={"sector": "east", "detail_only": True})
        for status in ("ACTIVE", "REMOVED"):
            self.event.update(event_status=status, place_hint=local_place_hint(self.event, roads))
            self.assertEqual(message_place_key(self.event), original)
            self.assertEqual(roads.place_near.call_args.args[0].latitude, pin["latitude"])
            self.assertIn("Ориентир · <b>Трамвайная улица</b>", photo_caption(self.event)[0])
        for invalid in ({"observation_valid": False}, {"confirmed": False},
                        {"vector_signal": {"point": frame, "zoom": 13}}, {"vector_signal": None},
                        {"vector_signal": {"point": pin, "zoom": 12}}):
            self.assertIsNone(local_place_hint({**self.event, **invalid}, roads))

    def test_lost_location_can_only_reuse_the_same_published_vector_pin(self):
        pin = self.event["location"]["coordinates"]
        frame = dict(pin, latitude=pin["latitude"] + .0007)
        published = message_place_key(self.event)
        coarse = dict(coordinates=frame, method="map_overview_projection", accuracy_m=800)
        self.event.update(origin="live", observation_valid=True, confirmed=True, data_freshness="confirmed",
                          overview_point=frame, vector_signal={"point": pin, "zoom": 13}, location=coarse)
        for location in (None, coarse):
            event = dict(self.event, location=location)
            retained = retained_message_location(event, published)
            self.assertEqual(retained["coordinates"], pin)
            self.assertEqual(message_place_key(dict(event, location=retained)), published)
            self.assertEqual(event["location"], location)
        for key in (None, "invalid", message_place_key(self.event)):
            self.assertIsNone(retained_message_location(self.event, key))
        for update in ({"location": dict(coarse, accuracy_m=34)}, {"observation_valid": False},
                       {"card": {"coordinates": frame}}, {"vector_signal": None},
                       {"overview_point": dict(frame, latitude=pin["latitude"] + .1)}):
            self.assertIsNone(retained_message_location({**self.event, **update}, published))

    def test_coordinates_do_not_hide_an_address_or_landmark(self):
        roads = Mock()
        roads.place_near.return_value = "Трамвайная улица"
        self.event["card"]["address"] = "45.030000, 39.030000"
        self.event["place_hint"] = local_place_hint(self.event, roads)
        self.assertIn("Ориентир · <b>Трамвайная улица</b>", notification(self.event)[0])
        self.event["location"]["address"] = "Стахановская улица"
        self.assertIn("Ориентир · <b>Стахановская улица</b>", photo_caption(self.event)[0])
        self.event["card"]["address"] = "улица Калинина (45.030000, 39.030000)"
        text, _ = notification(self.event)
        self.assertIn("📍 <b>улица Калинина</b>", text)
        self.assertNotIn("45.03", text)

    def test_route_number_is_only_a_fallback_with_a_source(self):
        refs = OsmRoads.load(Path("assets/krasnodar/road-refs.json"))
        roads = Mock()
        roads.place_near.return_value = None
        self.event["location"]["coordinates"] = {"latitude": 45.056703, "longitude": 38.875122}
        self.event["place_hint"] = local_place_hint(self.event, roads, refs)
        self.assertIn("Ориентир · <b>дорога А-289 (по OpenStreetMap)</b>", notification(self.event)[0])
        roads.place_near.return_value = "улица Калинина"
        self.assertIn("улица Калинина", local_place_hint(self.event, roads, refs))
        roads.place_near.return_value = None
        ambiguous = Mock()
        ambiguous.place_near.return_value = "А-289, 03К-580"
        self.assertIsNone(local_place_hint(self.event, roads, ambiguous))

    def test_photo_after_refinement_and_removal_preserves_observed_period(self):
        self.event["location"]["address"] = "У перекрёстка «А» и «Б» (© OpenStreetMap contributors)"
        text, keyboard = notification(self.event)
        self.assertEqual(photo_caption(self.event), (text, keyboard))
        self.assertIn("Ориентир · <b>«А» и «Б»</b>", text)
        self.assertNotIn("перекрёст", text)
        self.event.update(
            event_status="REMOVED", status="ACTIVE", first_seen_at="2026-12-12T13:12:00Z",
            last_seen_at="2026-12-12T13:36:44Z", removed_at="2026-12-12T13:42:00Z",
        )
        removed, map_button = photo_caption(self.event)
        self.assertEqual(notification(self.event), (removed, map_button))
        self.assertIn("✅ ДТП снято с карты", removed)
        self.assertIn("Снятие замечено · 12.12.2026, 16:42 МСК", removed)
        self.assertIn("Наблюдали 24 мин", removed)
        self.assertNotIn("активна", removed)
        self.assertNotIn("16:10", removed)
        self.assertNotIn("trfev", map_button.inline_keyboard[0][0].url)

    def test_explicit_address_and_unstructured_description_are_escaped(self):
        self.event["card"] = {"address": "ул. <А> & Б", "description": "<b>Дым</b>\n\n & лёд"}
        text, _ = notification(self.event)
        self.assertIn("📍 <b>ул. &lt;А&gt; &amp; Б</b>", text)
        self.assertIn("📝 &lt;b&gt;Дым&lt;/b&gt; &amp; лёд", text)
        self.assertNotIn("Ориентир", text)

    def test_missing_address_uses_only_available_button_and_boundary_warning(self):
        self.event.update(card={"address": "45.030000, 39.030000"}, estimated_near_boundary=True)
        text, keyboard = notification(self.event)
        self.assertIsNotNone(keyboard)
        self.assertNotIn("📍", text)
        self.assertNotIn("Место указано на карте", text)
        self.assertIsNone(json.loads(message_place_key(self.event))[0])
        self.assertIn(f"у границы {CITY_NAME}а указано приблизительно", text)
        self.assertNotIn("45.03", text)
        self.assertNotIn("🚗", text)
        text, keyboard = notification({"source": "yandex_live", "status": "REMOVED"})
        self.assertIsNone(keyboard)
        self.assertNotIn("📍", text)
        self.assertNotIn("Наблюдали", text)

    def test_even_long_unicode_text_fits_photo_caption(self):
        self.event.update(
            status="REMOVED", first_seen_at="2026-12-12T13:12:00Z",
            last_seen_at="2026-12-12T13:12:30Z", removed_at="2026-12-12T13:42:00Z",
            estimated_near_boundary=True, card={"address": "🚗" * 800, "description": "🚗" * 2000},
        )
        caption, keyboard = photo_caption(self.event)
        self.assertEqual(notification(self.event), (caption, keyboard))
        self.assertIn("Наблюдали менее минуты", caption)
