"""AC2USAGE1: the usage file reader. TEMP files and a frozen now; no real usage file, no clock."""

import contextlib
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


def stamp(at):
    return datetime.fromtimestamp(at, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def row(pct=57, age=0, **changes):
    """A ledger row as the hook writes it (compact JSON), ended ``age`` seconds before NOW."""
    data = {"start": stamp(NOW - age - 900), "end": stamp(NOW - age), "wall_s": 900, "lane": "X1",
            "model": "claude-opus-5-6", "effort": "high",
            "tokens": {"input": 63, "output": 28242, "cache_read": 1787519, "cache_creation": 458516},
            "five_hour": {"start": None, "end": None}, "seven_day": {"start": 1, "end": pct},
            "tool_calls": 91, "test_runs": [], "status": None}
    return json.dumps(data | changes, separators=(",", ":")).encode()


# Copied from build/ledger/slices.jsonl on 2026-12-22.
REAL_ROW = (
    b'{"start":"2026-12-22T14:59:24.829Z","end":"2026-12-22T15:13:36.104Z","wall_s":851,'
    b'"lane":"REVEFFORT1","model":"claude-opus-5-6","effort":"medium","tokens":{"input":63,"output":28242,'
    b'"cache_read":1787519,"cache_creation":458516},"five_hour":{"start":null,"end":null},'
    b'"seven_day":{"start":92,"end":92},"tool_calls":91,"test_runs":[],"status":null}'
)


class ReadUsageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.path = root / "status.json"
        self.ledger = root / "slices.jsonl"
        self.put(row())

    def put(self, *rows):
        """The whole ledger, every row with its line break."""
        self.ledger.write_bytes(b"".join(r + b"\n" for r in rows))

    def read(self, now=NOW):
        return read_usage(self.path, self.ledger, now=now)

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
        self.put(row(age=HOUR))  # the status alone is from the future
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
        """The status file: one byte over its cap. The ledger: the last 1 MiB and the byte before it."""
        self.path.write_bytes(status())
        cap = work_usage.LEDGER_TAIL_BYTES
        self.ledger.write_bytes(b"x" * (2 * cap) + b"\n" + row() + b"\n")
        size = self.ledger.stat().st_size
        real, reads = Path.open, []

        def spy(path, *args, **kwargs):
            fh = real(path, *args, **kwargs)
            self.addCleanup(fh.close)
            wrapped = mock.MagicMock()
            inner = wrapped.__enter__.return_value
            inner.seek.side_effect = fh.seek
            inner.read.side_effect = lambda *a: reads.append((path.name, fh.tell(), a)) or fh.read(*a)
            return wrapped

        with mock.patch.object(Path, "open", spy):
            got = self.read()
        self.assertEqual(reads, [("status.json", 0, (work_usage.MAX_BYTES + 1,)),
                                 ("slices.jsonl", size - cap - 1, (cap + 1,))])
        self.assertEqual(len(got), 1)

    def test_usage_parsed_after_close(self):
        self.path.write_bytes(status())
        real_open, real_object, files, parsed = Path.open, work_usage._object, [], []

        def opened(path, *args, **kwargs):
            files.append(real_open(path, *args, **kwargs))
            return files[-1]

        def parse(data, cap):
            parsed.append([fh.closed for fh in files])
            return real_object(data, cap)

        with mock.patch.object(Path, "open", opened), mock.patch.object(work_usage, "_object", parse):
            self.assertEqual(len(self.read()), 1)
        self.assertEqual(parsed, [[True], [True, True]])  # the status, then the one ledger row

    def test_bool_now_refused(self):
        """At epoch 0 and 1 the files give a reading, so only the type of ``now`` refuses."""
        self.path.write_bytes(status(updated_at="1970-01-01T00:00:00Z",
                                     pace={"window_start": "1969-12-30T00:00:00Z"}))
        self.put(row(end="1970-01-01T00:00:00Z"))
        for flag in (False, True):
            with self.subTest(flag):
                self.assertEqual(len(self.read(int(flag))), 1)
                self.assertEqual(self.read(flag), ())

    def test_paths_have_no_default(self):
        params = inspect.signature(read_usage).parameters
        self.assertEqual(list(params), ["status_path", "ledger_path", "now"])
        for param in params.values():
            self.assertIs(param.default, inspect.Parameter.empty)

    def test_bad_path_or_now_never_raises(self):
        self.path.write_bytes(status())
        self.assertEqual(len(self.read()), 1)
        root = self.path.parent
        bad = (None, 0, True, b"x", "", "a\x00b", root)
        with contextlib.chdir(root):  # the relative names lead to the good files
            each(self, (*bad, self.path.name),
                 lambda p: self.assertEqual(read_usage(p, self.ledger, now=NOW), ()))
            each(self, (*bad, self.ledger.name, self.path, root / "none"),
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
            for which in ("status", "ledger"):
                args = [str(self.path), str(self.ledger)]
                index = 0 if which == "status" else 1
                args[index] = "\\\\?\\" + args[index] if bad == "\\\\?\\" else bad
                touched.clear()
                with self.subTest(bad=bad, which=which), \
                        mock.patch.object(n6_act_power, "_lstat", lstat), \
                        mock.patch.object(Path, "open", lambda p, *a: touched.append(f"open {p}")):
                    self.assertEqual(read_usage(*args, now=NOW), ())
                    self.assertEqual([t for t in touched if t.startswith(("\\\\", "open"))], [])

    def test_linked_path_is_refused(self):
        """A link could lead to the network. The link is simulated: making one needs rights."""
        self.path.write_bytes(status())
        real = n6_act_power._lstat
        for name, want in (("none", 57), ("status.json", None), ("slices.jsonl", None)):
            def lstat(path, name=name):
                st = real(path)
                return mock.Mock(st_mode=0o120777, st_file_attributes=0) if path.name == name else st

            with self.subTest(name=name), mock.patch.object(n6_act_power, "_lstat", lstat):
                self.assertEqual(self.pct(), want)

    def test_fresh_reading_passes_the_gate(self):
        self.put(row(57, age=60))  # the result carries now, not the time of the measurement
        got = self.gate(status())
        self.assertEqual((type(got), got.state, got.usage_pct), (E6State, "below_line", 57.0))
        self.assertEqual(read_usage(str(self.path), str(self.ledger), now=NOW),
                         (Reading(57.0, NOW, "ledger+status", WINDOW),))
        self.assertEqual(self.gate(status(usage_pct=95)), Refused("reserve"))

    def test_newer_higher_row_is_refused_as_reserve(self):
        """The conveyor holds a jump back and still writes 57 with a fresh updated_at."""
        self.put(row(57, HOUR // 2))
        self.assertIsInstance(self.gate(status()), E6State)
        self.put(row(57, HOUR // 2), row(97))
        self.assertEqual(self.gate(status()), Refused("reserve"))

    def test_later_rows_with_an_old_percentage_do_not_remove_a_higher_one(self):
        """Finding F1: another session writes its carried-over 57, or no number, after the 97."""
        self.put(row(57, 600), row(57, 400), row(57, 200), row(57))
        self.assertIsInstance(self.gate(status()), E6State)
        none = row(seven_day={"start": None, "end": None})
        self.put(row(97, 600), row(57, 400), row(57, 200), row(57), none)
        self.assertEqual(self.gate(status()), Refused("reserve"))
        self.assertEqual(self.read(), (Reading(97.0, NOW, "ledger+status", WINDOW),))

    def test_row_up_to_a_minute_ahead_counts_as_now(self):
        """Finding F2: a row written after the caller took its now is no doubt."""
        self.path.write_bytes(status())
        for ahead, counts in ((0.001, True), (30, True), (60, True), (60.001, False), (600, False)):
            with self.subTest(ahead=ahead):
                self.put(row(57), row(97, -ahead))
                self.assertEqual(self.read()[0].pct, 97 if counts else 57)
                self.put(row(97, -ahead))  # alone, and with the time of the caller
                want = (Reading(97.0, NOW, "ledger+status", WINDOW),) if counts else ()
                self.assertEqual(self.read(), want)
        ahead = status(pace={"window_start": stamp(NOW + 20)})
        self.put(row(97, -30))
        self.assert_unknown(ahead)  # it counts as now, so it is not after a start in the future

    def test_reading_is_aged_by_its_own_time(self):
        for age, want in ((0, 57), (HOUR, 57), (2 * HOUR, 57), (2 * HOUR + 1, 63), (3 * HOUR - 1, 63),
                          (3 * HOUR, 66), (5 * HOUR, 72), (24 * HOUR, 100), (24 * HOUR + 1, None),
                          (25 * HOUR, None)):
            with self.subTest(age=age):
                self.put(row(57, age))
                self.assertEqual(self.pct(), want)
        self.put(row(10, 24 * HOUR))
        self.path.write_bytes(status(usage_pct=20))
        self.assertEqual(self.read()[0].pct, 82)

    def test_larger_percentage_counts_up_to_100(self):
        self.path.write_bytes(status(usage_pct=80))
        self.assertEqual(self.read()[0].pct, 80)
        self.put(row(57, 3 * HOUR))  # 66 when aged: the status counts here too
        self.assertEqual(self.read()[0].pct, 80)
        self.put(row(99, 2 * HOUR + 1))
        self.assertEqual(self.read()[0].pct, 100)

    def test_largest_of_the_last_two_hours_decides(self):
        self.put(row(90, 2 * HOUR + 1), row(57))
        self.assertEqual(self.pct(), 57)  # only the second one is fresh
        self.put(row(90, 2 * HOUR), row(57))
        self.assertEqual(self.pct(), 90)
        self.put(row(61), row(90, 2 * HOUR), row(57))
        self.assertEqual(self.pct(), 90)

    def test_newest_row_decides_when_none_is_fresh(self):
        """The newest by its time, not by its place in the file."""
        self.put(row(57, 3 * HOUR), row(60, 5 * HOUR))  # larger, and larger still with its 15 points
        self.assertEqual(self.pct(), 66)
        for pair in ((57, 61), (61, 57)):  # the same time: the higher one
            with self.subTest(pair=pair):
                self.put(*(row(pct, 3 * HOUR) for pct in pair))
                self.assertEqual(self.pct(), 70)

    def test_row_from_before_the_window_is_left_out(self):
        for age in (HOUR, 3 * HOUR):  # neither rule may take it
            with self.subTest(age=age):
                self.path.write_bytes(status(pace={"window_start": stamp(NOW - age)}))
                self.put(row(97, age + 1), row(57))
                self.assertEqual(self.read()[0].pct, 57)
                self.put(row(97, age + 1))
                self.assertEqual(self.read(), ())
                self.put(row(80, age))  # exactly at the start: inside, as in n6_usage.resolve
                self.assertEqual(self.read()[0].pct, 80 if age == HOUR else 89)

    def test_start_counts_only_without_an_end(self):
        self.put(row(seven_day={"start": 97, "end": None}))
        self.assertEqual(self.pct(), 97)
        self.put(row(seven_day={"start": 97, "end": 60}))
        self.assertEqual(self.pct(), 60)

    def test_unusable_row_is_skipped(self):
        good = row(99)
        self.put(row(57), good)
        self.assertEqual(self.pct(), 99)
        naive = datetime.fromtimestamp(NOW, ISTANBUL).strftime("%Y-%m-%dT%H:%M:%S")
        for name, raw in (("half", good[:-1]), ("empty", b""), ("list", b"[]"), ("not utf-8", b"\xff" + good),
                          ("bom", b"\xef\xbb\xbf" + good), ("deep", b"[" * 100_000),
                          ("duplicate", b'{"tool_calls":1,' + good[1:]),
                          ("no number", row(seven_day={"start": None, "end": None})),
                          ("no week", row(seven_day=None)), ("week a list", row(seven_day=[99, 99])),
                          ("pct 101", row(101)), ("pct -1", row(-1)), ("pct true", row(True)),
                          ("pct text", row("99")), ("pct huge", row(10**400)),
                          ("bad end, good start", row(seven_day={"start": 99, "end": "99"})),
                          ("no time", row(99, end=None)), ("time a number", row(99, end=NOW)),
                          ("time without a zone", row(99, end=naive)),
                          ("time with an offset", row(99, end=naive + "+03:00")),
                          ("time broken", row(99, end="2026-13-45T10:00:00.000Z"))):
            with self.subTest(name=name):
                self.put(row(57), raw, row(56))
                self.assertEqual(self.pct(), 57)
                self.put(raw)  # alone: nothing else hides a number read from it
                self.assertIsNone(self.pct())

    def test_last_line_without_its_line_break_is_ignored(self):
        """A complete row, so only the missing line break can refuse it."""
        self.ledger.write_bytes(row(57) + b"\n" + row(97))
        self.assertEqual(self.pct(), 57)
        self.ledger.write_bytes(row(97))
        self.assertIsNone(self.pct())
        self.put(row(57), row(97))
        self.assertEqual(self.pct(), 97)

    def test_only_the_last_mib_is_read(self):
        """Real rows up to the real size. The cut falls exactly before a complete row."""
        cap = work_usage.LEDGER_TAIL_BYTES
        first, line = row(97) + b"\n", row(57) + b"\n"
        count, spaces = divmod(cap - len(first), len(line))
        tail = first + b" " * spaces + line * count
        self.assertEqual(len(tail), cap)
        for name, before, want in (("whole file", b"", 97), ("whole first line", line, 97),
                                   ("torn first line", b"x" * 50, 57), ("one byte", b"x", 57),
                                   ("cut at a space", b"x ", 57)):  # what is left is valid JSON
            with self.subTest(name=name):
                self.ledger.write_bytes(before + tail)
                self.assertEqual(self.pct(), want)
        self.ledger.write_bytes(tail + line)
        self.assertEqual(self.pct(), 57)  # the 97 now lies before the cut
        self.ledger.write_bytes(row(97) + b"\n" + b"x" * cap + b"\n")
        self.assertIsNone(self.pct())  # no good row in the part that is read

    def test_real_row_is_read(self):
        """The bytes of the real producer, with a status file of the same minute."""
        now = datetime(2026, 12, 22, 15, 14, tzinfo=UTC).timestamp()
        self.put(REAL_ROW)
        start = "2026-12-17T22:00:00"
        raw = status(updated_at="2026-12-22T18:13:40", pace={"window_start": start})
        self.assertEqual(self.gate(raw, now).usage_pct, 92)
        self.assertEqual(self.read(now), (Reading(92.0, now, "ledger+status", start),))

    def test_ledger_without_a_row_is_unknown(self):
        self.assertEqual(self.pct(), 57)
        for raw in (b"", b"\n", b"\n\n"):
            with self.subTest(raw=raw):
                self.ledger.write_bytes(raw)
                self.assert_unknown(status())

    def test_limits_are_as_decided(self):
        """The real status file was 3.3 MB on 2026-12-22, so a small cap would mean always unknown."""
        self.assertEqual((work_usage.MAX_BYTES, work_usage.LEDGER_TAIL_BYTES), (32 * 1024 * 1024, 1024 * 1024))


if __name__ == "__main__":
    unittest.main()
