"""SPECGUARD3: the conveyor's guard-test preflight (lint path, prompt Run line) and lane end.

The Conveyor is built without __init__ on a temp dir; git is a fake cmd. No real conveyor state.
"""
import importlib.util
import inspect
import sys
import tempfile
import unittest
from pathlib import Path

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


def fake_git(show=0, diff="M\tjarvis/studio.py\nM\tREADME.md\n"):
    calls = []

    def cmd(args):
        calls.append(args)
        if args == ["git", "diff", "--name-status", "--no-renames", P, C]:
            return 0, diff
        if args == ["git", "show", f"{P}:jarvis/studio.py"]:
            return show, BEFORE
        if args == ["git", "show", f"{C}:jarvis/studio.py"]:
            return show, AFTER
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
        self.c.find_report = lambda d: self.report(d) if d == "DEP1" else None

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
        self.c.cmd, _ = fake_git(diff="M\tjarvis/studio.py\nM\ttests/test_" + "talk" + "_tg_in" + "_offset.py\n")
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
        self.assertIn("status = self.guard_end(name, ln, report, status)", inspect.getsource(conveyor.Conveyor.finish))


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
        self.assertEqual(self.c.guard_end("L1", {}, str(self.tmp / "missing.md"), "PASS"), "PASS")
        self.assertEqual(self.c.guard_end("L1", {}, None, "PASS"), "PASS")
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
