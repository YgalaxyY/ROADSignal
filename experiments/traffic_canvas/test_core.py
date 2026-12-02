import json
import logging
import tempfile
import unittest
from pathlib import Path

import numpy as np

from .core import CycleConfig, DetectorConfig, Frame, Processor, monitor
from .monitor import JsonLogFormatter, YandexMapsSource
from .probe import Detection
from .state import SQLiteState, event_store, record_seen_id


PIXELS = np.zeros((32, 32), dtype=np.uint8)


def reply(identifier):
    return {"status": "ok", "trfev": identifier, "card": {"title": "ДТП", "coordinates": None}}


class CoreTests(unittest.TestCase):
    def test_registration_rolls_back_if_payload_cannot_be_saved(self):
        with event_store(":memory:") as database:
            state = SQLiteState(database)
            with self.assertRaises(TypeError):
                state.register({"trfev": "A", "card": object()})
            self.assertEqual(state.pending(), [])
            self.assertTrue(state.register({"trfev": "A", "card": None}))
            self.assertEqual([event["trfev"] for event in state.pending()], ["A"])

    def test_delivery_survives_failure_and_restart_with_old_registry(self):
        def fail(_event):
            raise RuntimeError("deliberate test error")

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "seen.db"
            detector = lambda _image: [Detection(10, 10, 1)]
            frame = Frame("one", "test", PIXELS, lambda _x, _y: reply("A"))
            with event_store(path) as database:
                record_seen_id(database, "existing")
                state = SQLiteState(database)
                with self.assertLogs("experiments.traffic_canvas.core", "ERROR") as logs:
                    failed = Processor(detector, state, fail).process(frame)
                self.assertEqual(failed["notified"], [])
                self.assertEqual(failed["delivery_errors"], 1)
                self.assertEqual(logs.records[0].fields["trfev"], "A")
                self.assertEqual([event["trfev"] for event in state.pending()], ["A"])
            sent = []
            with event_store(path) as database:
                state = SQLiteState(database)
                processor = Processor(detector, state, sent.append)
                with self.assertLogs("experiments.traffic_canvas.core", "WARNING"):
                    recovered = processor.process(Frame("outage", "test", None, frame.read_card))
                repeated = processor.process(frame)
                old = processor.process(Frame("old", "test", PIXELS, lambda _x, _y: reply("existing")))
                self.assertFalse(recovered["available"])
                self.assertEqual(recovered["notified"], ["A"])
                self.assertEqual(repeated["duplicates"], ["A"])
                self.assertEqual(old["duplicates"], ["existing"])
                self.assertEqual([item["trfev"] for item in sent], ["A"])
                self.assertEqual(state.pending(), [])

    def test_reader_errors_are_logged_and_do_not_block_other_hits(self):
        def read(x, _y):
            if x == 10:
                raise TimeoutError("do not emit raw response")
            return reply("B")

        with event_store(":memory:") as database:
            processor = Processor(
                lambda _image: [Detection(10, 10, 1), Detection(20, 20, 1)],
                SQLiteState(database), lambda _event: None,
            )
            with self.assertLogs("experiments.traffic_canvas.core", "INFO") as logs:
                result = processor.process(Frame("one", "test", PIXELS, read))
        json_logs = [json.loads(JsonLogFormatter().format(record)) for record in logs.records]
        self.assertEqual(result["read_errors"], 1)
        self.assertEqual(result["notified"], ["B"])
        self.assertEqual(json_logs[0]["event"], "card_read_failed")
        self.assertEqual(json_logs[0]["error_type"], "TimeoutError")
        self.assertNotIn("do not emit", json.dumps(json_logs))
        self.assertEqual(json_logs[-1]["registered"], 1)

    def test_cycles_and_frame_delays_are_configurable(self):
        class Source:
            def frames(self):
                yield Frame("one", "test", PIXELS, lambda _x, _y: reply("A"), delay_ms=25)

        with event_store(":memory:") as database:
            processor = Processor(
                lambda _image: [Detection(10, 10, 1)], SQLiteState(database), lambda _event: None,
            )
            waits = []
            result = list(monitor(Source(), processor, CycleConfig(2, 100), waits.append))
        self.assertEqual(waits, [0.025, 0.1, 0.025])
        self.assertEqual([(cycle, name) for cycle, name, _ in result], [(1, "one"), (2, "one")])
        self.assertEqual(result[0][2]["notified"], ["A"])
        self.assertEqual(result[1][2]["duplicates"], ["A"])

    def test_invalid_configuration_and_disabled_live_adapter(self):
        for parameters in ({"threshold": 0}, {"scales": ()}, {"scales": (float("nan"),)}):
            with self.assertRaises(ValueError):
                DetectorConfig(**parameters)
        with self.assertRaises(ValueError):
            CycleConfig(interval_ms=-1)
        with self.assertRaises(NotImplementedError):
            YandexMapsSource().frames()


if __name__ == "__main__":
    unittest.main()
