"""APILANEDIAG1: the overflow lane's redacted run log and the MISSING + no_usage reason.

Fakes only: a fake child with fake stdout/stderr streams (no claude, no network), a fixed clock,
temp dirs; the real Windows Credential Manager and data/jarvis.db are never touched."""
import inspect
import io
import json
import os
import threading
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


class TestReviewFixes(Diag):
    """APILANEDIAG1FIX: one test per CDX-APILANEDIAG1R finding (F2-F10)."""

    def test_f2_quoted_and_mixed_case_env_values(self):
        err = (b"Path=C:\\secretdirq\\x\nrun MY_VAR=\"alphaq betaq gammaq\" tail\nx foo='oneq twoq' y\n"
               b"ProgramFiles=C:\\Program Files\\hiddenq\n")
        self.go(ErrProc([], err))
        for text in (self.log().decode("utf-8"), self.end()["reason"]):
            for secret in ("secretdirq", "alphaq", "betaq", "gammaq", "oneq", "twoq", "hiddenq", "Path="):
                self.assertNotIn(secret, text)
        self.assertIn("[redacted]", self.end()["reason"])

    def test_f3_escaped_key_in_event_is_redacted_after_decoding(self):
        key = "sk-ant-api03-" + "B" * 60
        esc = "".join("\\u%04x" % ord(c) if i % 10 == 0 else c for i, c in enumerate(key))
        line = '{"type": "error", "error": {"message": "' + esc + '\\nANTHROPIC_API_KEY=xyz"}}'
        self.go(ErrProc([line.encode() + b"\n"], b""))
        ev = [x for x in self.log().decode("utf-8").splitlines() if x.startswith("event: ")][0]
        reason = self.end()["reason"].encode("ascii", "backslashreplace").decode("unicode_escape")
        for text in (json.dumps(json.loads(ev[len("event: "):]), ensure_ascii=False), reason):
            for secret in ("sk-ant", "B" * 20, "xyz"):
                self.assertNotIn(secret, text)
        deep = []
        for _ in range(500):
            deep = [deep]
        self.assertIn("[deep]", conveyor.api_event(deep))

        def check(v):
            self.assertIsInstance(conveyor.api_event(v), str)
            self.assertIsInstance(conveyor.api_event({str(v): [v, {"k": v}]}), str)
            self.assertIsInstance(conveyor.api_row(str(v), str(v).encode("utf-8", "surrogatepass")), str)
            self.assertIsInstance(conveyor.api_kept(v, v, v, [v]), list)
        adversarial.each(self, adversarial.HOSTILE_TEXT + adversarial.HOSTILE_NUMBERS, check)

    def test_review_escaped_key_on_stderr_and_shell_env_forms(self):
        key = "sk-ant-api03-" + "C" * 60
        esc = "".join("\\u%04x" % ord(c) if i % 20 == 0 else c for i, c in enumerate(key))
        err = ('{"type": "x", "m": "' + esc + '"}\nSET MY_VAR=alphaq hunterq\n'
               'declare -x MY_VAR="ab\\"cd betaq"\n$env:MY_VAR = \'gammaq deltaq\'\n').encode()
        self.go(ErrProc([], err))
        for text in (self.log().decode("utf-8"), self.end()["reason"]):
            text = text.encode("ascii", "backslashreplace").decode("unicode_escape")
            for secret in ("sk-ant", "C" * 20, "hunterq", "betaq", "gammaq", "deltaq"):
                self.assertNotIn(secret, text)

    def test_fix2_quote_before_name_env_values(self):
        """APILANEDIAG1FIX2: a quote that opens before NAME (cmd set "NAME=a b c") redacts the whole value."""
        cases = {
            'set "KEY=alphaq betaq gammaq"': ("alphaq", "betaq", "gammaq"),  # cmd, line start
            'SET\t"KEY=alphaq betaq" & echo x': ("alphaq", "betaq"),  # case, tab
            '"KEY=alphaq betaq gammaq"': ("alphaq", "betaq", "gammaq"),  # bare quoted line
            'cmd "A=Bq cq dq" tail': ("Bq", "cq", "dq"),  # mid-line double quote
            'x && set "K=alphaq betaq"': ("alphaq", "betaq"),  # keyword mid-line
            "env 'A=alphaq betaq' tail": ("alphaq", "betaq"),  # mid-line single quote
            'set "KEY=alphaq betaq': ("alphaq", "betaq"),  # unterminated
            'run "KEY=a \\" betaq gammaq" tail': ("betaq", "gammaq"),  # escaped quote inside
            'set /a "X=alphaq + betaq"': ("alphaq", "betaq"),  # cmd switch
            'foo export -n K=alphaq betaq': ("alphaq", "betaq"),  # keyword flag mid-line
            '"ŞİFRE=alphaq betaq"': ("alphaq", "betaq"),  # non-ASCII name
            "${env:My Var} = 'alphaq betaq'": ("alphaq", "betaq"),  # PowerShell braced name
            'set "My Var=alphaq betaq"': ("alphaq", "betaq"),  # cmd name with a space, quoted
            'set My Var=alphaq betaq': ("alphaq", "betaq"),  # cmd name with a space, unquoted
            'cmd "My Var=alphaq betaq" tail': ("alphaq", "betaq"),  # spaced name mid-line
            "\xa0NAME=alphaq betaq": ("alphaq", "betaq"),  # NBSP indent
            "x Declare NAME=alphaq betaq": ("alphaq", "betaq"),  # em space after the keyword
            "x export\x0bNAME=alphaq betaq": ("alphaq", "betaq"),  # vertical tab
            "progress 50%\rNAME=alphaq betaq": ("alphaq", "betaq"),  # lone CR starts a line
            "x “NAME=alphaq betaq”": ("alphaq", "betaq"),  # smart double quotes
            "x ‘NAME=alphaq betaq’": ("alphaq", "betaq"),  # smart single quotes
            "x `NAME=alphaq betaq`": ("alphaq", "betaq"),  # backtick
            "export -- NAME=alphaq betaq": ("alphaq", "betaq"),  # bare -- flag
            "readonly N=alphaq betaq; typeset -x T=gammaq cq": ("alphaq", "betaq", "gammaq", "cq"),
            "local NAME=alphaq betaq": ("alphaq", "betaq"),
            "x export 'NAME'=alphaq betaq": ("alphaq", "betaq"),  # quoted name
            "'NAME'=alphaq betaq": ("alphaq", "betaq"),  # quoted name at line start
            "x $env:K\xa0= alphaq betaq": ("alphaq", "betaq"),  # NBSP before =
            'x "A"="Bq cq dq"': ("Bq", "cq", "dq"),  # FIX3 F2: mid-line quote closed before =
            "x 'A'='bq cq dq'": ("bq", "cq", "dq"),
            'x "A" = "bq cq"': ("bq", "cq"),
            "x ‘A’ = “bq cq”": ("bq", "cq"),
            "x `A`=bq cq": ("bq", "cq"),
            'say "hi" then K="bq cq"': ("bq", "cq"),  # FIX3 probe: a quoted value after a stray quote
            "say 'hi' then K='bq cq'": ("bq", "cq"),
        }
        for line, secrets in cases.items():
            with self.subTest(line=line):
                out = conveyor.api_redact(line)
                self.assertIn("[redacted]", out)
                for secret in secrets:
                    self.assertNotIn(secret, out)
        self.assertEqual(conveyor.api_redact('set "KEY="'), "[redacted]")
        self.assertEqual(conveyor.api_redact('x "A=bq\nline two'), "x [redacted]\nline two")  # stops at the line end
        self.assertEqual(conveyor.api_redact("plain text, no secret"), "plain text, no secret")
        self.go(ErrProc([], 'set "KEY=alphaq betaq gammaq"\ncmd "A=Bq cq dq"\n'.encode()))
        for text in (self.log().decode("utf-8"), self.end()["reason"]):
            for secret in ("alphaq", "betaq", "gammaq", "cq", "dq"):
                self.assertNotIn(secret, text)

    def test_fix3_long_lines_redact_in_linear_time(self):
        """APILANEDIAG1FIX3 F1: 200 KB lines with no "=" took 8 s to 143 s on 1851046 (quadratic); linear
        they take ~0.03 s, so a 3 s ceiling keeps 100x headroom on a loaded machine."""
        import time
        for s in ("set " * 50000, "export " * 30000, "${env:" * 40000, "‘" * 200000, "“" * 200000,
                  "`" * 200000, '"' * 200000, "'" * 200000, '"a" ' * 50000,
                  "please set the local readonly value now " * 5000):
            with self.subTest(s=s[:12]):
                t = time.perf_counter()
                self.assertIsInstance(conveyor.api_redact(s), str)
                self.assertIsInstance(conveyor.api_event({"type": "result", "result": s, s: 1}), str)
                self.assertLess(time.perf_counter() - t, 3.0)

    def test_fix3_event_caps_strings_before_redaction(self):
        """APILANEDIAG1FIX3 F1: api_event never hands api_redact more than API_RUN_LINE_MAX (+ the cut mark),
        and a key cut in half by the cap is dropped, not shown."""
        seen, real = [], conveyor.api_redact
        with mock.patch.object(conveyor, "api_redact", side_effect=lambda t: seen.append(len(t)) or real(t)):
            conveyor.api_event({"type": "result", "result": "a " * 200000, "b" * 300000: "c"})
        self.assertLessEqual(max(seen), conveyor.API_RUN_LINE_MAX + len(" [cut]"))
        # the redacted K run shrinks the text, so a fragment under 32 chars at the cap would land inside n
        for result in ("K" * 1975 + " " + "Qz" * 100, "K" * 1900 + " " + "\\u0041" * 100,
                       "K" * 1990 + " sk-ant-" + "Q" * 3000):
            with self.subTest(result=result[-20:]):
                out = conveyor.api_event({"type": "result", "result": result})
                self.assertNotIn("QQ", out)
                self.assertNotIn("QzQz", out)
                self.assertNotIn("AAAA", out)
                self.assertIn("[cut]", out)

    def test_review_deep_stdout_line_keeps_the_pump_alive(self):
        ev = json.dumps({"type": "error", "cause": "after the deep line"}).encode()
        self.go(ErrProc([b"[" * 100000 + b"\n", ev + b"\n"], b""))
        self.assertIn(b"after the deep line", self.log())

    def test_review_stale_tmp_and_wide_event(self):
        d = self.root / "st"
        d.mkdir()
        p = d / "S1.log"
        p.with_name(f"{p.name}.{os.getpid()}.{threading.get_ident()}.tmp").write_bytes(b"stale")
        self.assertIsNone(conveyor.api_run_log(p, 0, 1.0, None, ["x"]))
        self.assertTrue(p.exists())
        ev = {"nan": float("nan"), **{f"k{i}": i for i in range(400)}}
        out = conveyor.api_event(ev)

        def bad(c):
            raise ValueError(c)
        json.loads(out, parse_constant=bad)
        self.assertLessEqual(len(out), conveyor.API_RUN_LINE_MAX)

    def test_f4_junction_at_runs_dir_is_refused(self):
        try:
            import _winapi
            make = _winapi.CreateJunction
        except (ImportError, AttributeError):
            make = os.symlink
        outside, j = self.root / "outside", self.root / "j"
        outside.mkdir()
        (outside / "S1.log").write_bytes(b"keep")
        try:
            make(str(outside), str(j))
        except OSError:
            self.skipTest("no junction or symlink here")
        try:
            self.assertIsNotNone(conveyor.api_run_log(j / "S1.log", 0, 1.0, None, ["x"]))
            self.assertEqual((outside / "S1.log").read_bytes(), b"keep")
            self.assertEqual(sorted(p.name for p in outside.iterdir()), ["S1.log"])
        finally:
            os.rmdir(j) if os.path.isdir(j) else os.unlink(j)

    def test_f4_hard_linked_log_is_replaced_not_written_through(self):
        d = self.root / "hl"
        d.mkdir()
        other, p = d / "other.txt", d / "S1.log"
        other.write_bytes(b"keep")
        os.link(other, p)
        self.assertIsNone(conveyor.api_run_log(p, 0, 1.0, None, ["x"]))
        self.assertEqual(other.read_bytes(), b"keep")
        self.assertTrue(p.read_bytes().startswith(b"rc: 0\n"))
        self.assertEqual(sorted(x.name for x in d.iterdir()), ["S1.log", "other.txt"])  # no temp left

    def test_f5_cut_strip_is_a_linear_scan(self):
        with mock.patch.object(conveyor, "API_CUT_RE", create=True) as rx:
            self.assertEqual(conveyor.api_clip(b"ok " + b"A" * 1997), "ok  [cut]")
            self.assertEqual(conveyor.api_clip(b"ok " + b"A" * 1996 + b"!"), "ok [redacted]! [cut]")
        rx.sub.assert_not_called()

    def test_f6_failed_err_thread_start_kills_and_clears(self):
        real = threading.Thread.start

        def start(th):
            if th.name.startswith("api-err-"):
                raise RuntimeError("no thread")
            return real(th)

        self.proc = ErrProc([], b"x\n")
        with mock.patch.object(threading.Thread, "start", start):
            self.assertFalse(self.launch(self.slice_()))
        self.assertIn("kill", self.proc.calls)
        self.assertEqual((self.c.api_proc, self.c.api_diag), ({}, {}))
        self.assertEqual(self.c.api_last[:2], ("CLOSED", "launch failed: RuntimeError"))
        self.c.api_track(self.lanes)

    def test_f6_track_never_joins_an_unstarted_thread(self):
        self.proc = ErrProc([], b"x\n")
        self.assertTrue(self.launch(self.slice_()))
        self.c.api_diag["S1"]["err"].join(timeout=120)
        self.c.api_diag["S1"]["err"] = threading.Thread(target=lambda: None)
        self.t += 12
        self.proc.rc = 1
        self.c.api_track(self.lanes)
        self.assertEqual(self.status(), ["MISSING"])

    def test_f7_oversized_line_keeps_a_bounded_end(self):
        self.go(ErrProc([], b"." * 2500 + HEX40.encode() + b" " + b"." * 1969 + b" end\n"))
        log = self.log().decode("utf-8")
        self.assertIn("[omitted]", log)
        self.assertIn(" end\n", log)
        self.assertNotIn(HEX40[15:], log)
        self.assertLessEqual(len(log.split("stderr:\n", 1)[1]), 2 * conveyor.API_RUN_LINE_MAX + 40)

    def test_f8_event_is_cut_by_field(self):
        ev = json.dumps({"type": "error", "detail": "d " * 2500, "cause": "the real cause"})
        self.go(ErrProc([ev.encode() + b"\n"], b""))
        line = [x for x in self.log().decode("utf-8").splitlines() if x.startswith("event: ")][0]
        self.assertTrue(line.startswith('event: {"type": "error"'))
        self.assertIn("the real cause", line)
        self.assertLessEqual(len(line), conveyor.API_RUN_LINE_MAX + 7)

    def test_f9_cap_cuts_on_whole_lines(self):
        p = self.root / "u8" / "x.log"
        self.assertIsNone(conveyor.api_run_log(p, 0, 1.0, None, ["ğ" * 1000] * conveyor.API_RUN_LINES))
        data = p.read_bytes()
        self.assertLessEqual(len(data), conveyor.API_RUN_LOG_MAX)
        body = data.decode("utf-8").split("stderr:\n", 1)[1]  # strict: no half character
        self.assertTrue(body.startswith("[truncated]\n"))
        self.assertTrue(all(r == "ğ" * 1000 for r in body.splitlines()[1:]))

    def test_f10_reason_comes_from_retained_lines(self):
        self.go(ErrProc([], b"early cause\n" + (b"w " * 999 + b"w\n") * 39))
        log, reason = self.log().decode("utf-8"), self.end()["reason"]
        self.assertNotIn("early cause", log)
        self.assertNotIn("early cause", reason)
        self.assertIn(reason, log)
