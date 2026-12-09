"""BRAINWARM1: the cold-start split timings in the per-ask usage line and the report's split line.

No real CLI, model or network: asks go through the fake Popen of tests.test_brain_runtime, with a stdout the
runtime's tap reads line by line. The timing clock is a scripted list; no assert depends on real time.
"""
import io
import json
import sys
import unittest
from unittest import mock

from jarvis import brain_runtime as br
from jarvis import brain_session as bs
from scripts import brain_usage_report as report
from tests import adversarial
from tests import test_brain_runtime as rt
from tests.test_brain_usage import fixed_clock, read_lines

T0 = 100.0
INIT = {"type": "system", "subtype": "init", "mcp_servers": [{"name": bs.TOOL_SERVER_NAME, "status": "connected"}]}
ASSISTANT = {"type": "assistant", "message": {"content": []}}


def jsonl(*events):
    return b"".join((e if type(e) is bytes else json.dumps(e).encode("ascii")) + b"\n" for e in events)


def scripted(*times):
    ticks = iter(times)
    return mock.patch.object(br, "_clock", lambda: next(ticks))


class TimingsTest(unittest.TestCase):
    """The pure split: ms from just before Popen; anything not seen is -1."""

    def timings(self, out, arrivals, spawned=100.05, ended=101.5, limit=10**6):
        return br._timings(out, list(arrivals), T0, spawned, ended, limit)

    def test_scripted_events_give_exact_ints(self):
        out = jsonl({"type": "system", "subtype": "other"}, INIT, ASSISTANT, ASSISTANT, rt.result_line())
        self.assertEqual(self.timings(out, (100.2, 100.4, 101.3, 101.35, 101.4)), (50, 400, 400, 1300, 1500))

    def test_missing_events_give_minus_one(self):
        self.assertEqual(self.timings(jsonl(rt.result_line()), (100.4,)), (50, -1, -1, -1, 1500))
        self.assertEqual(self.timings(b"", ()), (50, -1, -1, -1, 1500))

    def test_tool_server_not_connected_gives_tool_minus_one(self):
        for servers in ([], [{"name": bs.TOOL_SERVER_NAME, "status": "failed"}],
                        [{"name": "other", "status": "connected"}], "connected", None, [bs.TOOL_SERVER_NAME]):
            with self.subTest(servers=servers):
                out = jsonl({**INIT, "mcp_servers": servers}, ASSISTANT)
                self.assertEqual(self.timings(out, (100.4, 101.3)), (50, 400, -1, 1300, 1500))

    def test_not_done_keeps_only_spawn_and_total(self):  # cancel or timeout: the stdout is never read
        self.assertEqual(self.timings(None, (100.4, 101.3)), (50, -1, -1, -1, 1500))

    def test_over_limit_or_not_bytes_is_not_read(self):
        out = jsonl(INIT, ASSISTANT)
        self.assertEqual(self.timings(out, (100.4, 101.3), limit=len(out) - 1), (50, -1, -1, -1, 1500))
        self.assertEqual(self.timings(out.decode("ascii"), (100.4, 101.3)), (50, -1, -1, -1, 1500))

    def test_line_without_arrival_is_not_seen(self):  # past TIMED_LINES the tap keeps no time
        self.assertEqual(self.timings(jsonl(INIT, ASSISTANT), (100.4,)), (50, 400, 400, -1, 1500))

    def test_hostile_times_give_minus_one(self):
        def check(value):
            self.assertEqual(self.timings(jsonl(INIT, ASSISTANT), (value, 101.3), spawned=value, ended=value),
                             (-1, -1, -1, 1300, -1))
        adversarial.each(self, adversarial.HOSTILE_NUMBERS + (99.0, "100.4", [100.4]), check)

    def test_hostile_lines_are_skipped(self):
        def check(text):
            out = jsonl(text.encode("utf-8", "surrogatepass"), INIT, ASSISTANT)
            early = (100.1,) * (out.count(b"\n") - 2)  # one time per line, as the tap keeps them (CRLF adds one)
            self.assertEqual(self.timings(out, early + (100.4, 101.3)), (50, 400, 400, 1300, 1500))
        adversarial.each(self, adversarial.HOSTILE_JSON + adversarial.HOSTILE_TEXT + (adversarial.deep_json(),
                         '{"type": "system", "subtype": "init"', "[]"), check)


class TapTest(unittest.TestCase):
    def test_same_bytes_and_one_time_per_line(self):
        data = jsonl(INIT, ASSISTANT) + b"tail without newline"
        arrivals = []
        with scripted(1.0, 2.0, 3.0):
            tap = br._Tap(io.BytesIO(data), arrivals)
            self.assertEqual(tap.read(), data)
        self.assertEqual(arrivals, [1.0, 2.0, 3.0])
        tap.close()  # the pipe's own close, as communicate calls it
        self.assertTrue(tap.closed)

    def test_arrivals_are_capped(self):
        arrivals = []
        with mock.patch.object(br, "_clock", lambda: 0.0):
            br._Tap(io.BytesIO(b"x\n" * (br.TIMED_LINES + 5)), arrivals).read()
        self.assertEqual(len(arrivals), br.TIMED_LINES)


class TappedProc(rt.FakeProc):
    """A FakeProc whose first communicate reads its stdout the way Windows' reader thread does."""

    def __init__(self, test, args, kwargs, data):
        super().__init__(test, args, kwargs)
        self.stdout = io.BytesIO(data)

    def communicate(self, input=None, timeout=None):
        self.talks += 1
        if self.talks > 1:
            self.returncode = 0 if self.returncode is None else self.returncode
            return b"", b""
        self.test.calls.append((self.args, {**self.kwargs, "input": input, "timeout": timeout}))
        if self.test.during is not None:
            self.test.during()
        out = self.stdout.read()
        self.returncode = 0
        return out, b""


@unittest.skipUnless(sys.platform == "win32", "the tap is installed only where communicate reads stdout.read()")
class AskTimingTest(rt.Base):
    """A real ask through build_port: the usage line carries the split, read from the tapped stdout."""

    def setUp(self):
        super().setUp()
        clock = fixed_clock()
        clock.start()
        self.addCleanup(clock.stop)
        self.usage = self.home / "talk" / "state" / "brain_usage.jsonl"
        self.data = jsonl(INIT, ASSISTANT, rt.result_line())

    def fake_popen(self, argv, **kwargs):
        if str(argv[0]).lower().endswith("taskkill.exe"):
            return super().fake_popen(argv, **kwargs)
        proc = TappedProc(self, argv, kwargs, self.data)
        self.procs.append(proc)
        return proc

    def split(self):
        return {k: read_lines(self.usage)[-1][k] for k in br.brain_usage.TIMING_KEYS}

    def test_fake_runner_gives_exact_ints(self):
        with scripted(T0, 100.05, 100.4, 101.3, 101.4, 101.5):  # start, Popen returned, 3 lines, end
            reply = self.port().ask(rt.PACKET)
        self.assertEqual(reply.text, "cevap")
        self.assertEqual(self.split(), {"spawn_ms": 50, "init_ms": 400, "tool_ms": 400, "first_out_ms": 1300,
                                        "total_ms": 1500})

    def test_missing_events_give_minus_one(self):
        self.data = jsonl(rt.result_line())
        with scripted(T0, 100.05, 101.4, 101.5):
            self.assertEqual(self.port().ask(rt.PACKET).text, "cevap")
        self.assertEqual(self.split(), {"spawn_ms": 50, "init_ms": -1, "tool_ms": -1, "first_out_ms": -1,
                                        "total_ms": 1500})

    def test_cancel_race_keeps_only_spawn_and_total(self):  # cancel lands while the CLI is still writing
        runner, argv_for, _env = br.adapter(self.config(), str(self.home))
        self.during = runner.cancel
        with scripted(T0, 100.05, 100.4, 101.3, 101.4, 101.5), \
                mock.patch.object(br.subprocess, "Popen", side_effect=self.fake_popen):
            self.assertIs(runner(argv_for(None, None), stdin=b"soru", timeout=5), br.CANCELLED)
        self.assertEqual(self.split(), {"spawn_ms": 50, "init_ms": -1, "tool_ms": -1, "first_out_ms": -1,
                                        "total_ms": 1500})


class ReportSplitTest(unittest.TestCase):
    def row(self, t, spawn, init, tool, first, total):
        return {"t": t, "in": -1, "out": -1, "cache_w": -1, "cache_r": -1, "packet_chars": 5, "spawn_ms": spawn,
                "init_ms": init, "tool_ms": tool, "first_out_ms": first, "total_ms": total, "ok": True}

    def test_report_prints_median_and_p90_of_each_timing(self):
        day = 1_700_000_000
        rows = [self.row(day, 10, 400, 400, 1300, 1500), self.row(day, 20, 500, -1, 1400, 1600),
                self.row(day, 30, 600, 600, -1, 1700), self.row(day + 86_400, -1, -1, -1, -1, -1)]
        self.assertEqual(report.summarize(rows)[1],
                         "2023-11-14 split spawn_ms_median=20 spawn_ms_p90=30 init_ms_median=500 init_ms_p90=600"
                         " tool_ms_median=500 tool_ms_p90=600 first_out_ms_median=1350 first_out_ms_p90=1400"
                         " total_ms_median=1600 total_ms_p90=1700")
        self.assertEqual([text.split(" ")[:2] for text in report.summarize(rows)],
                         [["2023-11-14", "asks=3"], ["2023-11-14", "split"], ["2023-11-15", "asks=1"]])


if __name__ == "__main__":
    unittest.main()
