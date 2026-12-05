"""APILANEDIAG1: the overflow lane's redacted run log and the MISSING + no_usage reason.

Fakes only: a fake child with fake stdout/stderr streams (no claude, no network), a fixed clock,
temp dirs; the real Windows Credential Manager and data/jarvis.db are never touched."""
import inspect
import io
import json
from unittest import mock

from tests import adversarial
from tests.test_api_lane_launch import ApiLane, FakeProc, usage_line
from tests.test_conveyor import conveyor

HEX40 = "0123456789abcdef" * 2 + "01234567"
PROMPT_MARK = "PROMPT-MARKER-QZX"


class ErrProc(FakeProc):
    def __init__(self, lines=(), err=b"", rc=None):
        super().__init__(lines, rc)
        self.stderr = io.BytesIO(err) if isinstance(err, bytes) else err


class Flood:
    """About 10 MB of stderr made on demand (no real large file): a 1 MB newline-free line, then short lines."""

    def __init__(self, total=10 * 1024 * 1024):
        self.cur, self.i, self.limits = b"q" * (1024 * 1024) + b"\n", 0, []
        self.left = total - len(self.cur)

    def readline(self, n=-1):
        self.limits.append(n)
        if not self.cur:
            if self.left <= 0:
                return b""
            self.cur = b"err %08d " % self.i + b"word " * 17 + b"\n"
            self.i += 1
            self.left -= len(self.cur)
        k = len(self.cur) if n is None or n < 0 else n
        out, self.cur = self.cur[:k], self.cur[k:]
        return out


class Diag(ApiLane):
    def go(self, proc, rc=1, prompt=None):
        self.proc = proc
        s = self.slice_()
        if prompt is not None:
            (self.root / s["prompt"]).write_text(prompt, encoding="utf-8")
        self.assertTrue(self.launch(s))
        diag = self.c.api_diag["S1"]
        if diag["err"] is not None:
            diag["err"].join(timeout=120)  # the flood is drained before the track's own bounded join
        self.t += 12
        self.proc.rc = rc
        self.c.api_track(self.lanes)
        self.assertEqual((self.c.api_proc, self.c.api_diag), ({}, {}))

    def log(self):
        return (self.base / conveyor.API_RUNS / "S1.log").read_bytes()

    def end(self):
        return [e for e in self.events() if e["event"] == "api_lane_end"][-1]

    def status(self):
        return [e["status"] for e in self.events() if e["event"] == "finish"]


class TestRunLog(Diag):
    def test_secrets_in_stderr_are_redacted_in_log_and_reason(self):
        err = (b"boom sk-ant-api03-" + b"A" * 40 + b" then\n" + HEX40.encode() + b"\n"
               + b"ANTHROPIC_API_KEY=xyz\n")
        self.go(ErrProc([], err))
        log = self.log().decode("utf-8")
        reason = self.end()["reason"]
        self.assertEqual(self.status(), ["MISSING"])
        self.assertIn("[redacted]", log)
        self.assertIn("[redacted]", reason)
        events = (self.base / "events.jsonl").read_text(encoding="utf-8")
        for text in (log, reason, events):
            for secret in ("sk-ant", "A" * 32, HEX40, "xyz", "ANTHROPIC_API_KEY"):
                self.assertNotIn(secret, text)

    def test_first_result_or_error_event_is_one_line_and_the_reason(self):
        ev = json.dumps({"type": "error", "error": {"message": "auth failed sk-ant-" + "z" * 30}})
        self.go(ErrProc([b'{"type": "system"}\n', ev.encode() + b"\n"], b"later\n"))
        lines = self.log().decode("utf-8").splitlines()
        self.assertTrue(lines[2].startswith('event: {"type": "error"'))
        self.assertNotIn("sk-ant", lines[2])
        self.assertTrue(self.end()["reason"].startswith('{"type": "error"'))
        self.assertLessEqual(len(self.end()["reason"]), 200)

    def test_ten_megabytes_of_stderr_keep_a_bounded_tail(self):
        flood = Flood()
        self.proc = ErrProc([], flood)
        s = self.slice_()
        self.assertTrue(self.launch(s))
        self.assertEqual(self.c.api_diag["S1"]["tail"].maxlen, conveyor.API_RUN_LINES)
        self.c.api_diag["S1"]["err"].join(timeout=120)
        self.proc.rc = 1
        self.c.api_track(self.lanes)
        self.assertEqual(set(flood.limits), {conveyor.API_RUN_LINE_MAX})  # never an unbounded readline
        log = self.log()
        self.assertLessEqual(len(log), conveyor.API_RUN_LOG_MAX)
        self.assertIn(b"err %08d " % (flood.i - 1), log)
        self.assertNotIn(b"err 00000000 ", log)
        self.assertNotIn(b"q" * 32, log)
        self.assertLessEqual(log.split(b"stderr:\n", 1)[1].count(b"\n"), conveyor.API_RUN_LINES)

    def test_a_non_ascii_line_cut_at_the_byte_limit_drops_its_half_token(self):
        line = "ğ".encode() * 985 + HEX40.encode() * 2 + b"\n"  # the 2000-byte piece ends in 30 token chars
        self.go(ErrProc([], line))
        log = self.log().decode("utf-8")
        self.assertIn("[cut]", log)
        self.assertNotIn(HEX40[:30], log)
        self.assertNotIn(HEX40[:30], self.end()["reason"])

    def test_the_log_is_capped_with_a_truncation_marker(self):
        p = self.root / "cap" / "x.log"
        tail = ["w " * 1000] * conveyor.API_RUN_LINES  # 80 KB of tail
        self.assertIsNone(conveyor.api_run_log(p, 0, 1.0, None, tail))
        data = p.read_bytes()
        self.assertLessEqual(len(data), conveyor.API_RUN_LOG_MAX)
        self.assertIn(b"[truncated]", data)
        self.assertTrue(data.startswith(b"rc: 0\nseconds: 1.0\n"))

    def test_silent_child_rc0_still_logs_rc_and_seconds_and_says_no_output(self):
        self.go(ErrProc([], b""), rc=0)
        log = self.log().decode("utf-8")
        self.assertIn("rc: 0\n", log)
        self.assertIn("seconds: 12.0\n", log)
        self.assertEqual(self.end()["reason"], "no output")
        self.assertIn("no_usage", self.end()["flags"])
        self.assertEqual(self.status(), ["MISSING"])

    def test_child_without_stderr_still_logs(self):
        self.go(FakeProc([]), rc=0)
        self.assertIn(b"rc: 0\n", self.log())
        self.assertEqual(self.end()["reason"], "no output")

    def test_a_run_with_usage_carries_no_reason(self):
        self.go(ErrProc([usage_line()], b"noise\n"))
        self.assertNotIn("reason", self.end())
        self.assertEqual(self.status(), ["MISSING"])

    def test_unwritable_runs_dir_still_finishes_missing_with_one_error_event(self):
        (self.base / conveyor.API_RUNS).write_text("not a dir", encoding="utf-8")
        self.go(ErrProc([], b"x\n"))
        self.assertEqual(self.status(), ["MISSING"])
        self.assertEqual(len([e for e in self.events() if e["event"] == "error"]), 1)
        self.assertEqual(self.end()["reason"], "x")


class TestStaticDiag(Diag):
    def test_prompt_and_argv_never_reach_the_log_writer(self):
        params = list(inspect.signature(conveyor.api_run_log).parameters)
        self.assertEqual(params, ["path", "rc", "seconds", "first", "tail"])
        with mock.patch.object(conveyor, "api_run_log", wraps=conveyor.api_run_log) as w:
            self.go(ErrProc([], b"e\n"), prompt=f"@jarvis lane=S1 model=sonnet effort=high base=main\n{PROMPT_MARK}\n")
        self.assertEqual(w.call_count, 1)
        self.assertIn(PROMPT_MARK.encode(), self.proc.stdin.data)  # the child did get the prompt
        args = repr(w.call_args)
        for piece in (PROMPT_MARK, "stream-json", "--settings", "--model", "lane=S1"):
            self.assertNotIn(piece, args)
        for text in (self.log().decode("utf-8"), (self.base / "events.jsonl").read_text(encoding="utf-8")):
            self.assertNotIn(PROMPT_MARK, text)


class TestHostile(Diag):
    def test_helpers_never_raise(self):
        def check(v):
            for out in (conveyor.api_redact(v), conveyor.api_clip(v),
                        conveyor.api_clip(str(v).encode("utf-8", "surrogatepass")),
                        conveyor.api_reason(v, [v]), conveyor.api_reason(None, [])):
                self.assertIsInstance(out, str)
            self.assertLessEqual(len(conveyor.api_reason(v, [])), 200)
            p = self.root / "hostile" / "x.log"
            self.assertIsNone(conveyor.api_run_log(p, v, v, v, [v]))
            self.assertLessEqual(p.stat().st_size, conveyor.API_RUN_LOG_MAX)
        adversarial.each(self, adversarial.HOSTILE_TEXT + adversarial.HOSTILE_NUMBERS, check)
        self.assertIsNone(conveyor.api_run_log(self.root / "h2" / "x.log", None, None, None, []))
        self.assertEqual(conveyor.api_reason(None, None), "no output")
