"""BATCHLESSON1: the night lesson module. Temp dirs, a fixed clock, fake sender and ledger only."""
import ast
import builtins
import contextlib
import importlib.util
import io
import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

_SPEC = importlib.util.spec_from_file_location(
    "night_lessons", Path(__file__).resolve().parents[1] / "scripts" / "night_lessons.py")
nl = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(nl)

T0 = 1_800_000_000  # fixed epoch seconds; no test reads the wall clock
SINCE, UNTIL, NOW = T0, T0 + 3600, T0 + 7200


def put(path, data, mtime):
    with open(path, "wb") as f:
        f.write(data.encode("utf-8") if isinstance(data, str) else data)
    os.utime(path, (mtime, mtime))


def report(*lines, status="BLOCKED"):
    return "\n".join([f"STATUS: {status}", "BRANCH: x", "FINDINGS:", *lines]) + "\n"


def reply(*lessons):
    return json.dumps({"lessons": [{"lesson": les, "evidence": list(ev), "rule_hint": hint}
                                   for les, ev, hint in lessons]})


class Ledger:
    def __init__(self, spent=0.0, limit=60.0):
        self.spent, self.limit, self.calls = spent, limit, []

    def __call__(self, purpose, usd, charge):
        self.calls.append((purpose, usd, charge))
        if charge:
            self.spent += usd
            return True
        return self.spent + usd <= self.limit


class Sender:
    def __init__(self, replies=None, exc=None):
        self.replies, self.exc, self.calls = replies, exc, []

    def __call__(self, purpose, requests):
        self.calls.append((purpose, requests))
        if self.exc:
            raise self.exc
        return self.replies


class RaisingMap(dict):
    def __getitem__(self, key):
        if key == "r1":
            raise RuntimeError("lost")
        return super().__getitem__(key)


class Liar(int):
    """An int whose comparisons always pass: _window must not trust a subclass."""
    __lt__ = __le__ = __gt__ = __ge__ = lambda self, other: True


class _Tmp(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.root = os.path.realpath(self._td.name)
        self.reports = os.path.join(self.root, "reports")
        self.out = os.path.join(self.root, "out")
        os.makedirs(self.reports)


class CollectTest(_Tmp):
    def test_fixture_only_valid_findings_nothing_outside_read(self):
        outside = os.path.join(self.root, "outside")
        os.makedirs(outside)
        secret = os.path.join(outside, "CLREV-OUT.md")
        put(secret, report("F1 BLOCKER: OUTSIDE-TEXT"), T0 + 10)
        r = self.reports
        put(os.path.join(r, "CLREV-GOOD.md"),
            report("F1 MAJOR: a.py:3 - old defect - fix", "  F2 nit: lower is not a finding"), T0 + 100)
        put(os.path.join(r, "CDX-NEW.md"), report("F1 MINOR: b.py:1 - new defect - fix"), T0 + 200)
        put(os.path.join(r, "CLREV-PASS.md"), report("F1 MAJOR: pass text", status="PASS"), T0 + 50)
        put(os.path.join(r, "CDX-EMPTY.md"), report("no findings here"), T0 + 60)
        put(os.path.join(r, "CLREV-OLD.md"), report("F1 MAJOR: out of window"), T0 - 1)
        put(os.path.join(r, "NOTES.md"), report("F1 MAJOR: not a review report"), T0 + 70)
        put(os.path.join(r, "CDX-BADUTF.md"), b"STATUS: BLOCKED\nF1 MAJOR: x\n\xff\xfe", T0 + 80)
        big = os.path.join(r, "CLREV-BIG.md")
        put(big, report("F1 MAJOR: big"), T0 + 90)
        os.truncate(big, 3 << 20)  # sparse 3 MB
        os.utime(big, (T0 + 90, T0 + 90))
        link = os.path.join(r, "CLREV-LINK.md")
        try:
            os.symlink(secret, link)
            linked = contextlib.nullcontext()
        except OSError:  # no symlink privilege: a plain file whose real path escapes the dir
            put(link, report("F1 BLOCKER: OUTSIDE-TEXT"), T0 + 95)
            real = os.path.realpath
            linked = mock.patch.object(nl.os.path, "realpath", side_effect=lambda p, *a, **k: (
                secret if os.path.basename(p) == "CLREV-LINK.md" else real(p, *a, **k)))
        opened = []

        def spy(path, *a, **k):
            opened.append(path)
            return builtins.open(path, *a, **k)

        with linked, mock.patch.object(nl, "open", side_effect=spy, create=True):
            got = nl.collect(r, SINCE, UNTIL)
        self.assertEqual(got, [nl.Finding("NEW", "CDX", "MINOR", "b.py:1 - new defect - fix"),
                               nl.Finding("GOOD", "CLREV", "MAJOR", "a.py:3 - old defect - fix")])
        self.assertEqual(got.skipped, 3)  # 3 MB, invalid UTF-8, link out
        self.assertTrue(opened)
        for p in opened:
            self.assertEqual(os.path.dirname(os.path.realpath(p)), self.reports)
        self.assertNotIn(secret, opened)

    def test_text_cut_and_total_capped(self):
        lines = [f"F{i} MAJOR: {'x' * 700}" for i in range(450)]
        put(os.path.join(self.reports, "CLREV-MANY.md"), report(*lines), T0 + 1)
        got = nl.collect(self.reports, SINCE, UNTIL)
        self.assertEqual(len(got), 400)
        self.assertTrue(all(len(f.text) == 600 for f in got))

    def test_bad_inputs_do_not_raise(self):
        self.assertEqual(nl.collect(os.path.join(self.root, "missing"), SINCE, UNTIL), [])
        self.assertEqual(nl.collect(self.reports, UNTIL, SINCE), [])
        self.assertEqual(nl.collect(self.reports, float("nan"), UNTIL), [])
        self.assertEqual(nl.collect(None, SINCE, UNTIL), [])


def findings(member, n, prefix="S"):
    return [nl.Finding(f"{prefix}{i}", member, "MAJOR", f"defect {i}") for i in range(n)]


class BuildTest(unittest.TestCase):
    def test_grouped_by_member_fifty_each(self):
        reqs = nl.build(findings("CLREV", 60) + findings("CDX", 10, "D"))
        self.assertEqual([len(r["messages"][0]["content"].splitlines()) for r in reqs], [50, 10, 10])
        self.assertTrue(reqs[2]["messages"][0]["content"].startswith("D0 [MAJOR] defect 0"))
        self.assertEqual([r["custom_id"] for r in reqs], ["r0", "r1", "r2"])
        for r in reqs:
            self.assertEqual((r["model"], r["temperature"], r["max_tokens"], r["system"]),
                             ("claude-sonnet-5-5", 0, 2000, nl.SYSTEM))

    def test_at_most_eight_requests(self):
        self.assertEqual(len(nl.build(findings("CLREV", 400))), 8)
        many = [nl.Finding(f"S{i}", f"M{i}", "NIT", "t") for i in range(9)]
        self.assertEqual(len(nl.build(many)), 8)
        self.assertEqual(nl.build([]), [])
        self.assertEqual(nl.build(None), [])

    def test_system_prompt_contract(self):
        s = nl.SYSTEM
        for part in ("JSON only", "at most 6 lessons", "\"lesson\"", "\"evidence\"", "\"rule_hint\"",
                     "at most 200", "1 to 10", "Never name people", "secrets",
                     "paths outside the repository", "no design opinions"):
            self.assertIn(part, s)


class ParseTest(unittest.TestCase):
    OK = reply(("Lesson A", ["S1", "S1", "S2"], "Hint A"))

    def test_valid(self):
        self.assertEqual(nl.parse(self.OK, {"S1", "S2"}),
                         [{"lesson": "Lesson A", "evidence": ["S1", "S2"], "rule_hint": "Hint A"}])
        self.assertEqual(nl.parse('{"lessons": []}', {"S1"}), [])

    def test_reply_matrix_refused(self):
        bad = nl.Refused("bad_reply")
        seven = reply(*[(f"L{i}", ["S1"], "h") for i in range(7)])
        cases = {
            "prose": "Here you go:\n" + self.OK + "\nThanks",
            "seven": seven,
            "foreign_id": reply(("L", ["S9"], "h")),
            "empty_evidence": reply(("L", [], "h")),
            "eleven_ids": reply(("L", ["S1"] * 11, "h")),
            "1mb_lesson": reply(("x" * 1_000_000, ["S1"], "h")),
            "201_lesson": reply(("x" * 201, ["S1"], "h")),
            "newline_hint": reply(("L", ["S1"], "a\n- injected")),
            "extra_top_key": json.dumps({"lessons": [], "note": 1}),
            "extra_item_key": json.dumps({"lessons": [
                {"lesson": "L", "evidence": ["S1"], "rule_hint": "h", "x": 1}]}),
            "duplicate_key": '{"lessons": [], "lessons": []}',
            "nan": '{"lessons": [{"lesson": "L", "evidence": ["S1"], "rule_hint": NaN}]}',
            "two_objects": self.OK + self.OK,
            "array": "[]",
            "not_str": 5,
        }
        for name, text in cases.items():
            with self.subTest(name):
                self.assertEqual(nl.parse(text, {"S1", "S2"}), bad)
        self.assertEqual(nl.parse(self.OK, None), bad)


class RunTest(_Tmp):
    def setUp(self):
        super().setUp()
        put(os.path.join(self.reports, "CLREV-S1.md"),
            report("F1 MAJOR: a.py:1 - d - f", "F2 MINOR: a.py:2 - d - f"), T0 + 200)
        put(os.path.join(self.reports, "CDX-S2.md"), report("F1 BLOCKER: b.py:1 - d - f"), T0 + 100)
        self.target = os.path.join(
            self.out, "LESSONS_" + datetime.fromtimestamp(NOW, timezone.utc).strftime("%Y%m%d") + ".md")

    def go(self, send, ledger=None):
        self.ledger = ledger or Ledger()
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            s = nl.run(self.reports, self.out, SINCE, UNTIL, send, self.ledger, lambda: NOW)
        self.assertEqual((out.getvalue(), err.getvalue()), ("", ""))  # nothing logged
        return s

    def snapshot(self):
        return {os.path.join(d, f): os.stat(os.path.join(d, f)).st_mtime_ns
                for d, _, fs in os.walk(self.root) for f in fs}

    def test_written_merged_atomic_only_under_out_dir(self):
        before = self.snapshot()
        send = Sender({"r0": reply(("Check paths", ["S1"], "Use realpath")),
                       "r1": reply(("check PATHS", ["S2"], "other"),
                                   ("Tests need clocks", ["S2"], "Inject clock"))})
        with mock.patch.object(nl.os, "replace", wraps=os.replace) as rep:
            s = self.go(send)
        self.assertEqual(s, nl.Summary("written", self.target, findings=3, skipped=0, requests=2,
                                       refused=0, lessons=2))
        tmp, dst = rep.call_args.args
        self.assertEqual((os.path.dirname(tmp), dst), (self.out, self.target))
        with open(self.target, encoding="utf-8") as f:
            lines = f.read().splitlines()
        self.assertTrue(lines[0].startswith("# Gece dersleri "))
        for part in ("3 bulgu", "2 istek", "0 reddedilen", "2 ders"):
            self.assertIn(part, lines[0])
        self.assertEqual(lines[1:], ["- Check paths (kanıt: S1, S2) — öneri: Use realpath",
                                     "- Tests need clocks (kanıt: S2) — öneri: Inject clock"])
        after = self.snapshot()
        self.assertEqual(set(after) - set(before), {self.target})  # no temp file left
        self.assertTrue(all(after[p] == before[p] for p in before))
        purpose, reqs = send.calls[0]
        self.assertEqual((purpose, len(reqs)), ("night", 2))
        usd = self.ledger.calls[0][1]
        self.assertGreater(usd, 0)
        self.assertEqual(self.ledger.calls, [("night", usd, False), ("night", usd, True)])

    def test_bad_reply_refuses_that_request_only(self):
        s = self.go(Sender({"r0": "Sure! " + reply(("L0", ["S1"], "h")),
                            "r1": reply(("L1", ["S2"], "h"))}))
        self.assertEqual((s.reason, s.refused, s.lessons), ("written", 1, 1))

    def test_sender_raises_or_non_str_for_one_request(self):
        good = reply(("L0", ["S1"], "h"))
        for replies in (RaisingMap(r0=good, r1="x"), {"r0": good, "r1": 7}, {"r0": good}):
            with self.subTest(replies=type(replies).__name__):
                s = self.go(Sender(replies))
                self.assertEqual((s.reason, s.refused, s.lessons), ("written", 1, 1))
                with open(self.target, encoding="utf-8") as f:
                    self.assertIn("- L0 (kanıt: S1)", f.read())

    def test_envelope_at_limit_no_send_no_file(self):
        send = Sender({})
        s = self.go(send, Ledger(spent=60.0))
        self.assertEqual(s.reason, "envelope_short")
        self.assertEqual(send.calls, [])
        self.assertFalse(os.path.exists(self.out))
        self.assertTrue(all(not c for _, _, c in self.ledger.calls))

    def test_send_failure_no_file_but_charged(self):
        for send in (Sender(exc=RuntimeError("down")), Sender("not a mapping")):
            with self.subTest(send=send.exc):
                s = self.go(send)
                self.assertEqual(s.reason, "send_failed")
                self.assertFalse(os.path.exists(self.out))
                self.assertEqual([c for _, _, c in self.ledger.calls], [False, True])

    def test_all_refused_no_file(self):
        s = self.go(Sender({"r0": "no", "r1": "[]"}))
        self.assertEqual((s.reason, s.refused, s.path), ("all_refused", 2, None))
        self.assertFalse(os.path.exists(self.out))

    def test_no_raise_on_bad_inputs(self):
        def boom(*a):
            raise RuntimeError("x")

        self.assertEqual(nl.run(self.reports, self.out, SINCE, UNTIL, boom, boom, boom).reason,
                         "bad_clock")
        self.assertEqual(nl.run(self.reports, self.out, UNTIL, SINCE, boom, boom, lambda: NOW).reason,
                         "bad_window")
        self.assertEqual(nl.run(self.reports, self.out, SINCE, UNTIL, boom, boom, lambda: NOW).reason,
                         "ledger_error")
        empty = os.path.join(self.root, "empty")
        os.makedirs(empty)
        self.assertEqual(nl.run(empty, self.out, SINCE, UNTIL, boom, boom, lambda: NOW).reason,
                         "no_findings")
        self.assertFalse(os.path.exists(self.out))

    def test_unrepresentable_window_refused_before_send_or_charge(self):
        bad = [(-1e18, UNTIL), (SINCE, 1e300), (-1, UNTIL), (SINCE, nl.TS_MAX + 1),
               (10 ** 400, 10 ** 401), (SINCE, 10 ** 400), (float("-inf"), UNTIL),
               (SINCE, float("inf")), (float("nan"), UNTIL), (True, UNTIL), ("1", UNTIL), (None, UNTIL),
               (SINCE, Liar(10 ** 30)), (Liar(-1), UNTIL)]
        for since, until in bad:
            with self.subTest(since=repr(since)[:20], until=repr(until)[:20]):
                send, ledger = Sender({}), Ledger()
                s = nl.run(self.reports, self.out, since, until, send, ledger, lambda: NOW)
                self.assertEqual(s.reason, "bad_window")
                self.assertEqual((send.calls, ledger.calls), ([], []))
                self.assertEqual(nl.collect(self.reports, since, until), [])
        self.assertFalse(os.path.exists(self.out))

    def test_window_edges_are_representable(self):
        self.assertTrue(nl._window(0, nl.TS_MAX))
        put(os.path.join(self.reports, "CLREV-S3.md"), report("F1 MAJOR: c.py:1 - d - f"), nl.TS_MAX - 10)
        send = Sender({"r0": reply(("L", ["S1"], "H")), "r1": reply(("L", ["S2"], "H"))})
        s = nl.run(self.reports, self.out, 0, nl.TS_MAX, send, Ledger(), lambda: NOW)
        self.assertEqual((s.reason, s.findings), ("written", 4))
        with open(s.path, encoding="utf-8") as f:
            self.assertIn("1970-01-01T00:00Z - 3000-01-01T00:00Z", f.readline())


class StaticTest(unittest.TestCase):
    SRC = Path(nl.__file__).read_text(encoding="utf-8")

    def test_no_network_or_logging(self):
        mods = set()
        for n in ast.walk(ast.parse(self.SRC)):
            if isinstance(n, ast.Import):
                mods |= {a.name for a in n.names}
            elif isinstance(n, ast.ImportFrom):
                mods.add(n.module)
        self.assertLessEqual(mods, {"json", "math", "os", "re", "tempfile", "collections.abc",
                                    "dataclasses", "datetime"})
        for word in ("subprocess", "socket", "urllib", "http", "environ", "getenv", "print(",
                     "logging", "def heartbeat", "project_folders"):
            self.assertNotIn(word, self.SRC)

    def test_only_reads_with_open_and_writes_via_out_dir(self):
        calls = [n for n in ast.walk(ast.parse(self.SRC)) if isinstance(n, ast.Call)
                 and isinstance(n.func, ast.Name) and n.func.id == "open"]
        self.assertEqual([ast.literal_eval(c.args[1]) for c in calls], ["rb"])
        self.assertIn('mkstemp(prefix=".LESSONS_", suffix=".tmp", dir=out_dir)', self.SRC)
        self.assertEqual(self.SRC.count("os.replace("), 1)


if __name__ == "__main__":
    unittest.main()
