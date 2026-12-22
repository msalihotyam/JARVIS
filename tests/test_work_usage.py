"""AC2USAGE1: the usage file reader. TEMP files and a frozen now; no real usage file, no clock."""

import inspect
import json
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

from jarvis import n6_act_power, work_usage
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
HOUR = 3600


def status(**changes):
    """The usage part of a real status.json; a change to None drops the key."""
    data = {"updated_at": UPDATED, "paused": False, "usage_pct": 57, "usage_hold": False,
            "pace": {"mode": "paced", "window_start": WINDOW, "usage_pct": 57,
                     "usage_source": "live:sonnet", "limit_pct": 95},
            "usage_stale": False, "usage_stale_s": None, "lanes": []}
    data.update(changes)
    return json.dumps({k: v for k, v in data.items() if v is not None}, indent=2).encode()


def live(pct=57, age=0, family="sonnet"):
    """A real live file, measured ``age`` seconds before NOW."""
    at = datetime.fromtimestamp(NOW - age, UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    return json.dumps({"family": family, "model": family, "effort": "high", "lane": "x",
                       "base": "main", "cwd": "C:\\x", "worktree": "x", "branch": "x", "head": "0" * 40,
                       "state": "busy", "busy": True, "updated_at": at, "context_pct": None,
                       "power": {"ac": True, "pct": 100}, "paused": False, "last_auto": None,
                       "plan_pct": None, "seven_pct": pct}).encode()


class ReadUsageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.path = root / "status.json"
        self.lanes = root / "lanes"
        self.lanes.mkdir()
        self.put()

    def put(self, raw=None, name="sonnet"):
        (self.lanes / f"{name}.json").write_bytes(live() if raw is None else raw)

    def read(self, now=NOW):
        return read_usage(self.path, self.lanes, now=now)

    def pct(self):
        """The percentage with a good status file; None when unknown."""
        self.path.write_bytes(status())
        got = self.read()
        return got[0].pct if got else None

    def gate(self, raw, now=NOW):
        self.path.write_bytes(raw)
        return e6_gate(self.read(now), now)

    def assert_unknown(self, raw, now=NOW):
        self.assertEqual(self.gate(raw, now), UNKNOWN)
        self.assertEqual(self.read(now), ())

    def test_missing_file_is_unknown(self):
        self.assertEqual(self.read(), ())
        self.assertEqual(e6_gate(self.read(), NOW), UNKNOWN)

    def test_stale_reading_is_unknown(self):
        self.assertIsInstance(self.gate(status(), int(TS) + STATUS_FRESH_S), E6State)
        self.assert_unknown(status(), int(TS) + STATUS_FRESH_S + 1)
        self.put(live(age=HOUR))  # the status alone is from the future
        self.assertIsInstance(self.gate(status(), int(TS)), E6State)
        self.assert_unknown(status(), int(TS) - 1)

    def test_auth_hold_is_unknown(self):
        """updated_at is fresh, but the percentage is not: only an explicit false is accepted."""
        self.assertIsInstance(self.gate(status()), E6State)
        for flag in (True, None, 0, "false"):
            with self.subTest(flag=flag):
                self.assert_unknown(status(usage_stale=flag))

    def test_broken_file_is_unknown(self):
        good = status()
        self.assertIsInstance(self.gate(good), E6State)
        for raw in (b"", good[:-1], b"\xff" + good, b"[]", b"null", b"[" * 100_000,
                    status(usage_pct="57"), status(usage_pct=101), status(usage_pct=None),
                    status(updated_at=None)):
            with self.subTest(raw=raw[:20]):
                self.assert_unknown(raw)

    def test_duplicate_key_is_unknown(self):
        good = status()
        self.assertIsInstance(self.gate(good), E6State)
        for key in (b'"usage_stale": true', b'"usage_pct": 97'):
            with self.subTest(key=key):
                self.assert_unknown(b"{" + key + b"," + good[1:])  # json.loads keeps the last one

    def test_other_encoding_is_unknown(self):
        """json.loads would detect and accept these bytes."""
        text = status().decode()
        self.assertIsInstance(self.gate(text.encode()), E6State)
        for name in ("utf-16", "utf-16-le", "utf-32", "utf-8-sig"):
            with self.subTest(name=name):
                self.assert_unknown(text.encode(name))

    def test_missing_window_start_is_refused_by_the_gate(self):
        self.assert_unknown(status(pace={"mode": "paced"}))

    def test_oversized_file_is_unknown(self):
        raw = status()
        with mock.patch.object(work_usage, "MAX_BYTES", len(raw)):
            self.assertIsInstance(self.gate(raw), E6State)
            self.assert_unknown(raw + b" ")  # still valid JSON: only the cap refuses it

    def test_reads_are_bounded(self):
        """No file is read further than one byte over its cap."""
        self.path.write_bytes(status())
        real, sizes = Path.open, {}

        def spy(path, *args, **kwargs):
            fh = real(path, *args, **kwargs)
            self.addCleanup(fh.close)
            wrapped = mock.MagicMock()
            wrapped.__enter__.return_value.read.side_effect = (
                lambda *a: sizes.setdefault(path.name, a) and fh.read(*a))
            return wrapped

        with mock.patch.object(Path, "open", spy):
            got = self.read()
        self.assertEqual(sizes, {"status.json": (work_usage.MAX_BYTES + 1,),
                                 "sonnet.json": (work_usage.LIVE_MAX_BYTES + 1,)})
        self.assertEqual(len(got), 1)

    def test_paths_have_no_default(self):
        params = inspect.signature(read_usage).parameters
        self.assertEqual(list(params), ["status_path", "lanes_dir", "now"])
        for param in params.values():
            self.assertIs(param.default, inspect.Parameter.empty)

    def test_bad_path_or_now_never_raises(self):
        self.path.write_bytes(status())
        self.assertEqual(len(self.read()), 1)
        bad = (None, 0, True, b"x", "", "a\x00b", "status.json")
        each(self, (*bad, self.lanes),
             lambda p: self.assertEqual(read_usage(p, self.lanes, now=NOW), ()))
        each(self, (*bad, self.path, self.lanes / "none"),
             lambda p: self.assertEqual(read_usage(self.path, p, now=NOW), ()))
        each(self, HOSTILE_NUMBERS + (None, "1", []),
             lambda n: self.assertEqual(self.read(n), ()))

    def test_unc_or_device_path_is_never_touched(self):
        """Every way to the disk is a recorder: the result alone would also be () for a dead host."""
        self.path.write_bytes(status())
        touched = []
        real = n6_act_power._lstat

        def lstat(path):
            touched.append(str(path))
            return real(self.path if str(path).startswith("\\\\") else path)

        for bad in (r"\\srv\share\x", "//srv/share/x", r"\\.\C:\x", r"\\?\UNC\srv\share\x",
                    "\\\\?\\"):
            for which in ("status", "lanes"):
                args = [str(self.path), str(self.lanes)]
                index = 0 if which == "status" else 1
                args[index] = "\\\\?\\" + args[index] if bad == "\\\\?\\" else bad
                touched.clear()
                with self.subTest(bad=bad, which=which), \
                        mock.patch.object(n6_act_power, "_lstat", lstat), \
                        mock.patch.object(Path, "open", lambda p, *a: touched.append(f"open {p}")), \
                        mock.patch.object(Path, "glob", lambda p, *a: touched.append(f"glob {p}")):
                    self.assertEqual(read_usage(*args, now=NOW), ())
                    self.assertEqual([t for t in touched if t.startswith(("\\\\", "open", "glob"))], [])

    def test_linked_path_is_refused(self):
        """A link could lead to the network. The link is simulated: making one needs rights."""
        self.path.write_bytes(status())
        self.put(live(97), "opus")
        real = n6_act_power._lstat
        for name, want in (("none", 97), ("status.json", None), ("lanes", None), ("opus.json", 57)):
            def lstat(path, name=name):
                st = real(path)
                return mock.Mock(st_mode=0o120777, st_file_attributes=0) if path.name == name else st

            with self.subTest(name=name), mock.patch.object(n6_act_power, "_lstat", lstat):
                self.assertEqual(self.pct(), want)

    def test_fresh_reading_passes_the_gate(self):
        self.put(live(57, age=60))  # the result carries now, not the time of the measurement
        got = self.gate(status())
        self.assertEqual((type(got), got.state, got.usage_pct), (E6State, "below_line", 57.0))
        self.assertEqual(read_usage(str(self.path), str(self.lanes), now=NOW),
                         (Reading(57.0, NOW, "live:sonnet+status", WINDOW),))
        self.assertEqual(self.gate(status(usage_pct=95)), Refused("reserve"))

    def test_newer_higher_live_reading_is_refused_as_reserve(self):
        """The conveyor holds a jump back and still writes 57 with a fresh updated_at."""
        self.put(live(57, age=HOUR // 2))
        self.assertIsInstance(self.gate(status()), E6State)
        self.put(live(97), "opus")
        self.assertEqual(self.gate(status()), Refused("reserve"))

    def test_old_percentage_under_a_new_stamp_does_not_hide_a_higher_one(self):
        """The hook that writes the live files can stamp an old percentage with the time of the write."""
        self.put(live(57))
        self.assertIsInstance(self.gate(status()), E6State)
        self.put(live(97, age=60), "opus")
        self.assertEqual(self.gate(status()), Refused("reserve"))
        self.assertEqual(self.read(), (Reading(97.0, NOW, "live:opus+status", WINDOW),))

    def test_reading_is_aged_by_its_own_time(self):
        for age, want in ((0, 57), (HOUR, 57), (2 * HOUR, 57), (2 * HOUR + 1, 63), (3 * HOUR - 1, 63),
                          (3 * HOUR, 66), (5 * HOUR, 72), (24 * HOUR, 100), (24 * HOUR + 1, None),
                          (25 * HOUR, None)):
            with self.subTest(age=age):
                self.put(live(57, age))
                self.assertEqual(self.pct(), want)
        self.put(live(10, 24 * HOUR))
        self.path.write_bytes(status(usage_pct=20))
        self.assertEqual(self.read()[0].pct, 82)

    def test_larger_percentage_counts_up_to_100(self):
        self.path.write_bytes(status(usage_pct=80))
        self.assertEqual(self.read()[0].pct, 80)
        self.put(live(57, 3 * HOUR))  # 66 when aged: the status counts here too
        self.assertEqual(self.read()[0].pct, 80)
        self.put(live(99, 2 * HOUR + 1))
        self.assertEqual(self.read()[0].pct, 100)

    def test_largest_of_the_last_two_hours_decides(self):
        self.put(live(90, 2 * HOUR + 1), "opus")
        self.assertEqual(self.pct(), 57)  # only sonnet is fresh
        self.put(live(90, 2 * HOUR), "opus")
        self.assertEqual(self.pct(), 90)
        self.put(live(61), "fable")
        self.assertEqual(self.pct(), 90)

    def test_newest_live_reading_decides_when_none_is_fresh(self):
        self.put(live(57, 3 * HOUR))
        self.put(live(60, 5 * HOUR), "opus")  # larger, and larger still with its 15 points
        self.assertEqual(self.pct(), 66)
        self.put(live(61, 3 * HOUR), "zeta")  # the same time as sonnet: the higher one, though read last
        self.assertEqual(self.pct(), 70)

    def test_live_file_from_before_the_window_is_left_out(self):
        start = NOW - HOUR
        self.path.write_bytes(status(pace={"window_start": datetime.fromtimestamp(start, UTC).isoformat()}))
        self.put(live(97, HOUR + 1), "opus")
        self.assertEqual(self.read()[0].pct, 57)
        self.put(live(97, HOUR), "opus")  # exactly at the start: inside, as in n6_usage.resolve
        self.assertEqual(self.read()[0].pct, 97)
        (self.lanes / "sonnet.json").unlink()
        for age in (HOUR + 1, 3 * HOUR):  # alone: neither rule may take it
            with self.subTest(age=age):
                self.put(live(97, age), "opus")
                self.assertEqual(self.read(), ())

    def test_unusable_live_file_is_skipped(self):
        good = live(99)
        wide = good + b" " * (work_usage.LIVE_MAX_BYTES + 1 - len(good))
        self.put(wide[:-1], "opus")
        self.assertEqual(self.pct(), 99)  # exactly at the cap
        (self.lanes / "folder.json").mkdir()
        (self.lanes / "folder.json" / "deep.json").write_bytes(good)  # only files directly in the folder count
        for name, raw in (("future", live(99, -1)), ("old family", live(99, 18 * 24 * HOUR)),
                          ("oversized", wide), ("broken", good[:-1]), ("empty", b""),
                          ("list", b"[]"), ("utf-16", good.decode().encode("utf-16")),
                          ("duplicate", b'{"seven_pct": 1,' + good[1:]),
                          ("no pct", live(None)), ("pct 101", live(101)), ("pct true", live(True))):
            with self.subTest(name=name):
                self.put(raw, "opus")
                self.assertEqual(self.pct(), 57)

    def test_no_live_file_is_unknown(self):
        self.assertEqual(self.pct(), 57)
        (self.lanes / "sonnet.json").rename(self.lanes / "sonnet.json.tmp")
        self.assert_unknown(status())

    def test_caps_are_as_decided(self):
        """The real status file was 3.3 MB on 2026-12-22, so a small cap would mean always unknown."""
        self.assertEqual((work_usage.MAX_BYTES, work_usage.LIVE_MAX_BYTES, work_usage.LIVE_MAX_FILES),
                         (32 * 1024 * 1024, 64 * 1024, 20))

    def test_too_many_live_files_are_unknown(self):
        for n in range(work_usage.LIVE_MAX_FILES - 1):
            self.put(live(50), f"f{n}")
        self.assertEqual(self.pct(), 57)
        self.put(live(50), "one more")
        self.assertIsNone(self.pct())


if __name__ == "__main__":
    unittest.main()
