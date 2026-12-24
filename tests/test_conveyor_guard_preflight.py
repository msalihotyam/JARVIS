"""SPECGUARD3: the conveyor's guard-test preflight (lint path, prompt Run line) and lane end.

The Conveyor is built without __init__ on a temp dir; git is a fake cmd. No real conveyor state.
"""
import importlib.util
import inspect
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
_NAME = "conveyor_guard_under_test"
_SPEC = importlib.util.spec_from_file_location(_NAME, ROOT / "scripts" / "conveyor.py")
conveyor = importlib.util.module_from_spec(_SPEC)
sys.modules[_NAME] = conveyor
_SPEC.loader.exec_module(conveyor)
G = conveyor.guard_tests

OFF = "tests.test_" + "talk" + "_tg_in" + "_offset"
P, C = "a" * 40, "b" * 40
BEFORE, AFTER = "def f(x):\n    return x\n", "def f(x):\n    x.save()\n"
PROMPT = "@jarvis lane=X\nRun: `python scripts/test_parallel.py tests.test_studio`\n"


def fake_git(show=0, diff="M\0jarvis/studio.py\0M\0README.md\0"):
    calls = []

    def cmd(args):
        calls.append(args)
        if args == ["git", "diff", "--name-status", "-z", "--no-renames", P, C]:
            return 0, diff
        if len(args) == 3 and args[:2] == ["git", "show"] and args[2][:41] in (P + ":", C + ":"):
            return show, BEFORE if args[2].startswith(P) else AFTER
        return 1, "unexpected"
    return cmd, calls


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.c = conveyor.Conveyor.__new__(conveyor.Conveyor)
        self.c.root = self.tmp
        self.events = []
        self.c.event = lambda kind, **kw: self.events.append((kind, kw))
        self.c.cmd, self.calls = fake_git()
        self.c.find_report = lambda d: (self.report(d), "PASS") if d == "DEP1" else None  # the real shape

    def report(self, name, runs="tests.test_studio", parent=P):
        p = self.tmp / f"{name}.md"
        p.write_text(f"STATUS: PASS\nCOMMIT: {C}\nPARENT: {parent}\n"
                     f"RUNS: python scripts/test_parallel.py {runs} -> 5 OK\n", encoding="utf-8")
        return str(p)


class PreflightTests(Base):
    def test_stack_diff_with_an_unowned_pin_is_refused_at_lint(self):
        s = {"files": ["jarvis/studio.py"], "depends_on": ["DEP1"]}
        self.assertEqual(self.c.guard_lint(s, PROMPT), G.refusal(OFF))
        self.assertIsNone(self.c.guard_lint(s, None))

    def test_owned_pin_adds_the_module_to_the_run_line(self):
        s = {"files": ["jarvis/studio.py", "tests/test_" + "talk" + "_tg_in" + "_offset.py"], "depends_on": ["DEP1"]}
        self.assertIsNone(self.c.guard_lint(s, PROMPT))
        text, why = self.c.guard_discover(s, PROMPT)
        self.assertIsNone(why)
        self.assertEqual(text, PROMPT.replace("tests.test_studio`", f"tests.test_studio {OFF}`"))

    def test_a_test_the_stack_changed_counts_as_granted(self):
        self.c.cmd, _ = fake_git(diff="M\0jarvis/studio.py\0M\0tests/test_" + "talk" + "_tg_in" + "_offset.py\0")
        text, why = self.c.guard_discover({"files": [], "depends_on": ["DEP1"]}, PROMPT)
        self.assertIsNone(why)
        self.assertIn(OFF, text)

    def test_fresh_slice_and_unreadable_stack(self):
        self.assertEqual(self.c.guard_discover({"files": ["jarvis/x.py"]}, PROMPT), (PROMPT, None))
        self.assertEqual(self.calls, [])
        self.c.cmd, _ = fake_git(show=1)
        why = self.c.guard_lint({"files": [], "depends_on": ["DEP1"]}, PROMPT)
        self.assertEqual(why, f"guard scan: jarvis/studio.py unreadable at {P[:12]}")

    def test_wired_into_the_lint_and_prompt_paths(self):
        self.assertIn("self.guard_lint(s, text)", inspect.getsource(conveyor.Conveyor.backlog_lint))
        self.assertIn("self.guard_discover(s, out)", inspect.getsource(conveyor.Conveyor.checklist_text))
        self.assertIn("status = self.guard_end(name, ln, report, status)", inspect.getsource(conveyor.Conveyor.end_lane))
        first = inspect.getsource(conveyor.Conveyor.finish).splitlines()[1].strip()  # the line after the def
        self.assertEqual(first, "due = self.end_lane(name, ln, report, status, **why)")


class LaneEndTests(Base):
    def test_save_site_without_the_offset_guard_is_blocked(self):
        ln = {}
        self.assertEqual(self.c.guard_end("L1", ln, self.report("L1"), "PASS"), "BLOCKED")
        self.assertEqual(ln["guard_end"], f"guard end: {OFF} not in the run that executed")
        self.assertEqual(self.events, [("guard_end", {"lane": "L1", "reason": ln["guard_end"]})])

    def test_guard_in_the_run_passes(self):
        ln = {}
        self.assertEqual(self.c.guard_end("L1", ln, self.report("L1", "tests.test_studio " + OFF), "PASS"), "PASS")
        self.assertEqual((ln, self.events), ({}, []))

    def test_unreadable_commit_is_blocked_never_a_silent_pass(self):
        self.c.cmd, _ = fake_git(show=1)
        ln = {}
        self.assertEqual(self.c.guard_end("L1", ln, self.report("L1", OFF), "DONE"), "BLOCKED")
        self.assertIn("unreadable", ln["guard_end"])

    def test_not_scanned_without_a_sha_pair_or_a_pass(self):
        self.assertEqual(self.c.guard_end("L1", {}, self.report("L1", parent="abc1234"), "PASS"), "PASS")
        self.assertEqual(self.c.guard_end("L1", {}, self.report("L1"), "FAILED"), "FAILED")
        self.assertEqual(self.c.guard_end("L1", {}, None, "PASS"), "PASS")
        self.assertEqual(self.c.guard_end("L1", {}, "", "PASS"), "PASS")
        self.assertEqual(self.calls, [])

    # SPECGUARD3FIX F1: the report is read once as capped bytes, decoded utf-8-sig errors=replace
    def raw_report(self, body, name="L1"):
        p = self.tmp / f"{name}.md"
        p.write_bytes(body)
        return str(p)

    def body(self, runs="tests.test_studio", nl="\n"):
        return nl.join(["STATUS: PASS", f"COMMIT: {C}", f"PARENT: {P}",
                        f"RUNS: python scripts/test_parallel.py {runs} -> 5 OK", ""]).encode()

    def test_non_utf8_bom_and_crlf_reports_are_still_scanned(self):
        ansi = "ÖZDENETİM (C13)\n".encode("cp1254")  # b"\xd6ZDENET\xddM": not UTF-8
        for label, raw in (("cp1254", self.body() + ansi), ("bom", b"\xef\xbb\xbf" + self.body() + ansi),
                           ("crlf", self.body(nl="\r\n") + ansi.replace(b"\n", b"\r\n"))):
            with self.subTest(label):
                ln = {}
                self.assertEqual(self.c.guard_end("L1", ln, self.raw_report(raw), "PASS"), "BLOCKED")
                self.assertEqual(ln["guard_end"], f"guard end: {OFF} not in the run that executed")
        ln = {}  # the same non-UTF-8 report with the guard in its run passes
        raw = self.raw_report(self.body("tests.test_studio " + OFF) + ansi)
        self.assertEqual(self.c.guard_end("L1", ln, raw, "PASS"), "PASS")

    def test_oversized_vanished_and_unreadable_reports_are_blocked(self):
        cap = conveyor.Conveyor.GUARD_REPORT_MAX
        at_cap = self.raw_report(self.body(), "AT")
        os.truncate(at_cap, cap)  # sparse NUL padding; never a big write
        ln = {}
        self.assertEqual(self.c.guard_end("AT", ln, at_cap, "PASS"), "BLOCKED")
        self.assertIn("not in the run", ln["guard_end"])  # exactly the cap is still read
        over = self.raw_report(self.body(), "OVER")
        os.truncate(over, cap + 1)
        self.calls.clear()
        for label, path, why in (("over", over, f"guard end: report over {cap} bytes"),
                                 ("vanished", str(self.tmp / "missing.md"), "guard end: report unreadable (FileNotFoundError)"),
                                 ("directory", str(self.tmp), "guard end: report unreadable (")):
            with self.subTest(label):
                ln = {}
                self.assertEqual(self.c.guard_end("L1", ln, path, "OK"), "BLOCKED")
                self.assertTrue(ln["guard_end"].startswith(why), ln["guard_end"])
                self.assertEqual(self.events[-1], ("guard_end", {"lane": "L1", "reason": ln["guard_end"]}))
        self.assertEqual(self.calls, [])  # nothing past the read: never decoded or parsed

    def test_the_report_is_read_once(self):
        path = self.report("L1")
        real_open, opened = open, []

        def counting_open(p, *a, **kw):
            opened.append((str(p), a))
            return real_open(p, *a, **kw)
        with mock.patch("builtins.open", counting_open):
            self.assertEqual(self.c.guard_end("L1", {}, path, "PASS"), "BLOCKED")
        self.assertEqual(opened, [(path, ("rb",))])

    def test_non_utf8_dep_report_still_feeds_the_preflight(self):
        ansi = "ÖZDENETİM\n".encode("cp1254")
        self.c.find_report = lambda d: (self.raw_report(self.body() + ansi, d), "PASS") if d == "DEP1" else None
        s = {"files": ["jarvis/studio.py"], "depends_on": ["DEP1"]}
        self.assertEqual(self.c.guard_lint(s, PROMPT), G.refusal(OFF))

    # SPECGUARD3FIX F2: git diff -z, so git never quotes a path and the path is used verbatim
    def test_non_ascii_tab_quote_and_space_paths_are_verbatim(self):
        names = ["jarvis/ğüş.py", "jarvis/a\tb.py", 'scripts/q"\\.py', "tests/test_x.py "]
        self.c.cmd, calls = fake_git(diff="".join(f"M\0{n}\0" for n in names))
        changes, paths = self.c.guard_changes(P, C)
        self.assertEqual(paths, names)
        self.assertEqual(sorted(changes), sorted(names[:3]))
        self.assertIn(["git", "show", f"{C}:{names[0]}"], calls)
        ln = {}
        self.assertEqual(self.c.guard_end("L1", ln, self.report("L1"), "PASS"), "BLOCKED")
        self.assertEqual(ln["guard_end"], f"guard end: {OFF} not in the run that executed")

    def test_malformed_diff_output_is_a_refusal(self):
        why = f"guard scan: git diff {P[:12]}..{C[:12]} malformed"
        for label, diff in (("odd", "M\0jarvis/studio.py\0M\0"), ("no -z", "M\tjarvis/studio.py\n"),
                            ("empty path", "M\0\0"), ("path as status", "jarvis/x.py\0M\0")):
            with self.subTest(label):
                self.c.cmd, _ = fake_git(diff=diff)
                self.assertEqual(self.c.guard_changes(P, C), why)
                ln = {}
                self.assertEqual(self.c.guard_end("L1", ln, self.report("L1"), "PASS"), "BLOCKED")
                self.assertEqual(ln["guard_end"], why)
        self.c.cmd, _ = fake_git(diff="")
        self.assertEqual(self.c.guard_changes(P, C), ({}, []))


if __name__ == "__main__":
    unittest.main()
