"""BRAINUSAGE1: the per-ask usage line (jarvis/brain_usage.py) and its report (scripts/brain_usage_report.py).

No real CLI, model or network: asks go through the fake Popen of tests.test_brain_runtime. Every file lives in a
TEMP folder; the clock is injected.
"""
import contextlib
import io
import itertools
import json
import os
import re
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from jarvis import brain_usage as bu
from scripts import brain_usage_report as report
from tests import adversarial
from tests import test_brain_runtime as rt

NOW = 1_700_000_000.75  # 2023-11-14T22:13:20Z
LINES = re.compile(rb'(\{"t":-?\d+,"in":-?\d+,"out":-?\d+,"cache_w":-?\d+,"cache_r":-?\d+,'
                   rb'"packet_chars":-?\d+,"spawn_ms":-?\d+,"init_ms":-?\d+,"tool_ms":-?\d+,'
                   rb'"first_out_ms":-?\d+,"total_ms":-?\d+,"ok":(?:true|false),"rc":-?\d+,'
                   rb'"sub":"(?:success|error_max_turns|error_max_budget_usd|error_during_execution|other|none)",'
                   rb'"turns":-?\d+,"err":"(?:false|true|other|none)","gap_s":(?:null|\d+),"warm":(?:true|false)\}\n)+')
# BRAINDIAG1: rt.result_line has no subtype and no num_turns; is_error is False and the fake exit code 0.
DIAG_OK = {"rc": 0, "sub": "none", "turns": -1, "err": "false"}
# BRAINWARM1: the fake proc has no stdout, so no event is timed; the scripted clock gives start and end only.
TIMED = {"spawn_ms": 500, "init_ms": -1, "tool_ms": -1, "first_out_ms": -1, "total_ms": 1000}
USAGE = {"input_tokens": 12, "output_tokens": 34, "cache_creation_input_tokens": 56, "cache_read_input_tokens": 78}
NONE = {"in": -1, "out": -1, "cache_w": -1, "cache_r": -1}


def fixed_clock():
    return mock.patch.object(bu, "time", SimpleNamespace(time=lambda: NOW))


def read_lines(path):
    data = Path(path).read_bytes()
    assert LINES.fullmatch(data), data[:200]
    return [json.loads(raw) for raw in data.splitlines()]


# The exact bytes the CLI gets for rt.PACKET under rt.Base's fixed clock.
WIRE = ('{"type": "user", "message": {"role": "user", "content": "[Yerel saat: 16.12.2026 17:20 Çarşamba UTC+03:00]\\n'
        'PACKET-SENTINEL-çay \u2028 soru"}}\n').encode("utf-8")


class AskLineTest(rt.Base):
    """The line written by a real build_port ask against the fake CLI."""

    def setUp(self):
        super().setUp()
        clock = fixed_clock()
        clock.start()
        self.addCleanup(clock.stop)
        ticks = itertools.count(0, 0.5)  # each ask reads the clock 3 times: start, Popen returned, end
        timing = mock.patch("jarvis.brain_runtime._clock", lambda: next(ticks))
        timing.start()
        self.addCleanup(timing.stop)
        self.usage = self.home / "talk" / "state" / "brain_usage.jsonl"

    def ask(self, outcome=None):
        if outcome is not None:
            self.outcome = outcome
        return self.port().ask(rt.PACKET)

    def packet_chars(self):  # the bare packet, without the wire's time line
        self.assertEqual(self.calls[-1][1]["input"], WIRE)
        return len(rt.PACKET)

    def test_line_is_not_in_the_usage_numbers(self):
        self.ask()
        with mock.patch.object(rt.br, "_now", side_effect=OSError):
            self.ask()
        self.assertEqual(self.calls[0][1]["input"], WIRE)
        self.assertNotEqual(self.calls[1][1]["input"], WIRE)
        self.assertEqual([row["packet_chars"] for row in read_lines(self.usage)], [len(rt.PACKET)] * 2)

    def test_usage_ints_written_exactly(self):
        reply = self.ask((0, b'{"type":"system"}\n' + rt.result_line(usage=USAGE) + b"\n"))
        self.assertEqual(reply.text, "cevap")
        self.assertEqual(read_lines(self.usage), [{"t": 1_700_000_000, "in": 12, "out": 34, "cache_w": 56,
                                                   "cache_r": 78, "packet_chars": self.packet_chars(), **TIMED,
                                                   "ok": True, **DIAG_OK, "gap_s": None, "warm": False}])

    def test_usage_absent_gives_minus_one_and_same_reply(self):
        reply = self.ask()
        self.assertEqual(reply.text, "cevap")
        self.assertEqual(read_lines(self.usage), [{"t": 1_700_000_000, **NONE,
                                                   "packet_chars": self.packet_chars(), **TIMED, "ok": True,
                                                   **DIAG_OK, "gap_s": None, "warm": False}])

    def test_hostile_usage_values_give_minus_one(self):
        def check(value):
            reply = self.ask((0, rt.result_line(usage={k: value for k in USAGE})))
            self.assertEqual(reply.text, "cevap")
            self.assertEqual({k: read_lines(self.usage)[-1][k] for k in NONE}, NONE)
        adversarial.each(self, adversarial.HOSTILE_NUMBERS + (-5, 2**63), check)
        self.ask((0, rt.result_line(usage="12")))
        self.assertEqual({k: read_lines(self.usage)[-1][k] for k in NONE}, NONE)

    def test_write_oserror_still_returns_the_reply(self):
        with mock.patch("jarvis.brain_usage.open", side_effect=OSError("disk full"), create=True):
            reply = self.ask((0, rt.result_line(usage=USAGE)))
        self.assertEqual(reply.text, "cevap")
        self.assertFalse(self.usage.exists())

    def test_canary_line_holds_no_text(self):
        def check(text):
            self.ask((0, rt.result_line("REPLY-SENTINEL " + text, usage=USAGE, model="MODEL-SENTINEL")))
            data = self.usage.read_bytes()
            self.assertTrue(LINES.fullmatch(data))
            for sentinel in (b"PACKET-SENTINEL", b"REPLY-SENTINEL", b"MODEL-SENTINEL", b"sess-1", b"tok-SENTINEL",
                             rt.STDERR, str(self.home).encode("utf-8"), b"\\u"):
                self.assertNotIn(sentinel, data)
        # Lone surrogates cannot reach a real CLI stdout (bytes); every other hostile text is used.
        adversarial.each(self, [t for t in adversarial.HOSTILE_TEXT
                                if not any(0xD800 <= ord(c) <= 0xDFFF for c in t)], check)

    def test_failed_exit_writes_ok_false(self):
        self.ask((2, rt.result_line(usage=USAGE)))
        row = read_lines(self.usage)[-1]
        self.assertEqual((row["in"], row["out"], row["ok"]), (12, 34, False))

    def test_timeout_and_cancel_write_minus_one_ok_false(self):
        self.ask(subprocess.TimeoutExpired(["claude"], 5))
        port = self.port()
        self.during = lambda: port._runner.cancel()
        self.outcome = (0, rt.result_line(usage=USAGE))
        port.ask(rt.PACKET)
        rows = read_lines(self.usage)
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual(({k: row[k] for k in NONE}, row["ok"]), (NONE, False))

    def test_argv_and_stdin_same_with_or_without_the_line(self):
        with mock.patch.object(bu, "save", return_value=False):
            self.ask((0, rt.result_line(usage=USAGE)))
        self.ask()
        (argv_a, kw_a), (argv_b, kw_b) = self.calls
        record = re.compile(r"[0-9a-f]{32}\.jsonl")  # each ask gets a fresh record name
        self.assertEqual((record.sub("R", str(argv_a)), kw_a["input"]), (record.sub("R", str(argv_b)), kw_b["input"]))
        self.assertEqual(kw_a["input"], WIRE)
        self.assertEqual(len(read_lines(self.usage)), 1)


class DiagLineTest(rt.Base):
    """BRAINDIAG1: rc, sub, turns and err on the line of a real build_port ask against the fake CLI."""

    def setUp(self):
        super().setUp()
        clock = fixed_clock()
        clock.start()
        self.addCleanup(clock.stop)
        self.usage = self.home / "talk" / "state" / "brain_usage.jsonl"

    def diag(self, code=0, out=None, **over):
        self.outcome = (code, rt.result_line(**over) if out is None else out)
        reply = self.port().ask(rt.PACKET)
        row = read_lines(self.usage)[-1]
        return reply, {k: row[k] for k in (*bu.DIAG_KEYS, "ok")}

    def assert_sub(self, value, word):
        self.assertEqual(self.diag(subtype=value)[1]["sub"], word)

    def test_usage_line_has_rc_sub_turns_err(self):
        self.assertEqual(bu.KEYS[-7:], ("ok", "rc", "sub", "turns", "err", "gap_s", "warm"))
        reply, row = self.diag(subtype="success", num_turns=3)
        self.assertEqual(reply.text, "cevap")
        self.assertEqual(row, {"rc": 0, "sub": "success", "turns": 3, "err": "false", "ok": True})
        self.assertEqual(list(read_lines(self.usage)[-1]), list(bu.KEYS))
        self.assertEqual(self.diag(code=2, subtype="error_during_execution", num_turns=7, is_error=True)[1],
                         {"rc": 2, "sub": "error_during_execution", "turns": 7, "err": "true", "ok": False})

    def test_rc_is_minus_one_on_timeout_and_cancel(self):
        self.outcome = subprocess.TimeoutExpired(["claude"], 5)
        self.port().ask(rt.PACKET)
        port = self.port()
        self.during = lambda: port._runner.cancel()
        self.outcome = (0, rt.result_line(subtype="success", num_turns=2))
        port.ask(rt.PACKET)
        for row in read_lines(self.usage):
            self.assertEqual({k: row[k] for k in (*bu.DIAG_KEYS, "ok")}, {**dict(zip(bu.DIAG_KEYS, bu.NO_DIAG)),
                                                                          "ok": False})

    def test_sub_success(self):
        self.assert_sub("success", "success")

    def test_sub_error_max_turns(self):
        self.assert_sub("error_max_turns", "error_max_turns")

    def test_sub_error_max_budget_usd(self):
        self.assert_sub("error_max_budget_usd", "error_max_budget_usd")

    def test_sub_error_during_execution(self):
        self.assert_sub("error_during_execution", "error_during_execution")

    def test_sub_other(self):
        for value in ("init", "SUCCESS", "success ", "", "MARKER-SUB", 5, True, ["success"], {"a": 1}):
            with self.subTest(value=value):
                self.assert_sub(value, "other")

    def test_sub_none(self):
        self.assertEqual(self.diag()[1]["sub"], "none")  # result_line has no subtype
        self.assert_sub(None, "none")
        self.assertEqual(self.diag(out=b'{"type":"system","subtype":"success"}\n')[1]["sub"], "none")  # no result
        self.assertEqual(self.diag(out=b"\xff" + rt.result_line(subtype="success"))[1]["sub"], "none")

    def test_err_values_false_true_other_none(self):
        self.assertEqual(self.diag(is_error=False)[1]["err"], "false")
        self.assertEqual(self.diag(is_error=True)[1]["err"], "true")
        for value in (0, 1, "false", "true", None, [], {}):
            with self.subTest(value=value):
                self.assertEqual(self.diag(is_error=value)[1]["err"], "other")
        self.assertEqual(self.diag(out=b'{"type":"result","result":"cevap"}')[1]["err"], "none")
        self.assertEqual(self.diag(out=b'{"type":"system"}')[1]["err"], "none")

    def test_turns_non_int_or_out_of_range_is_minus_one(self):
        def check(value):
            self.assertEqual(self.diag(num_turns=value)[1]["turns"], -1)
        adversarial.each(self, adversarial.HOSTILE_NUMBERS + (-2, 10_001, 2**63, "3", 3.0), check)
        self.assertEqual([self.diag(num_turns=n)[1]["turns"] for n in (0, 10_000)], [0, 10_000])

    def test_no_cli_text_reaches_disk(self):
        _, row = self.diag(code=1, text="MARKER-RESULT", subtype="MARKER-SUB", is_error="MARKER-ERR",
                           num_turns="MARKER-TURNS", model="MARKER-MODEL")
        self.assertEqual(row, {"rc": 1, "sub": "other", "turns": -1, "err": "other", "ok": False})
        self.assertTrue(bu.save(self.home, (1, 1, 1, 1), 1, False, clock=lambda: NOW,
                                diag=(1.5, "MARKER-SUB", "7", "MARKER-ERR")))
        self.assertTrue(bu.save(self.home, (1, 1, 1, 1), 1, False, clock=lambda: NOW, diag="MARKER-TUPLE"))
        rows = read_lines(self.usage)
        self.assertEqual([{k: r[k] for k in bu.DIAG_KEYS} for r in rows[-2:]], [dict(zip(bu.DIAG_KEYS, bu.NO_DIAG))] * 2)
        self.assertNotIn(b"MARKER", self.usage.read_bytes())

    def test_ok_rule_unchanged(self):
        out = rt.result_line(is_error=True, subtype="success", num_turns=1)
        reply, row = self.diag(out=out)
        self.assertNotEqual(getattr(reply, "text", None), "cevap")
        self.assertEqual(row, {"rc": 0, "sub": "success", "turns": 1, "err": "true", "ok": False})
        self.assertIsNone(rt.br._result(out, len(out)))
        self.assertEqual(self.diag(code=2)[1], {"rc": 2, "sub": "none", "turns": -1, "err": "false", "ok": False})
        self.assertEqual(self.diag(code=0)[0].text, "cevap")


class WriterTest(unittest.TestCase):
    """bu.save on its own, in a TEMP service root."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.path = self.root.joinpath(*bu.PATH)

    def write(self, counts=(1, 2, 3, 4), chars=9, ok=True):
        return bu.save(self.root, counts, chars, ok, clock=lambda: NOW)

    def test_hostile_inputs_never_raise_and_stay_ints(self):
        def check(value):
            self.assertTrue(bu.save(self.root, (value,) * 4, value, value, clock=lambda: value))
            row = read_lines(self.path)[-1]
            self.assertIn(row["t"], (-1, 0))  # -0.0 is a zero clock, everything else is refused
            self.assertEqual({k: row[k] for k in (*NONE, "packet_chars", "ok")},
                             {**NONE, "packet_chars": -1, "ok": value is True})
        adversarial.each(self, adversarial.HOSTILE_NUMBERS, check)
        self.assertTrue(bu.save(self.root, "not a tuple", 3, True, clock=lambda: NOW))
        self.assertEqual({k: read_lines(self.path)[-1][k] for k in NONE}, NONE)

    def test_below_cap_appends_without_trim(self):
        self.write()
        self.write()
        self.assertEqual(len(read_lines(self.path)), 2)

    def test_cap_keeps_newest_half_and_drops_torn_line(self):
        self.write()
        body = b"".join(bu.line((i, 0, 0, 0), 1, True, NOW) for i in range(1000))
        os.truncate(self.path, bu.CAP_BYTES - len(body))  # sparse-style zero fill up to the cap
        with open(self.path, "ab") as f:
            f.write(body)
        self.assertGreaterEqual(self.path.stat().st_size, bu.CAP_BYTES)
        self.assertTrue(self.write(counts=(7, 7, 7, 7)))
        data = self.path.read_bytes()
        self.assertLessEqual(len(data), bu.KEEP_BYTES + 200)
        rows = read_lines(self.path)
        self.assertEqual([r["in"] for r in rows], list(range(1, 1000)) + [7])  # line 0 shared the torn zero run
        self.assertFalse(self.path.with_name(self.path.name + ".part").exists())

    def test_cap_tail_without_newline_starts_empty(self):
        self.write()
        os.truncate(self.path, bu.CAP_BYTES + 10)
        self.assertTrue(self.write(counts=(5, 5, 5, 5)))
        self.assertEqual([r["in"] for r in read_lines(self.path)], [5])

    def test_non_regular_usage_or_part_is_refused(self):
        self.path.mkdir(parents=True)
        self.assertFalse(self.write())
        self.path.rmdir()
        self.write()
        os.truncate(self.path, bu.CAP_BYTES)
        self.path.with_name(self.path.name + ".part").mkdir()
        self.assertFalse(self.write())
        self.assertEqual(self.path.stat().st_size, bu.CAP_BYTES)  # untouched

    def test_link_usage_file_is_refused(self):
        target = self.root / "elsewhere.jsonl"
        target.write_bytes(b"")
        self.path.parent.mkdir(parents=True)
        try:
            os.symlink(target, self.path)
        except OSError as e:
            self.skipTest(f"symlink not permitted here: {type(e).__name__}")
        self.assertFalse(self.write())
        self.assertEqual(target.read_bytes(), b"")
        self.path.unlink()  # now a capped real file with a linked .part: the trim must not write through the link
        self.path.write_bytes(b"x\n" * (bu.CAP_BYTES // 2))
        os.symlink(target, self.path.with_name(self.path.name + ".part"))
        self.assertFalse(self.write())
        self.assertEqual(target.read_bytes(), b"")

    def test_concurrent_appends_across_a_trim_keep_every_line(self):
        """GERÇEK KURULUMLAR race: 8 threads write while the first write trims a capped file."""
        self.write()
        os.truncate(self.path, bu.CAP_BYTES)
        start = threading.Barrier(8)

        def worker(n):
            start.wait()
            for i in range(25):
                bu.save(self.root, (n, i, 0, 0), 1, True, clock=lambda: NOW)
        threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        rows = read_lines(self.path)
        self.assertEqual(sorted((r["in"], r["out"]) for r in rows), [(n, i) for n in range(8) for i in range(25)])


class ReportTest(unittest.TestCase):
    """scripts/brain_usage_report.py on TEMP files."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name).resolve() / "brain_usage.jsonl"

    def put(self, rows):
        self.path.write_bytes(b"".join(json.dumps(r, separators=(",", ":")).encode() + b"\n" for r in rows))

    def run_main(self):
        err = io.StringIO()
        with adversarial.narrow_stdout() as out, contextlib.redirect_stderr(err):
            code = report.main([str(self.path)])
            out.flush()
            text = out.buffer.getvalue().decode("cp1252")
        return code, text, err.getvalue()

    def row(self, t=1_700_000_000, i=0, o=0, w=0, r=0, ok=True):
        return {"t": t, "in": i, "out": o, "cache_w": w, "cache_r": r, "packet_chars": 5, "ok": ok}

    def test_medians_p90_share_and_weight(self):
        self.put([self.row(i=100, o=10), self.row(i=200, o=20), self.row(i=300, o=30, ok=False),
                  self.row(i=400, o=40), self.row(i=1000, o=50, r=1000), self.row(t=-1, i=-1, o=-1, w=-1, r=-1)])
        code, text, err = self.run_main()
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(text.splitlines(), [
            "2023-11-14 asks=5 ok=4 in_median=300 in_p90=1000 cache_r_share=0.333 out_median=30 weight_median=450",
            "2023-11-14 failed sub_none=1 err_none=1",  # BRAINDIAG1: an old line's codes read as unknown
            "unknown asks=1 ok=1 in_median=- in_p90=- cache_r_share=- out_median=- weight_median=-",
            report.FORMULA])

    def assert_refused(self, why):
        code, text, err = self.run_main()
        self.assertEqual((code, text), (1, ""))
        self.assertIn(why, err)

    def test_non_int_fields_are_refused(self):
        def check(value):
            self.put([self.row(), {**self.row(), "in": value}])
            self.assert_refused("line 2")
        adversarial.each(self, adversarial.HOSTILE_NUMBERS + (-2, 1.0), check)
        self.put([{**self.row(), "ok": 1}])
        self.assert_refused("line 1")
        self.put([{**self.row(), "text": "x"}])
        self.assert_refused("keys")

    def test_far_future_t_is_refused_with_its_line(self):
        # CLREV-BRAINUSAGE1R F1: fromtimestamp raised OSError/OverflowError past the platform limit (Windows ~year 3000)
        self.put([self.row(t=report.MAX_T), self.row(t=32_535_215_999 + 1)])  # last second of 9999; first of 3001
        code, text, err = self.run_main()
        self.assertEqual((code, err), (0, ""))
        self.assertEqual([x.split()[0] for x in text.splitlines()[:-1]], ["3001-01-01", "9999-12-31"])
        for t in (report.MAX_T + 1, 2**63 - 1):
            self.put([self.row(), self.row(t=t)])
            self.assert_refused("line 2: t is after 9999-12-31")

    def test_oversized_non_ascii_missing_and_folder_are_refused(self):
        self.put([self.row()])
        os.truncate(self.path, report.MAX_BYTES + 1)
        self.assert_refused("file is")  # refused by the stat, before any read
        real = os.lstat(self.path)  # a stat that lies (the file grew after it): the bounded read still refuses
        with mock.patch.object(report, "os", SimpleNamespace(lstat=lambda p: SimpleNamespace(st_mode=real.st_mode, st_size=10))):
            self.assert_refused("grew")
        self.path.write_bytes('{"t":"ç"}\n'.encode("utf-8"))
        self.assert_refused("ASCII")
        self.path.unlink()
        self.assert_refused("cannot stat")
        self.path.mkdir()
        self.assert_refused("not a regular file")

    def test_link_is_refused(self):
        target = self.path.with_name("target.jsonl")
        target.write_bytes(json.dumps(self.row()).encode() + b"\n")
        try:
            os.symlink(target, self.path)
        except OSError as e:
            self.skipTest(f"symlink not permitted here: {type(e).__name__}")
        self.assert_refused("link")

    def test_wrong_argument_count(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(report.main([]), 2)

    def test_report_reads_old_and_new_shapes(self):
        """BRAINDIAG1 D3: 7-key, 12-key and 16-key lines read; failed asks counted per sub and err."""
        def warm(ok):
            old = self.row(ok=ok)
            return {**{k: old[k] for k in report.OLD_KEYS[:-1]}, **dict.fromkeys(report.TIMING_KEYS, -1), "ok": ok}

        def new(ok, rc, sub, turns, err):
            return {**warm(ok), "rc": rc, "sub": sub, "turns": turns, "err": err}

        self.put([self.row(ok=False), warm(False), new(False, 1, "error_max_turns", 10_000, "true"),
                  new(False, -(2**63), "other", -1, "other"), new(True, 0, "success", 3, "false"), self.row()])
        code, text, err = self.run_main()
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(text.splitlines()[0].split(" in_median")[0], "2023-11-14 asks=6 ok=2")
        self.assertEqual(text.splitlines()[1], "2023-11-14 failed sub_error_max_turns=1 sub_other=1 sub_none=2"
                                               " err_true=1 err_other=1 err_none=2")
        self.assertEqual(len(text.splitlines()), 3)  # no split line: every timing is -1
        for bad in ({"rc": 2**63}, {"rc": 1.0}, {"rc": True}, {"sub": "MARKER"}, {"sub": 0}, {"turns": 10_001},
                    {"turns": -2}, {"turns": "3"}, {"err": "False"}, {"err": False}):
            with self.subTest(bad=bad):
                self.put([new(True, 0, "success", 3, "false"), {**new(False, 0, "none", -1, "none"), **bad}])
                self.assert_refused("line 2: rc, sub, turns or err")
        self.put([{**new(True, 0, "success", 3, "false"), "extra": 1}])
        self.assert_refused("line 1: keys are not exactly")


def diag_row(gap, i, r=0):
    """A full WARMTTL1 line in KEYS order: t, in, cache_r and gap_s vary, the rest is a plain ok ask."""
    return dict(zip(report.KEYS, (1_700_000_000, i, 0, 0, r, 5, -1, -1, -1, -1, -1, True, 0, "success", 1, "false",
                                  gap, False)))


class GapTest(unittest.TestCase):
    """WARMTTL1: gap_s and warm on the line, old lines read as null, and the report's gap buckets."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.usage = self.root.joinpath(*bu.PATH)
        self.path = self.root / "report.jsonl"

    put = ReportTest.put
    run_main = ReportTest.run_main
    assert_refused = ReportTest.assert_refused

    def save(self, now, total_ms, **kw):
        """The line one save appends, with the clock injected and total_ms as the only known timing."""
        size = self.usage.stat().st_size if self.usage.exists() else 0
        self.assertTrue(bu.save(self.root, (1, 2, 3, 4), 9, True, clock=lambda: now,
                                timings=(-1, -1, -1, -1, total_ms), **kw))
        data = self.usage.read_bytes()[size:]
        self.assertTrue(LINES.fullmatch(data), data)
        return json.loads(data)

    def test_neg_no_text_in_record(self):
        self.usage.parent.mkdir(parents=True)
        for prev in (b'{"t":"MARKER-T"}\n', b'{"t":1.5,"x":"MARKER"}\n', b'["MARKER"]\n', b'MARKER\n',
                     b'{"t":"\xc3\xa7"}\n', b'{"t":5}', b'{"t":-5}\n', b'{"t":true}\n', b'\n'):
            with self.subTest(prev=prev):
                self.usage.write_bytes(prev)
                row = self.save(1000, 0, warm="MARKER-WARM")
                self.assertEqual(tuple(row), bu.KEYS)
                self.assertEqual((row["gap_s"], row["warm"]), (None, False))
                self.assertNotIn(b"MARKER", self.usage.read_bytes()[len(prev):])
        for gap in ("MARKER", -1, 1.0, True, 2**63, None):
            with self.subTest(gap=gap):
                data = bu.line((1, 1, 1, 1), 1, True, NOW, gap_s=gap, warm="MARKER")
                self.assertTrue(LINES.fullmatch(data))
                self.assertEqual(json.loads(data)["gap_s"], None)
        self.assertEqual(json.loads(bu.line((1, 1, 1, 1), 1, True, NOW, gap_s=0, warm=True))["warm"], True)

    def test_neg_old_rows_without_gap_read(self):
        old = dict(zip(report.OLD_KEYS, (1000, 1, 1, 0, 0, 5, True)))
        warm = dict(zip(report.WARM_KEYS, (1000, 1, 1, 0, 0, 5, -1, -1, -1, -1, -1, True)))
        diag = {**warm, "rc": 0, "sub": "success", "turns": 1, "err": "false"}
        self.put([old, warm, diag])
        rows, why = report.load(self.path)
        self.assertIsNone(why)
        self.assertEqual([(r["gap_s"], r["warm"]) for r in rows], [(None, None)] * 3)
        self.assertEqual(report.by_gap(rows), [])  # no gap at all: no bucket lines
        self.usage.parent.mkdir(parents=True)
        self.usage.write_bytes(json.dumps(diag, separators=(",", ":")).encode() + b"\n")  # a BRAINDIAG1 line
        self.assertEqual(self.save(1100.5, 500)["gap_s"], 100)  # start 1100.0, previous end 1000
        for bad in ({"gap_s": -1}, {"gap_s": 1.0}, {"gap_s": True}, {"gap_s": "3"}, {"gap_s": 2**63},
                    {"warm": 0}, {"warm": 1}, {"warm": "false"}):
            with self.subTest(bad=bad):
                self.put([{**diag, "gap_s": 5, "warm": False}, {**diag, "gap_s": None, "warm": None, **bad}])
                self.assert_refused("line 2: gap_s")

    def test_gap_first_turn_null(self):
        first = self.save(1000.0, 2000)
        self.assertEqual((first["t"], first["gap_s"], first["warm"]), (1000, None, False))
        self.assertEqual(self.save(1100.5, 4000)["gap_s"], 96)  # start 1096.5, previous end 1000
        self.assertIsNone(self.save(1200, -1)["gap_s"])  # total_ms unknown: no start, no gap
        self.assertIsNone(self.save(1150, 0)["gap_s"])  # before the previous end (1200): negative, null
        self.assertEqual(self.save(1150, 0)["gap_s"], 0)
        self.assertTrue(bu.save(self.root, (1, 1, 1, 1), 1, True, clock=lambda: 1200, timings="x"))
        self.assertEqual([r["gap_s"] for r in read_lines(self.usage)], [None, 96, None, None, 0, None])

    def test_report_buckets(self):
        self.put([diag_row(0, 100, 900), diag_row(59, 100, 900), diag_row(60, 1000), diag_row(179, 1000),
                  diag_row(180, 500, 500), diag_row(299, 500, 500), diag_row(600, -1), diag_row(1799, 300),
                  diag_row(1800, 200), diag_row(None, 400)])
        code, text, err = self.run_main()
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(text.splitlines()[1:], [
            "gap <60s asks=2 cache_r_share=0.9 weight_median=190",
            "gap 1-3min asks=2 cache_r_share=0 weight_median=1000",
            "gap 3-5min asks=2 cache_r_share=0.5 weight_median=550",
            "gap 5-10min asks=0 cache_r_share=- weight_median=-",
            "gap 10-30min asks=2 cache_r_share=0 weight_median=300",
            "gap >30min asks=1 cache_r_share=0 weight_median=200",
            "gap none asks=1 cache_r_share=0 weight_median=400",
            report.FORMULA])


if __name__ == "__main__":
    unittest.main()
