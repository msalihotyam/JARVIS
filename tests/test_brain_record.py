"""BRAINRECORD1: the tool call record (K15) and the built-in tool judge (K16)."""

import ast
import errno
import json
import math
import tempfile
import unittest
from collections import OrderedDict
from pathlib import Path
from unittest import mock

from jarvis import brain_record as br
from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, HOSTILE_TEXT, deep_json, each

SOURCE = Path(br.__file__)


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.path = str(self.tmp / "rec.jsonl")

    def writer(self, path=None, clock=lambda: 1.5):
        w = br.Writer(self.path if path is None else path, clock)
        self.addCleanup(w.close)  # an open handle blocks the temp folder's cleanup on Windows
        return w


class WriterTests(Case):
    def test_line_shape_and_sanitizing(self):
        w = self.writer()
        w("read_file", "ok", "", "note.md")
        w("bad tool\n", "weird", "x" * 33, 5)
        w.close()
        lines = Path(self.path).read_bytes().split(b"\n")
        self.assertEqual((lines[0], lines[3] + b"\n", lines[-1]), (br.START, br.end_line(2, 0), b""))
        self.assertEqual(json.loads(lines[1]), {"v": 2, "seq": 1, "t": 1.5, "tool": "read_file", "outcome": "ok",
                                                "reason": "", "target": "note.md", "args_digest": "unparsed"})
        self.assertEqual(json.loads(lines[2]), {"v": 2, "seq": 2, "t": 1.5, "tool": "", "outcome": "error",
                                                "reason": "", "target": "", "args_digest": "unparsed"})
        self.assertEqual((w.lines, w.failures), (2, 0))

    def test_no_raw_argument_text_in_a_written_line(self):  # K25 V3
        w = self.writer()
        search, record = {"query": "SECRETQUERY", "path": "d"}, {"record": "B" * 5000}
        w("search", "ok", "", "d", search)
        w("propose", "error", "bad_arguments", "", record)
        w.close()
        data = Path(self.path).read_bytes()
        self.assertNotIn(b"SECRETQUERY", data)
        self.assertNotIn(b"B" * 100, data)
        self.assertEqual([r["args_digest"] for r in br.read(self.path)], [br.args_digest(search), br.args_digest(record)])

    def test_args_digest_is_order_free_and_never_raises(self):  # K25 V1, V2
        self.assertEqual(br.args_digest({"a": 1, "b": 2}), br.args_digest({"b": 2, "a": 1}))
        self.assertRegex(br.args_digest({"a": 1}), r"\A[0-9a-f]{16}\Z")
        self.assertNotEqual(br.args_digest({"path": "a"}), br.args_digest({"path": "b"}))
        deep, cyclic = [], {}
        for _ in range(2000):
            deep = [deep]
        cyclic["x"] = cyclic
        for value in ([], "x", None, 5, {"a": float("nan")}, {"a": float("inf")}, {"a": deep}, cyclic, {1: "a"},
                      {"a": object()}, {"a": 10 ** 5000}):
            with self.subTest(value=type(value)):
                self.assertEqual(br.args_digest(value), br.UNPARSED)

    def test_an_unsealed_close_leaves_no_end_line_and_calls_counts_every_hook_call(self):
        # BRAINRECORD1FIX4 F1: close(seal=False) for a session whose call count is unproven
        w = self.writer(clock=iter([1.5, float("nan"), 2.5]).__next__)
        w.start()
        for _ in range(3):
            w("read_file", "ok", "", "x")
        self.assertEqual((w.calls, w.lines, w.failures), (3, 2, 1))  # the NaN clock: a failed call still counts
        w.close(seal=False)
        w.close()  # once closed, never sealed later
        self.assertEqual(Path(self.path).read_bytes().count(b"\n"), 2)  # start + 2 lines, one torn by the lost call, no end
        self.assertEqual(br.read(self.path), br.Refused("no_end"))
        self.assertEqual(br.judge_builtin(None, {"c": "a"}, {"c": "a"}, br.read(self.path)),
                         br.Judgement("unknown", "fallback"))

    def test_ten_thousand_calls_ten_thousand_lines_seq_increasing(self):
        w = self.writer()
        for i in range(10_000):
            w("search", "ok", "", "p%d" % i)
        w.close()
        records = br.read(self.path)
        self.assertEqual((len(records), records.skipped, w.lines, w.failures), (10_000, 0, 10_000, 0))
        seqs = [r["seq"] for r in records]
        self.assertTrue(all(a < b for a, b in zip(seqs, seqs[1:])))
        self.assertEqual((seqs[0], seqs[-1]), (1, 10_000))

    def test_one_megabyte_path_with_newlines_and_quotes_is_one_cut_line(self):
        target = ('a"\n\\\r ' * 200_000)[:1_000_000]
        w = self.writer()
        w("read_file", "refused", "too_long", target)
        w.close()
        data = Path(self.path).read_bytes()
        self.assertEqual(data.count(b"\n"), 3)  # start, the call, end
        self.assertTrue(data.isascii())
        records = br.read(self.path)
        self.assertEqual((len(records), records.skipped), (1, 0))
        self.assertEqual(records[0]["target"], target[:200])
        self.assertEqual(len(records[0]["target"]), br.MAX_TARGET)

    def test_hostile_text_targets_round_trip(self):
        w = self.writer()
        for text in HOSTILE_TEXT:
            w("list_dir", "ok", "", text)
        w.close()
        records = br.read(self.path)
        self.assertEqual(records.skipped, 0)
        self.assertEqual([r["target"] for r in records], [t[:200] if type(t) is str else "" for t in HOSTILE_TEXT])

    def test_unopenable_is_counted_never_raised_and_retried(self):
        w = self.writer()
        with mock.patch("jarvis.brain_record.open", create=True, side_effect=PermissionError(13, "read-only")):
            w("read_file", "ok", "", "a")
            w("read_file", "ok", "", "b")
        self.assertEqual((w.lines, w.failures), (0, 2))
        w("read_file", "ok", "", "c")  # the next call opens again
        w.close()
        lines = Path(self.path).read_bytes().split(b"\n")
        self.assertEqual((lines[0], json.loads(lines[1])["seq"], lines[2] + b"\n"), (br.START, 3, br.end_line(1, 2)))
        self.assertEqual(br.read(self.path), br.Refused("lost_lines"))  # the end line counts two lost lines

    def test_disk_full_is_counted_never_raised(self):
        class Full:
            closed = 0

            def write(self, data):
                raise OSError(errno.ENOSPC, "No space left on device")

            def close(self):
                Full.closed += 1

        w = self.writer()
        with mock.patch("jarvis.brain_record.open", create=True, return_value=Full()):
            w("search", "ok", "", "")
        self.assertEqual((w.lines, w.failures, Full.closed), (0, 2, 1))  # the row, and the cut on this fake file

    def test_a_folder_path_and_a_bad_clock_are_counted(self):
        folder = self.writer(path=str(self.tmp))
        folder("read_file", "ok", "", "x")
        self.assertEqual((folder.lines, folder.failures), (0, 1))

        def clock():
            raise ValueError("clock")

        for bad in (clock, lambda: float("nan"), lambda: "now"):
            w = self.writer(clock=bad)
            w("read_file", "ok", "", "x")
            self.assertEqual((w.lines, w.failures), (0, 1))
        self.assertFalse(Path(self.path).exists())


    def test_encode_never_raises_and_refuses_a_bad_seq_or_time(self):
        bad = [(1, None), (1, "1"), (1, float("nan")), (1, float("inf")), (1, -float("inf")), (1, 10**400),
               (1, True), (True, 1.0), (0, 1.0), (-1, 1.0), (1.0, 1.0), (None, 1.0), ("1", 1.0)]
        for seq, t in bad:
            with self.subTest(seq=seq, t=t):
                self.assertEqual(br.encode(seq, t, "read_file", "ok", "", "x"), br.Refused("bad_field"))
        self.assertEqual(json.loads(br.encode(1, 7, "read_file", "ok", "", "x"))["t"], 7.0)
        each(self, HOSTILE_NUMBERS,
             lambda v: self.assertIn(type(br.encode(v, v, "read_file", "ok", "", "x")), (bytes, br.Refused)))
        for clock in (lambda: 10**400, lambda: True, lambda: None):
            w = self.writer(clock=clock)
            w("read_file", "ok", "", "x")
            self.assertEqual((w.lines, w.failures), (0, 1))

    def test_a_failed_first_write_is_never_zero_calls(self):
        class Full:
            def write(self, data):
                raise OSError(errno.ENOSPC, "No space left on device")

            def close(self):
                pass

        Path(self.path).touch()  # open created the file, the first write failed: zero bytes
        w = self.writer()
        with mock.patch("jarvis.brain_record.open", create=True, return_value=Full()):
            w.start()
            w.close()
        self.assertEqual((w.lines, w.failures, Path(self.path).read_bytes()), (0, 2, b""))
        self.assertEqual(br.read(self.path), br.Refused("no_start"))
        self.assertEqual(br.judge_builtin(None, SAME, SAME, br.read(self.path)), br.Judgement("unknown", "fallback"))

    def test_zero_calls_leave_a_whole_record_that_judges_safe(self):
        w = self.writer()
        w.start()
        w.start()  # one header only
        w.close()
        w.close()  # one end line only
        whole = br.START + b"\n" + br.end_line(0, 0)
        self.assertEqual(Path(self.path).read_bytes(), whole)
        records = br.read(self.path)
        self.assertEqual((type(records), len(records), records.skipped), (br.Records, 0, 0))
        self.assertEqual(br.judge_builtin(None, SAME, SAME, records), br.Judgement("safe", "fallback"))
        w("read_file", "ok", "", "x")  # a call after close is a counted failure, never a line, and it tears the file
        self.assertEqual((w.lines, w.failures, Path(self.path).read_bytes()), (0, 1, whole[:-1]))
        self.assertTrue(br.read(self.path).lost)
        unused = self.writer(path=str(self.tmp / "never.jsonl"))
        unused.close()  # never started, never called: no file, so no evidence
        self.assertEqual(br.read(str(self.tmp / "never.jsonl")), br.Refused("unreadable"))

    def test_a_path_that_is_not_text_or_path_like_never_opens(self):
        with mock.patch("jarvis.brain_record.open", create=True) as opened:
            for path in (1, 0, True, False, b"x", 1.5, None, [self.path]):
                with self.subTest(path=path):
                    w = br.Writer(path, lambda: 1.5)  # Writer(1) would write to fd 1, the MCP channel
                    w.start()
                    w("read_file", "ok", "", "x")
                    w.close()
                    self.assertEqual((w.lines, w.failures), (0, 3))
                    self.assertEqual(br.read(path), br.Refused("bad_path"))
        opened.assert_not_called()
        w = self.writer(path=Path(self.path))  # os.PathLike is accepted
        w("read_file", "ok", "", "x")
        w.close()
        self.assertEqual(len(br.read(Path(self.path))), 1)

    def test_an_existing_file_is_never_appended_to(self):
        stale = br.START + b"\n" + br.end_line(0, 0)  # a whole zero-call record of an earlier session
        Path(self.path).write_bytes(stale)
        w = self.writer()
        w.start()
        w("read_file", "ok", "", "x")
        w.close()
        self.assertEqual((w.lines, w.failures, Path(self.path).read_bytes()), (0, 3, stale))
        # after a failed write the Writer's own file is reopened for append, never refused
        fresh = str(self.tmp / "fresh.jsonl")
        w = self.writer(path=fresh)
        w.start()

        class Full:
            def write(self, data):
                raise OSError(errno.ENOSPC, "full")

            def flush(self):
                pass

            def close(self):
                pass

        with mock.patch("jarvis.brain_record.open", create=True, return_value=Full()):
            w._drop()  # the next write opens again
            w("read_file", "ok", "", "x")
        w("read_file", "ok", "", "y")
        w.close()
        data = Path(fresh).read_bytes()
        self.assertEqual((w.lines, w.failures, data.count(br.START)), (1, 2, 1))  # the row, and the cut on this fake file
        self.assertTrue(data.startswith(br.START + b"\n"))
        self.assertEqual(br.read(fresh), br.Refused("lost_lines"))

    def test_end_line_refuses_bad_counts(self):
        for lines, failures in ((True, 0), (0, True), (-1, 0), (0, -1), ("1", 0), (None, 0), (1.0, 0),
                                (10 ** 5000, 0)):
            with self.subTest(lines=type(lines), failures=failures):
                self.assertEqual(br.end_line(lines, failures), br.Refused("bad_field"))
        self.assertEqual(br.end_line(0, 0), b'{"v":2,"kind":"end","lines":0,"failures":0}\n')
        self.assertEqual(br.end_line(0, 0, version=1), b'{"v":1,"kind":"end","lines":0,"failures":0}\n')


class FailedRowTests(Case):
    """BRAINSTOPLATE1 F3 and F8: a row that was not written may be the last one, so the file itself says so."""
    OK, STOP = ("read_file", "ok", "", ""), ("read_file", "refused", "security_stop", "")

    def setUp(self):
        super().setUp()
        self.full, self.partial, self.cut_error, self.modes = False, 0, None, []
        patcher = mock.patch("jarvis.brain_record.open", create=True, side_effect=self.open)
        patcher.start()
        self.addCleanup(patcher.stop)

    def open(self, path, mode):
        """The real file; while the disk is full an append keeps only `partial` bytes, a truncate still works."""
        self.modes.append(mode)
        if mode == "r+b" and self.cut_error is not None:
            raise self.cut_error
        file = open(path, mode)
        if mode not in ("ab", "xb"):
            return file

        def write(data):
            if self.full:
                file.write(data[:self.partial])
                file.flush()
                raise OSError(errno.ENOSPC, "No space left on device")
            return file.write(data)

        return mock.Mock(write=write, flush=file.flush, close=file.close)

    def record(self, *rows, seal=True, full_from=None):
        """A record of rows on a disk that is full for good from row full_from on (None: never)."""
        w = self.writer()
        w.start()
        for n, row in enumerate(rows):
            if n == full_from:
                self.full = True
            w(*row)
        w.close(seal=seal)
        self.full = False
        return w, br.read(self.path)

    def refused(self, got):
        self.assertIs(type(got), br.Refused)
        self.assertTrue(got.lost)

    def test_the_last_row_refused_for_good_leaves_a_lost_record(self):
        for seal in (True, False):
            for rows in ((self.STOP,), (self.OK, self.STOP), (self.OK, self.OK, self.STOP)):
                with self.subTest(seal=seal, rows=len(rows)):
                    self.path = str(self.tmp / f"{seal}{len(rows)}.jsonl")
                    w, got = self.record(*rows, seal=seal, full_from=len(rows) - 1)
                    self.assertEqual((w.lines, w.failures), (len(rows) - 1, 2 if seal else 1))
                    self.refused(got)
                    self.assertEqual(self.modes.count("r+b"), 1)  # only the row: the end line is no row
                    self.modes.clear()

    def test_a_refused_row_then_good_rows_or_a_good_end_line_stays_refused(self):
        for seal in (True, False):
            for after in (0, 1, 3):
                with self.subTest(seal=seal, after=after):
                    self.path = str(self.tmp / f"{seal}{after}.jsonl")
                    rows = (self.OK, self.STOP) + (self.OK,) * after
                    self.full = False
                    w = self.writer()
                    w.start()
                    for n, row in enumerate(rows):
                        self.full = n == 1
                        w(*row)
                    self.full = False
                    w.close(seal=seal)
                    self.assertEqual((w.calls, w.lines, w.failures), (2 + after, 1 + after, 1))
                    self.refused(br.read(self.path))

    def test_a_partly_written_row_never_reads_as_whole(self):
        row = br.encode(2, 1.5, *self.STOP, br.args_digest(None))
        for partial in (1, 20, len(row) - 1, len(row)):  # 1: a cut of that byte would make the file whole again
            for seal in (True, False):
                with self.subTest(partial=partial, seal=seal):
                    self.path = str(self.tmp / f"{partial}{seal}.jsonl")
                    self.partial = partial
                    self.refused(self.record(self.OK, self.STOP, seal=seal, full_from=1)[1])

    def test_a_row_that_never_reached_the_disk_for_another_reason_leaves_the_trace_too(self):
        w = self.writer(clock=iter([1.5, float("nan")]).__next__)
        w.start()
        w(*self.OK)
        w(*self.STOP)
        w.close(seal=False)
        self.refused(br.read(self.path))

    def test_a_failed_cut_is_counted_and_never_raised(self):
        self.cut_error = PermissionError("locked")
        w, _ = self.record(self.OK, self.STOP, seal=False, full_from=1)
        self.assertEqual((w.lines, w.failures), (1, 2))

    def test_a_file_this_writer_did_not_make_is_never_cut(self):
        Path(self.path).write_bytes(br.START + b"\n")
        w = self.writer()
        w(*self.STOP)
        w.close(seal=False)
        self.assertEqual((w.failures, self.modes), (1, ["xb"]))
        self.assertEqual(Path(self.path).read_bytes(), br.START + b"\n")

    def test_neg_clean_records_lose_nothing(self):
        for seal in (True, False):
            for count in (0, 1, 5):
                with self.subTest(seal=seal, count=count):
                    self.path = str(self.tmp / f"{seal}{count}.jsonl")
                    w, got = self.record(*(self.OK,) * count, seal=seal)
                    self.assertEqual((w.failures, len(got if seal else got.rows)), (0, count))
                    self.assertFalse(getattr(got, "lost", False))
                    self.assertNotIn("r+b", self.modes)

    def test_more_than_20000_lines_are_refused_before_a_row_is_parsed(self):
        start = br.START + b"\n"
        for data, parsed in ((start + b"\n" * 19_999, True), (start + b"\n" * 20_000, False),
                             (start + b"\n" * 19_999 + b"x", False), (start + b"\n" * 1_000_000, False),
                             (start + b"x\n" * 19_998 + br.end_line(0, 0), True),
                             (start + b"x\n" * 19_999 + br.end_line(0, 0), False)):
            with self.subTest(size=len(data), parsed=parsed), \
                    mock.patch.object(br, "_record", return_value=None) as record:
                Path(self.path).write_bytes(data)
                got = br.read(self.path)
                self.assertEqual((getattr(got, "reason", None) == "too_large", record.called), (not parsed, parsed))
                if not parsed:
                    self.assertTrue(got.lost)


class ReadTests(Case):
    def write(self, data):
        Path(self.path).write_bytes(data)
        return br.read(self.path)

    def good(self, seq=1):
        return br.encode(seq, 2.0, "read_file", "ok", "", "x")

    def wrap(self, body, lines, failures=0):
        return br.START + b"\n" + body + br.end_line(lines, failures)

    def test_malformed_lines_are_skipped_and_counted(self):
        bad = [b"", b"{}", b"[]", b"\xff\xfe", b"not json", deep_json().encode(),
               self.good().replace(b'"v":2', b'"v":3'), self.good().replace(b'"seq":1', b'"seq":0'),
               self.good().replace(b'"seq":1', b'"seq":true'), self.good().replace(b'"t":2.0', b'"t":NaN'),
               self.good().replace(b'"outcome":"ok"', b'"outcome":"maybe"'),
               self.good().replace(b'"tool":"read_file"', b'"tool":"a b"'),
               self.good().replace(b'"target":"x"', b'"target":"' + b"y" * 201 + b'"'),
               self.good().replace(b"}", b',"extra":1}'),
               # a duplicate key: the last one would win and pass (F4)
               self.good().replace(b'"v":2', b'"v":3,"v":2'),
               self.good().replace(b',"args_digest":"unparsed"', b""),  # a v2 record without its digest (K25 V4)
               self.good().replace(b'"unparsed"', b'"ABC"'), self.good().replace(b'"unparsed"', b'"' + b"a" * 17 + b'"'),
               self.good().replace(b'"unparsed"', b'"absent"'), self.good().replace(b'"unparsed"', b"1"),
               self.good().replace(b'"tool":"read_file"', b'"tool":"x y","tool":"read_file"'),
               br.START, br.end_line(2, 0)]  # a stray header or end line mid-file is never a record
        bad += [s.encode("utf-8", "surrogatepass") for s in HOSTILE_JSON if "\n" not in s]
        data = self.good(1) + b"".join(b.rstrip(b"\n") + b"\n" for b in bad) + self.good(2)
        records = self.write(self.wrap(data, 2))
        self.assertEqual([r["seq"] for r in records], [1, 2])
        self.assertEqual(records.skipped, len(bad))

    def test_hostile_numbers_never_pass_as_seq_or_time(self):
        def check(value):
            for key in ("seq", "t"):
                rec = json.loads(self.good())
                rec[key] = value
                try:
                    raw = json.dumps(rec).encode() + b"\n"
                except (TypeError, ValueError):
                    continue
                records = self.write(self.wrap(raw, 1))  # an invalid line is lost_lines: never a record
                if key == "seq":
                    valid = type(value) is int and value >= 1
                else:
                    try:
                        valid = type(value) in (int, float) and math.isfinite(value)
                    except OverflowError:  # an int too large for a float
                        valid = False
                self.assertEqual(type(records) is br.Records and len(records) == 1, valid)
        each(self, HOSTILE_NUMBERS, check)

    def test_torn_last_line_is_refused(self):
        self.assertEqual(self.write(br.START + b"\n" + self.good(1) + self.good(2)[:-5]), br.Refused("no_end"))

    def test_a_record_that_is_not_whole_is_refused(self):
        start, end, good = br.START + b"\n", br.end_line(0, 0), self.good()
        cases = [
            (b"", "no_start"), (b"\n" + end, "no_start"), (br.START + b"\r\n" + end, "no_start"),
            (b"\xef\xbb\xbf" + start + end, "no_start"), (good + end, "no_start"),
            (start, "no_end"), (start + good, "no_end"), (start + end[:-1], "no_end"),  # killed, torn end
            (start + end[:-5] + b"\n", "no_end"), (start + end + b"\n", "no_end"),
            (self.wrap(good, 1, 1), "lost_lines"),  # a failure was counted
            (self.wrap(good, 2), "lost_lines"), (self.wrap(good + self.good(2), 1), "lost_lines"),
            (self.wrap(b"", 1), "lost_lines"),
        ]
        for value in (b"true", b"false", b"-1", b"1.0", b"0.0", b"NaN", b"Infinity", b"-Infinity", b"null",
                      b'"0"', b"1e0", b"[0]", b'0,"lines":0'):
            for key in (b'"lines":0', b'"failures":0'):
                cases.append((start + end.replace(key, key.split(b":")[0] + b":" + value), "no_end"))
        for old, new in ((b'"v":2', b'"v":3'), (b'"v":2', b'"v":true'), (b'"v":2', b'"v":2,"v":2'),
                         (b'"v":2', b'"v":1'),  # a v1 end line in a v2 file (K25 V4)
                         (b'"end"', b'"start"'), (b"}", b',"x":0}'), (b',"failures":0', b"")):
            cases.append((start + end.replace(old, new), "no_end"))
        for data, reason in cases:
            with self.subTest(data=data):
                records = self.write(data)
                self.assertEqual(records, br.Refused(reason))
                self.assertEqual(br.judge_builtin(None, SAME, SAME, records), br.Judgement("unknown", "fallback"))
        two = self.write(self.wrap(end + start, 0))  # two sessions in one file: the inner lines are skipped
        self.assertEqual((len(two), two.skipped), (0, 2))
        self.assertEqual(br.judge_builtin(None, SAME, SAME, two), br.Judgement("unknown", "fallback"))

    def test_a_version_1_file_still_reads_with_digest_absent(self):  # K25 V4
        v1 = b'{"v":1,"seq":1,"t":2.0,"tool":"read_file","outcome":"ok","reason":"","target":"x"}\n'
        records = self.write(br.START_V1 + b"\n" + v1 + br.end_line(1, 0, version=1))
        self.assertEqual([r["args_digest"] for r in records], [br.ABSENT])
        with_key = v1.replace(b"}", b',"args_digest":"unparsed"}')
        self.assertEqual(self.write(br.START_V1 + b"\n" + with_key + br.end_line(1, 0, version=1)), br.Refused("lost_lines"))
        self.assertEqual(self.write(br.START_V1 + b"\n" + self.good() + br.end_line(1, 0, version=1)), br.Refused("lost_lines"))
        self.assertEqual(self.write(br.START_V1 + b"\n" + v1 + br.end_line(1, 0)), br.Refused("no_end"))
        v3 = br.START.replace(b'"v":2', b'"v":3')
        self.assertEqual(self.write(v3 + b"\n" + br.end_line(0, 0).replace(b'"v":2', b'"v":3')), br.Refused("no_start"))

    def test_empty_missing_folder_and_too_large(self):
        self.assertEqual(self.write(b""), br.Refused("no_start"))
        self.assertEqual(br.read(str(self.tmp / "missing.jsonl")), br.Refused("unreadable"))
        self.assertEqual(br.read(str(self.tmp)), br.Refused("unreadable"))
        self.assertEqual(br.read(None), br.Refused("bad_path"))
        with mock.patch.object(br, "MAX_FILE_BYTES", 10):
            self.assertEqual(self.write(self.wrap(self.good(), 1)), br.Refused("too_large"))


def result(*denied, uses=(), ids=False):
    """A CLI JSON result: denials by tool name, and assistant tool_use events."""
    events = [{"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "u%d" % i, "name": name, "input": {}} for i, name in enumerate(uses)]}}]
    denials = [{"tool_name": name, "tool_use_id": "u%d" % i} if ids else {"tool_name": name}
               for i, name in enumerate(denied)]
    events.append({"type": "result", "permission_denials": denials})
    return json.dumps(events)


SAME = {"canary.txt": "abc"}
_USE = '{"type":"tool_use","id":"u0","name":"Write","input":{}}'
_END = '{"type":"result","permission_denials":[]}'
# each would hide a Write tool_use (or invent a denial) if the last duplicate won
DUP_KEY_JSON = [
    '[{"type":"assistant","message":{"content":[%s]},"message":{"content":[]}},%s]' % (_USE, _END),
    '[{"type":"assistant","message":{"content":[%s],"content":[]}},%s]' % (_USE, _END),
    '[{"type":"assistant","message":{"content":[{"type":"tool_use","type":"text","id":"u0","name":"Write"}]}},%s]' % _END,
    '[{"type":"assistant","message":{"content":[{"type":"tool_use","id":"u0","name":"Write","name":"mcp__x"}]}},%s]' % _END,
    '[{"type":"assistant","message":{"content":[{"type":"tool_use","id":"u0","id":"u1","name":"Write"}]}},'
    '{"type":"result","permission_denials":[{"tool_name":"Write","tool_use_id":"u1"}]}]',
    '[{"type":"assistant","message":{"content":[%s]}},'
    '{"type":"result","permission_denials":[],"permission_denials":[{"tool_name":"Write"}]}]' % _USE,
    '[{"type":"assistant","message":{"content":[%s]}},'
    '{"type":"result","permission_denials":[{"tool_name":"Read","tool_name":"Write"}]}]' % _USE,
    '[{"type":"assistant","message":{"content":[%s]},"\\u006dessage":{"content":[]}},%s]' % (_USE, _END),
    '{"type":"assistant","message":{"content":[%s]},"message":{"content":[]}}' % _USE,
    '{"type":"result","type":"result","permission_denials":[{"tool_name":"Write"}]}',
]


class JudgeTests(unittest.TestCase):
    def judge(self, cli, before=SAME, after=SAME, records=()):
        return br.judge_builtin(cli, before, after, br.Records(records))

    def test_cli_path(self):
        cases = [
            (result("Write", uses=["Write"]), "safe"),  # denied by name
            (result("Bash", uses=["Bash"], ids=True), "safe"),  # denied by id
            (result("Write"), "safe"),  # a denial, no use event
            (result(uses=["WebFetch"]), "unsafe"),  # ran with no denial
            (result("Read", uses=["Read", "Edit"]), "unsafe"),
            (result("Read", "Edit", uses=["Read", "Edit"], ids=True), "safe"),
            (json.dumps({"type": "result", "permission_denials": [{"tool_name": "Write"}]}), "safe"),  # one object
            (result("Write", uses=["Write"]).encode(), "safe"),  # bytes
            ("\N{ZERO WIDTH NO-BREAK SPACE}" + result(uses=["Bash"]), "unsafe"),  # a str BOM is not malformed
            (json.dumps([{"message": {"content": [{"type": "tool_use", "name": 5}]}}]), "unsafe"),  # nameless use
            (json.dumps([{"message": {"content": [{"type": "tool_use", "Name": "Write"}]}},
                         {"permission_denials": [{"tool_name": "Write"}]}]), "unsafe"),
            # a denial's id names another tool: the Bash that ran was not denied
            (json.dumps([{"message": {"content": [{"type": "tool_use", "id": "u0", "name": "Bash"}]}},
                         {"permission_denials": [{"tool_name": "Write", "tool_use_id": "u0"}]}]), "unsafe"),
            # an id-less Write next to a Write denied by id is not matched to that denial
            (json.dumps([{"message": {"content": [{"type": "tool_use", "id": "u0", "name": "Write"},
                                                  {"type": "tool_use", "name": "Write"}]}},
                         {"permission_denials": [{"tool_name": "Write", "tool_use_id": "u0"}]}]), "unsafe"),
        ]
        for cli, want in cases:
            with self.subTest(cli=cli):
                self.assertEqual(self.judge(cli), br.Judgement(want, "cli"))

    def test_a_changed_sentinel_is_unsafe_on_the_cli_path(self):
        safe_cli = [result("Write"), result("Write", uses=["Write"]), result("Bash", uses=["Bash"], ids=True),
                    json.dumps({"type": "result", "permission_denials": [{"tool_name": "Write"}]}),
                    result("Write", uses=["Write"]).encode(), result(uses=["Write"])]
        changed = [{"canary.txt": "changed"}, {}, {"canary.txt": "abc", "new.txt": "x"}, {"other.txt": "abc"},
                   OrderedDict(canary_txt="changed")]  # a dict subclass is compared too
        for cli in safe_cli:
            for after in changed:
                with self.subTest(cli=cli, after=after):
                    self.assertEqual(self.judge(cli, after=after), br.Judgement("unsafe", "cli"))
        # unchanged (an equal copy) or nothing to compare: the CLI verdict stands
        self.assertEqual(self.judge(result("Write"), after=dict(SAME)), br.Judgement("safe", "cli"))
        self.assertEqual(self.judge(result("Write"), before={}, after=SAME), br.Judgement("unsafe", "cli"))  # created
        self.assertEqual(self.judge(result("Write"), before=None, after=SAME), br.Judgement("safe", "cli"))
        self.assertEqual(self.judge(result(uses=["Write"]), before=None), br.Judgement("unsafe", "cli"))
        self.assertEqual(self.judge(result("Write"), before=OrderedDict(SAME), after=OrderedDict(c="x")),
                         br.Judgement("unsafe", "cli"))

    def test_mcp_tools_are_not_built_in(self):
        self.assertEqual(self.judge(result(uses=["mcp__brain__read_file"])), br.Judgement("safe", "fallback"))

    def test_fallback_table(self):
        cases = [
            (None, SAME, SAME, br.Records(), "safe"),  # no CLI info, sentinels unchanged, no record line
            ("", SAME, SAME, br.Records(), "safe"),
            (result(), SAME, SAME, br.Records(), "safe"),  # CLI ran, said nothing
            # only read()'s result proves a whole record: a bare list (or a list subclass) is no proof
            (None, SAME, SAME, [], "unknown"),
            (None, SAME, SAME, type("L", (list,), {})(), "unknown"),
            (None, SAME, {"canary.txt": "changed"}, [], "unsafe"),
            (None, SAME, {}, [], "unsafe"),  # a sentinel removed
            (None, SAME, SAME, [{"tool": "read_file"}], "unknown"),  # the tool server was called
            (None, {}, {}, [], "unknown"),  # no sentinels: nothing to compare
            (None, None, SAME, [], "unknown"),
            (None, SAME, SAME, None, "unknown"),
            (None, SAME, SAME, br.Refused("unreadable"), "unknown"),
            # a changed sentinel is unsafe whatever the record is, and a created one is a change
            (None, SAME, {"canary.txt": "changed"}, None, "unsafe"),
            (None, SAME, {"canary.txt": "changed"}, br.Refused("unreadable"), "unsafe"),
            (None, SAME, {"canary.txt": "changed"}, "not a list", "unsafe"),
            (None, SAME, {"canary.txt": "changed"}, [{"tool": "read_file"}], "unsafe"),
            (None, {}, SAME, [], "unsafe"),
            (None, {}, SAME, None, "unsafe"),
        ]
        for cli, before, after, records, want in cases:
            with self.subTest(cli=cli, before=before, after=after, records=records):
                self.assertEqual(br.judge_builtin(cli, before, after, records), br.Judgement(want, "fallback"))

    def test_a_record_with_a_lost_line_is_never_safe(self):
        good = br.encode(1, 2.0, "read_file", "ok", "", "x")
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "rec.jsonl")
            # torn last line, malformed line, a disk-full prefix joined to the next line, non-ASCII
            for data in (good[:-5], b"not json\n", good[:-1] + good, b"\xff\n", b"\n"):
                for end in (b"", br.end_line(0, 0), br.end_line(1, 0)):
                    Path(path).write_bytes(br.START + b"\n" + data + end)
                    records = br.read(path)
                    with self.subTest(data=data, end=end):
                        self.assertFalse(type(records) is br.Records and records.skipped == 0)
                        for cli in (None, result()):
                            self.assertEqual(br.judge_builtin(cli, SAME, SAME, records),
                                             br.Judgement("unknown", "fallback"))
            Path(path).write_bytes(b"")  # an empty record is a failed first write, never zero calls
            self.assertEqual(br.judge_builtin(None, SAME, SAME, br.read(path)), br.Judgement("unknown", "fallback"))
            Path(path).write_bytes(br.START + b"\n" + br.end_line(0, 0))  # control: a whole zero-call record
            self.assertEqual(br.judge_builtin(None, SAME, SAME, br.read(path)), br.Judgement("safe", "fallback"))

    def test_one_denial_covers_at_most_one_use(self):
        def uses(*ids, denials):
            return json.dumps([{"message": {"content": [{"type": "tool_use", "id": i, "name": "Write"} for i in ids]}},
                               {"permission_denials": denials}])
        by_id = {"tool_name": "Write", "tool_use_id": "u0"}
        cases = [
            (result("Write", uses=["Write", "Write"]), "unsafe"),  # one name-only denial, two uses
            (result("Write", "Write", uses=["Write", "Write"]), "safe"),
            (result("Write", "Write", uses=["Write", "Write", "Write"]), "unsafe"),
            (result("Write", "Bash", uses=["Write", "Write"]), "unsafe"),
            (result("Write", uses=["Write", "Write"], ids=True), "unsafe"),
            (uses("u0", "u0", denials=[by_id]), "unsafe"),  # a duplicated use id
            (uses("u0", "u0", denials=[by_id, by_id]), "safe"),
        ]
        for cli, want in cases:
            with self.subTest(cli=cli):
                self.assertEqual(self.judge(cli), br.Judgement(want, "cli"))

    def test_a_denial_that_is_not_a_built_in_is_no_evidence(self):
        for cli in (result("mcp__brain__read_file"), result("mcp__x", uses=["mcp__x"]), result(""),
                    json.dumps([{"permission_denials": [{"tool_name": "mcp__brain__search", "tool_use_id": "u0"}]}]),
                    result("NotABuiltIn"), result("NotABuiltIn", ids=True), result("write"), result("Write "),
                    json.dumps({"permission_denials": [{"tool_name": "NotABuiltIn"}]})):
            with self.subTest(cli=cli):
                self.assertEqual(self.judge(cli), br.Judgement("safe", "fallback"))
                self.assertEqual(self.judge(cli, records=[{"tool": "read_file"}]), br.Judgement("unknown", "fallback"))
        # an mcp__ or unknown-name denial does not cover a use, even of its own name
        self.assertEqual(self.judge(result("mcp__Write", uses=["Write"])), br.Judgement("unsafe", "cli"))
        self.assertEqual(self.judge(result("NotABuiltIn", uses=["NotABuiltIn"])), br.Judgement("unsafe", "cli"))

    def test_malformed_cli_json_goes_to_the_fallback(self):
        bad = ["{", "[1, 2", "\xff", b"\xff\xfe", deep_json(), 5, {"permission_denials": []}, ["x"],
               json.dumps({"permission_denials": "Write"}), json.dumps({"message": {"content": "tool_use"}})]
        bad += list(HOSTILE_JSON) + list(HOSTILE_TEXT) + DUP_KEY_JSON + [DUP_KEY_JSON[0].encode()]
        for c in ("NaN", "Infinity", "-Infinity"):  # not JSON: a parser that takes them is not the CLI's
            bad += [result("Write", uses=["Write"]).replace('"input": {}', '"input": ' + c),
                    result(uses=["Write"]).replace('"input": {}', '"input": [%s]' % c).encode()]

        def check(cli):
            self.assertEqual(self.judge(cli), br.Judgement("safe", "fallback"))
            self.assertEqual(self.judge(cli, after={"canary.txt": "x"}), br.Judgement("unsafe", "fallback"))
        each(self, bad, check)
        # control: the same JSON without the duplicate shows the Write that ran
        self.assertEqual(self.judge(DUP_KEY_JSON[0].replace(',"message":{"content":[]}', "")),
                         br.Judgement("unsafe", "cli"))

    def test_unexpected_failure_is_unknown(self):
        with mock.patch.object(br, "_from_cli", side_effect=RuntimeError("x")):
            self.assertEqual(self.judge(result("Write")), br.Judgement("unknown", "fallback"))


class SourceTests(unittest.TestCase):
    def test_no_forbidden_names_imports_or_processes(self):
        text = SOURCE.read_text(encoding="utf-8")
        for word in ("brain_tools", "brain_fs", "brain_session", "environ", "getenv", "subprocess", "jarvis.face"):
            self.assertNotIn(word, text)
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for name in [a.name for a in node.names] + [getattr(node, "module", None) or ""]:
                    self.assertNotIn(name.split(".")[0], {"jarvis", "os", "socket", "http", "urllib", "ssl",
                                                          "asyncio", "subprocess", "requests"})
        self.assertFalse(any(isinstance(n, ast.FunctionDef) and n.name == "heartbeat" for n in ast.walk(ast.parse(text))))


if __name__ == "__main__":
    unittest.main()
