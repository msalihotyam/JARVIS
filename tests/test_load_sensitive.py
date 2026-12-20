"""LOADLIST2: rule D in scripts/test_parallel.py takes ``module.Class.test`` ids of any tests module
from the "Load-sensitive list" item of JARVIS_ACTIVE_STATE.md, and only from that item. No test
module runs: the state file is a temp copy and the rule-D rerun is a fake subprocess."""

import argparse
import contextlib
import importlib.util
import io
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_SPEC = importlib.util.spec_from_file_location(
    "test_parallel", Path(__file__).resolve().parents[1] / "scripts" / "test_parallel.py")
tp = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(tp)

STATE = """# State

Notes mention `test_ui.Elsewhere.test_before_the_list` here.

## Decisions

- Load-sensitive list (RUNBOOK rule D; only the orchestrator edits):
  `test_ui.RailSwitchTests.test_switching_cards_closes_a_then_opens_b`,
  `test_dfreply.LongMarkdownTests.test_a_50000_character_markdown_reply_renders_whole`
  (reason), `test_bg_run_6g` (whole module; `test_t4_alone` named in the reason),
  `test_ui.PrePolishTests` (whole class); `scripts/test_parallel.py` reruns them.
- Next bullet names `test_dfwin.Other.test_after_the_list` and is not listed.

## Next
`test_ui.Later.test_in_another_section`
"""


def failed_run(test_id: str):
    module, cls, name = test_id.split(".")
    output = (f"FAIL: {name} (tests.{test_id})\n" + "-" * 70 + "\nAssertionError: slow\n\n"
              + "-" * 70 + "\nRan 1 test in 0.1s\n\nFAILED (failures=1)\n")
    return tp.Result(None, [sys.executable, "-m", "unittest", f"tests.{module}"], 1, output, 0.1)


class LoadSensitiveTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.state = Path(folder.name) / "JARVIS_ACTIVE_STATE.md"
        self.state.write_text(STATE, encoding="utf-8")
        patch = mock.patch.object(tp, "STATE", self.state)
        patch.start()
        self.addCleanup(patch.stop)

    def test_only_entries_inside_the_list_item_count_for_any_module(self):
        # LOADSENS2: module and class entries count too; a path such as scripts/test_parallel.py does not
        self.assertEqual({"test_ui.RailSwitchTests.test_switching_cards_closes_a_then_opens_b",
                          "test_dfreply.LongMarkdownTests.test_a_50000_character_markdown_reply_renders_whole",
                          "test_bg_run_6g", "test_t4_alone", "test_ui.PrePolishTests"},
                         tp.load_sensitive())

    def test_no_list_item_or_no_file_lists_nothing(self):
        self.state.write_text(STATE.replace("Load-sensitive list", "Other list"), encoding="utf-8")
        self.assertEqual(set(), tp.load_sensitive())
        self.state.unlink()
        self.assertEqual(set(), tp.load_sensitive())

    def report(self, test_id: str, returncode: int = 0):
        rule_d = []
        done = subprocess.CompletedProcess([], returncode, "", "")
        with mock.patch.object(tp.subprocess, "run", return_value=done) as run, \
                mock.patch.object(tp, "worker_env", return_value={}), \
                contextlib.redirect_stdout(io.StringIO()):
            green = tp._report_failures([failed_run(test_id)], argparse.Namespace(no_rerun=False, python="py"),
                                        [], rule_d)
        return green, run, rule_d

    def test_a_listed_test_of_another_module_is_rerun_alone_from_its_own_module(self):
        test_id = "test_dfreply.LongMarkdownTests.test_a_50000_character_markdown_reply_renders_whole"
        green, run, rule_d = self.report(test_id)
        self.assertTrue(green)
        self.assertEqual(["py", "-m", "unittest", f"tests.{test_id}"], run.call_args.args[0])
        self.assertEqual([{"test": test_id, "alone": "PASS"}], rule_d)
        self.assertFalse(self.report(test_id, returncode=1)[0])   # fails alone too: red

    def test_a_listed_test_ui_id_still_qualifies(self):
        green, run, _ = self.report("test_ui.RailSwitchTests.test_switching_cards_closes_a_then_opens_b")
        self.assertTrue(green)
        self.assertEqual(1, run.call_count)

    def test_an_unlisted_or_merely_mentioned_test_blocks_without_a_rerun(self):
        for test_id in ("test_dfwin.Other.test_after_the_list", "test_ui.Elsewhere.test_before_the_list",
                        "test_dfreply.RailSwitchTests.test_switching_cards_closes_a_then_opens_b"):
            with self.subTest(test_id=test_id):
                green, run, rule_d = self.report(test_id)
                self.assertFalse(green)
                run.assert_not_called()
                self.assertEqual([], rule_d)


    def test_module_entry_excuses_its_tests(self):
        test_id = "test_bg_run_6g.BackgroundRunTests.test_any_name"
        green, run, rule_d = self.report(test_id)
        self.assertTrue(green)
        self.assertEqual(["py", "-m", "unittest", f"tests.{test_id}"], run.call_args.args[0])
        self.assertEqual([{"test": test_id, "alone": "PASS"}], rule_d)
        self.assertFalse(self.report(test_id, returncode=1)[0])   # one solo rerun, it fails: red

    def test_class_entry_excuses_its_tests(self):
        test_id = "test_ui.PrePolishTests.test_any_name"
        green, run, rule_d = self.report(test_id)
        self.assertTrue(green)
        self.assertEqual(1, run.call_count)
        self.assertEqual([{"test": test_id, "alone": "PASS"}], rule_d)
        self.assertFalse(self.report(test_id, returncode=1)[0])

    def test_neg_unlisted_module_not_excused(self):
        for test_id in ("test_bg_run_6gx.BackgroundRunTests.test_x",      # module name prefix only
                        "test_dfwin.BackgroundRunTests.test_x",           # listed class name, other module
                        "test_ui.PrePolishTestsX.test_x",                 # class name prefix only
                        "test_ui.OtherTests.test_x",                      # module of class entries only
                        "test_parallel.Any.test_x"):                      # only inside a path
            with self.subTest(test_id=test_id):
                green, run, rule_d = self.report(test_id)
                self.assertFalse(green)
                run.assert_not_called()
                self.assertEqual([], rule_d)

    def load_printed(self, text: str):
        self.state.write_text(text, encoding="utf-8")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            return tp.load_sensitive(), out.getvalue()

    def test_neg_unknown_entry_warns(self):
        listed, out = self.load_printed(STATE)
        self.assertIn("test_t4_alone", listed)
        self.assertIn("WARNING: load-sensitive entry matches no test: test_t4_alone\n", out)
        for real in ("test_bg_run_6g", "test_ui.PrePolishTests", "test_ui.RailSwitchTests"):
            self.assertNotIn(f"matches no test: {real}", out)
        for unknown in ("test_nosuchmodule.K.test_x", "test_ui.NoSuchClass", "test_ui.RailSwitchTests.test_no_such_test"):
            with self.subTest(entry=unknown):
                listed, out = self.load_printed(f"- Load-sensitive list: `{unknown}`\n")
                self.assertEqual({unknown}, listed)
                self.assertIn(f"WARNING: load-sensitive entry matches no test: {unknown}\n", out)

    def test_neg_an_oversized_or_non_utf8_state_file_lists_nothing(self):
        self.state.write_bytes(b"- Load-sensitive list: `test_bg_run_6g` \xff\n")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(set(), tp.load_sensitive())
        self.assertIn("WARNING: load-sensitive list:", out.getvalue())
        self.state.write_text(STATE, encoding="utf-8")
        os.truncate(self.state, tp.STATE_CAP + 1)   # sparse, never a real large write
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(set(), tp.load_sensitive())


class RealStateListTests(unittest.TestCase):
    def test_the_state_file_lists_the_timing_tests_of_other_modules(self):
        listed = tp.load_sensitive()
        for test_id in ("test_browser_lifecycle.FailClosedTests.test_a_refusal_the_browser_will_not_acknowledge_destroys_the_tab",
                        "test_dfreply.LongMarkdownTests.test_a_50000_character_markdown_reply_renders_whole",
                        "test_dfwin.WindowPowerV2Tests.test_the_power_up_ignites_the_core_then_unfolds_the_content",
                        "test_ui.RailSwitchTests.test_switching_cards_closes_a_then_opens_b"):
            self.assertIn(test_id, listed)


class StateDocsRefreshTests(unittest.TestCase):
    """STATEDOCS2-PS: the refreshed bootstrap docs stay in today's shape (read-only, real files)."""

    def setUp(self):
        self.state = tp.STATE.read_text(encoding="utf-8")
        self.runbook = (tp.ROOT / "JARVIS_RUNBOOK.md").read_text(encoding="utf-8")

    def test_the_state_file_names_the_main_sha_it_was_last_refreshed_at(self):
        # the sha may wrap onto the next line; the value itself changes with every refresh, so only the form is pinned
        head = "\n".join(self.state.splitlines()[:6])
        self.assertRegex(head, r"last refreshed at main\s+[0-9a-f]{40}\b")

    def test_the_state_file_names_no_retired_integration_ids_or_o_ids(self):
        for stale in (r"INT(?:49|5\d)", r"INTCONV2", r"ea29fc7", r"\bO\d+\b"):
            with self.subTest(stale=stale):
                self.assertNotRegex(self.state, stale)

    def test_the_load_sensitive_item_ends_at_a_next_bullet_and_no_id_comes_from_outside_it(self):
        state = self.state.replace("\r\n", "\n")
        start = state.index("\n- Load-sensitive list") + 1
        end = state.find("\n- ", start)
        self.assertGreater(end, start, "the item must be followed by a '- ' bullet that ends it")
        self.assertNotIn("\n#", state[start:end], "a heading inside the item would end it early")
        item, listed = re.sub(r"\s+", " ", state[start:end]), tp.load_sensitive()
        self.assertGreaterEqual(len(listed), 4)
        for test_id in listed:
            self.assertIn(test_id, item)

    def test_the_runbook_dashboard_section_says_retired_and_keeps_no_update_rule(self):
        section = self.runbook.split("\n## Dashboard\n", 1)[1].split("\n## ", 1)[0]
        self.assertIn("do not update or stage `dev/dashboard/*`", section)
        for rule in ("UPDATE.md", "status.json"):
            with self.subTest(rule=rule):
                self.assertNotIn(rule, section)
        self.assertNotIn("dev/dashboard/UPDATE.md", self.runbook)


if __name__ == "__main__":
    unittest.main()
