"""AC2USAGE1: the usage file reader. TEMP files and a frozen now; no real usage file, no clock."""

import inspect
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from jarvis import work_usage
from jarvis.n6_usage import STATUS_FRESH_S, Reading
from jarvis.work_controls import ISTANBUL
from jarvis.work_supervisor import E6State, Refused, e6_gate
from jarvis.work_usage import read_usage
from tests.adversarial import HOSTILE_NUMBERS, each

UPDATED = "2026-11-24T10:00:00"  # naive host-local time, as the conveyor writes it
WINDOW = "2026-11-19T22:04:44"
TS = datetime(2026, 11, 24, 10, 0, tzinfo=ISTANBUL).timestamp()
NOW = int(TS) + 60
UNKNOWN = Refused("usage_unknown")


def status(**changes):
    """The usage part of a real status.json; a change to None drops the key."""
    data = {"updated_at": UPDATED, "paused": False, "usage_pct": 57, "usage_hold": False,
            "pace": {"mode": "paced", "window_start": WINDOW, "usage_pct": 57,
                     "usage_source": "live:sonnet", "limit_pct": 95},
            "usage_stale": False, "usage_stale_s": None, "lanes": []}
    data.update(changes)
    return json.dumps({k: v for k, v in data.items() if v is not None}, indent=2).encode()


class ReadUsageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "status.json"

    def gate(self, raw, now=NOW):
        self.path.write_bytes(raw)
        return e6_gate(read_usage(self.path, now=now), now)

    def assert_unknown(self, raw, now=NOW):
        self.assertEqual(self.gate(raw, now), UNKNOWN)
        self.assertEqual(read_usage(self.path, now=now), ())

    def test_missing_file_is_unknown(self):
        self.assertEqual(read_usage(self.path, now=NOW), ())
        self.assertEqual(e6_gate(read_usage(self.path, now=NOW), NOW), UNKNOWN)

    def test_stale_reading_is_unknown(self):
        self.assertIsInstance(self.gate(status(), int(TS) + STATUS_FRESH_S), E6State)
        self.assert_unknown(status(), int(TS) + STATUS_FRESH_S + 1)
        self.assert_unknown(status(), int(TS) - 1)  # from the future

    def test_auth_hold_is_unknown(self):
        """updated_at is fresh, but the percentage is not: only an explicit false is accepted."""
        for flag in (True, None, 0, "false"):
            with self.subTest(flag=flag):
                self.assert_unknown(status(usage_stale=flag))

    def test_broken_file_is_unknown(self):
        good = status()
        for raw in (b"", good[:-1], b"\xff" + good, b"[]", b"null", b"[" * 100_000,
                    status(usage_pct="57"), status(usage_pct=101), status(usage_pct=None),
                    status(updated_at=None)):
            with self.subTest(raw=raw[:20]):
                self.assert_unknown(raw)

    def test_missing_window_start_is_refused_by_the_gate(self):
        self.assertEqual(self.gate(status(pace={"mode": "paced"})), UNKNOWN)

    def test_oversized_file_is_unknown(self):
        raw = status()
        with mock.patch.object(work_usage, "MAX_BYTES", len(raw)):
            self.assertIsInstance(self.gate(raw), E6State)
            self.assert_unknown(raw + b" ")  # still valid JSON: only the cap refuses it

    def test_path_has_no_default(self):
        self.assertIs(inspect.signature(read_usage).parameters["path"].default,
                      inspect.Parameter.empty)
        with self.assertRaises(TypeError):
            read_usage(now=NOW)

    def test_bad_path_or_now_never_raises(self):
        self.path.write_bytes(status())
        each(self, (None, 0, True, b"x", "", "a\x00b", self.path.parent),
             lambda p: self.assertEqual(read_usage(p, now=NOW), ()))
        each(self, HOSTILE_NUMBERS + (None, "1", []),
             lambda n: self.assertEqual(read_usage(self.path, now=n), ()))

    def test_fresh_reading_passes_the_gate(self):
        got = self.gate(status())
        self.assertEqual((type(got), got.state, got.usage_pct), (E6State, "below_line", 57.0))
        self.assertEqual(read_usage(str(self.path), now=NOW),
                         (Reading(57.0, TS, "status", WINDOW),))
        self.assertEqual(self.gate(status(usage_pct=95)), Refused("reserve"))


if __name__ == "__main__":
    unittest.main()
