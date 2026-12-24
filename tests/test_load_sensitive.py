"""LOADLIST2: rule D in scripts/test_parallel.py takes ``module.Class.test`` ids of any tests module
from the "Load-sensitive list" item of JARVIS_ACTIVE_STATE.md, and only from that item. No test
module runs: the state file is a temp copy and the rule-D rerun is a fake subprocess."""

import argparse
import codecs
import contextlib
import importlib.util
import io
import os
import re
import subprocess
import sys
import tempfile
import tracemalloc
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
        # LOADSENS3B: an id inside a reason in parentheses (test_t4_alone) is not an entry
        self.assertEqual({"test_ui.RailSwitchTests.test_switching_cards_closes_a_then_opens_b",
                          "test_dfreply.LongMarkdownTests.test_a_50000_character_markdown_reply_renders_whole",
                          "test_bg_run_6g", "test_ui.PrePolishTests"},
                         tp.load_sensitive())

    def test_no_list_item_or_no_file_lists_nothing(self):
        self.state.write_text(STATE.replace("Load-sensitive list", "Other list"), encoding="utf-8")
        self.assertEqual(set(), tp.load_sensitive())
        self.state.unlink()
        self.assertEqual(set(), tp.load_sensitive())

    def report(self, test_id: str, returncode: int = 0):
        rule_d = []
        done = subprocess.CompletedProcess([], returncode, "", "Ran 1 test in 0.1s\n\nOK\n")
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
        self.assertNotIn("test_t4_alone", listed)   # LOADSENS3B: reason text, not an entry
        self.assertNotIn("test_t4_alone", out)
        for real in ("test_bg_run_6g", "test_ui.PrePolishTests", "test_ui.RailSwitchTests"):
            self.assertNotIn(f"matches no test: {real}", out)
        for unknown in ("test_nosuchmodule.K.test_x", "test_ui.NoSuchClass", "test_ui.RailSwitchTests.test_no_such_test"):
            with self.subTest(entry=unknown):
                listed, out = self.load_printed(f"- Load-sensitive list: `{unknown}`\n")
                self.assertEqual({unknown}, listed)
                self.assertIn(f"WARNING: load-sensitive entry matches no test: {unknown}\n", out)

    def test_neg_an_oversized_or_non_utf8_state_file_lists_nothing(self):
        self.state.write_bytes(b"note \xff\n- Load-sensitive list: `test_bg_run_6g`\n")   # not on the item's line
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(set(), tp.load_sensitive())
        self.assertIn("WARNING: load-sensitive list:", out.getvalue())
        self.state.write_text(STATE, encoding="utf-8")
        os.truncate(self.state, tp.STATE_CAP + 1)   # sparse, never a real large write
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(set(), tp.load_sensitive())

    def test_neg_reason_text_module_not_an_entry(self):
        listed, out = self.load_printed(
            "- Load-sensitive list: `test_ui.PrePolishTests` (related to `test_dfwin`; nested (see `test_dfreply`)"
            " still `test_bg_run_6g`), `test_live_stop` test_ui-related flakes, a test_dfwin mention and"
            " flaky test_task_chain-ish waits; `test_ui.RailSwitchTests` (open `test_browser_lifecycle`\n")
        # LOADSENS3RL: prose follows the module test_live_stop, so it is no entry and it ends the list
        self.assertEqual({"test_ui.PrePolishTests"}, listed)
        for word in ("test_dfwin", "test_dfreply", "test_bg_run_6g", "test_task_chain", "test_browser_lifecycle"):
            with self.subTest(word=word):
                self.assertNotIn(word, out)

    def test_neg_oversize_state_not_read(self):
        os.truncate(self.state, tp.STATE_CAP + 1)   # sparse, never a real large write
        out = io.StringIO()
        with mock.patch.object(Path, "open", side_effect=AssertionError("read")) as opened, \
                mock.patch.object(Path, "read_bytes", side_effect=AssertionError("read")), \
                mock.patch.object(Path, "read_text", side_effect=AssertionError("read")), \
                contextlib.redirect_stdout(out):
            self.assertEqual(set(), tp.load_sensitive())
        opened.assert_not_called()
        self.assertIn(f"over {tp.STATE_CAP}", out.getvalue())
        # a file that grows past the cap between stat and read is still refused after STATE_CAP + 1 bytes
        self.state.write_text(STATE, encoding="utf-8")
        grown = mock.MagicMock()
        body = STATE.encode("utf-8")   # a valid list: without the guard it would yield ids
        grown.__enter__.return_value.read.side_effect = lambda n=-1: (body + b" " * n)[:n]   # never unbounded
        out = io.StringIO()
        with mock.patch.object(Path, "open", return_value=grown), contextlib.redirect_stdout(out):
            self.assertEqual(set(), tp.load_sensitive())
        grown.__enter__.return_value.read.assert_called_once_with(tp.STATE_CAP + 1)
        self.assertIn(f"over {tp.STATE_CAP} bytes", out.getvalue())

    def test_entry_with_trailing_period_kept(self):
        for text, expected in (("test_ui.RailSwitchTests.test_switching_cards_closes_a_then_opens_b.",
                                {"test_ui.RailSwitchTests.test_switching_cards_closes_a_then_opens_b"}),
                               ("test_ui.PrePolishTests, test_bg_run_6g.", {"test_ui.PrePolishTests", "test_bg_run_6g"}),
                               ("`test_bg_run_6g`. Then `scripts/test_parallel.py` reruns it.", {"test_bg_run_6g"})):
            with self.subTest(text=text):
                listed, out = self.load_printed(f"- Load-sensitive list: {text}\n")
                self.assertEqual(expected, listed)
                self.assertNotIn("matches no test", out)

    def test_neg_missing_state_file_warns_in_ascii(self):
        # stat() words a missing file in the Windows display language; a runner log is read as UTF-8
        self.state.unlink(missing_ok=True)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(set(), tp.load_sensitive())
        self.assertIn("not readable ([Errno 2] No such file or directory", out.getvalue())

    def test_neg_vanished_test_file_no_raise(self):
        real_read_text = Path.read_text

        def vanished(path, *args, **kwargs):
            if path.name == "test_bg_run_6g.py":
                raise FileNotFoundError(2, "removed", str(path))
            return real_read_text(path, *args, **kwargs)

        with mock.patch.object(Path, "read_text", vanished):
            listed, out = self.load_printed("- Load-sensitive list: `test_bg_run_6g`, `test_ui.PrePolishTests`\n")
        self.assertEqual({"test_bg_run_6g", "test_ui.PrePolishTests"}, listed)
        self.assertIn("WARNING: load-sensitive entry not validated: test_bg_run_6g (", out)
        self.assertNotIn("matches no test", out)


RAIL = "test_ui.RailSwitchTests.test_switching_cards_closes_a_then_opens_b"
GAUGES = "test_ui.PrePolishTests.test_the_gauges_show_the_kernel_s_figures_or_nothing_at_all"
TYPOGRAPHY = "test_ui.TypographyTests.test_normal_launch_path_is_clean"
BROWSER = "test_browser_lifecycle.FailClosedTests.test_a_refusal_the_browser_will_not_acknowledge_destroys_the_tab"
GLIDE = "test_ui.ConversationUxTests.test_a_new_reply_glides_once_to_the_end_and_idle_does_not_move"
SCROLL = "test_ui.ConversationSurfaceTests.test_conversation_scrolling_keeps_the_reading_position"
GUI_THREAD = "test_ui.AuthorityTests.test_background_work_does_not_block_the_gui_thread"
RUNNERS = "test_task_chain.DriverConcurrencyTests.test_two_runners_never_duplicate_a_step_task"
MARKDOWN = "test_dfreply.LongMarkdownTests.test_a_50000_character_markdown_reply_renders_whole"
POWER_UP = "test_dfwin.WindowPowerV2Tests.test_the_power_up_ignites_the_core_then_unfolds_the_content"
SIGNAL = "test_live_stop.RaceTests.test_11_a_simultaneous_signal_and_completion_finalize_once"

# the 33 recorded versions of the list in JARVIS_ACTIVE_STATE.md hold 11 different texts, oldest first
RECORDED = (
    # 2 version(s), first 707fd41
    """- Load-sensitive list (RUNBOOK rule D; only the orchestrator edits):
  `test_ui.RailSwitchTests.test_switching_cards_closes_a_then_opens_b` and
  `test_ui.PrePolishTests.test_the_gauges_show_the_kernel_s_figures_or_nothing_at_all`
  (both hardened, stable under 14 CPU hogs) and
  `test_ui.TypographyTests.test_normal_launch_path_is_clean`.
""",
    # 2 version(s), first 2146598
    """- Load-sensitive list (RUNBOOK rule D; only the orchestrator edits):
  `test_ui.RailSwitchTests.test_switching_cards_closes_a_then_opens_b` and
  `test_ui.PrePolishTests.test_the_gauges_show_the_kernel_s_figures_or_nothing_at_all`
  (both hardened, stable under 14 CPU hogs). `TypographyTests.test_normal_launch_path_is_clean`
  left the list: its cause (catalog threads emitting into a deleted Bridge) is
  fixed in `Bridge._deliver`; 0/30 simultaneous launches fail (was 9/30).
""",
    # 5 version(s), first 2eb095b
    """- Load-sensitive list (RUNBOOK rule D; only the orchestrator edits):
  `test_ui.RailSwitchTests.test_switching_cards_closes_a_then_opens_b` and
  `test_ui.PrePolishTests.test_the_gauges_show_the_kernel_s_figures_or_nothing_at_all`.
""",
    # 1 version(s), first 22823d6
    """- Load-sensitive list (RUNBOOK rule D; only the orchestrator edits):
  `test_ui.RailSwitchTests.test_switching_cards_closes_a_then_opens_b`,
  `test_ui.PrePolishTests.test_the_gauges_show_the_kernel_s_figures_or_nothing_at_all`
  and
  `test_browser_lifecycle.FailClosedTests.test_a_refusal_the_browser_will_not_acknowledge_destroys_the_tab`
  (orchestrator 2026-10-08: CDP timing under load; passes alone 3/3; follow-up
  F-bl makes its wait event-driven). `scripts/test_parallel.py` reruns only
  `test_ui` ids itself; rule D for the others is applied by hand.
""",
    # 4 version(s), first 2adf1bb
    """- Load-sensitive list (RUNBOOK rule D; only the orchestrator edits):
  `test_ui.RailSwitchTests.test_switching_cards_closes_a_then_opens_b`,
  `test_ui.PrePolishTests.test_the_gauges_show_the_kernel_s_figures_or_nothing_at_all`
  and
  `test_browser_lifecycle.FailClosedTests.test_a_refusal_the_browser_will_not_acknowledge_destroys_the_tab`
  (orchestrator 2026-10-08: CDP timing under load; passes alone 3/3; follow-up
  F-bl makes its wait event-driven),
  `test_ui.ConversationUxTests.test_a_new_reply_glides_once_to_the_end_and_idle_does_not_move`
  and
  `test_ui.ConversationSurfaceTests.test_conversation_scrolling_keeps_the_reading_position`
  (orchestrator 2026-10-08: scroll-animation timing under load; pass alone;
  follow-up F-sc makes their waits event-driven). `scripts/test_parallel.py`
  reruns only `test_ui` ids itself; rule D for the others is applied by hand.
""",
    # 4 version(s), first 91313eb
    """- Load-sensitive list (RUNBOOK rule D; only the orchestrator edits):
  `test_ui.RailSwitchTests.test_switching_cards_closes_a_then_opens_b`,
  `test_ui.PrePolishTests.test_the_gauges_show_the_kernel_s_figures_or_nothing_at_all`
  and
  `test_browser_lifecycle.FailClosedTests.test_a_refusal_the_browser_will_not_acknowledge_destroys_the_tab`
  (orchestrator 2026-10-08: CDP timing under load; passes alone 3/3; follow-up
  F-bl makes its wait event-driven),
  `test_ui.ConversationUxTests.test_a_new_reply_glides_once_to_the_end_and_idle_does_not_move`
  and
  `test_ui.ConversationSurfaceTests.test_conversation_scrolling_keeps_the_reading_position`
  (orchestrator 2026-10-08: scroll-animation timing under load; pass alone;
  follow-up F-sc makes their waits event-driven),
  `test_ui.AuthorityTests.test_background_work_does_not_block_the_gui_thread`
  (orchestrator 2026-10-10: GUI-thread SQLite commit + WAL checkpoint takes
  0.03 s alone, 0.57 s only under full-suite disk load; follow-up F-gt (T2,
  memory.py/bridge save order, V2.1): move the user-turn save and checkpoint
  off the GUI thread). `scripts/test_parallel.py`
  reruns only `test_ui` ids itself; rule D for the others is applied by hand.
""",
    # 3 version(s), first 8ebe7e3
    """- Load-sensitive list (RUNBOOK rule D; only the orchestrator edits):
  `test_ui.RailSwitchTests.test_switching_cards_closes_a_then_opens_b`,
  `test_ui.PrePolishTests.test_the_gauges_show_the_kernel_s_figures_or_nothing_at_all`
  and
  `test_browser_lifecycle.FailClosedTests.test_a_refusal_the_browser_will_not_acknowledge_destroys_the_tab`
  (orchestrator 2026-10-08: CDP timing under load; passes alone 3/3; follow-up
  F-bl makes its wait event-driven),
  `test_ui.ConversationUxTests.test_a_new_reply_glides_once_to_the_end_and_idle_does_not_move`
  and
  `test_ui.ConversationSurfaceTests.test_conversation_scrolling_keeps_the_reading_position`
  (orchestrator 2026-10-08: scroll-animation timing under load; pass alone;
  follow-up F-sc makes their waits event-driven),
  `test_ui.AuthorityTests.test_background_work_does_not_block_the_gui_thread`
  (orchestrator 2026-10-10: GUI-thread SQLite commit + WAL checkpoint takes
  0.03 s alone, 0.57 s only under full-suite disk load; follow-up F-gt (T2,
  memory.py/bridge save order, V2.1): move the user-turn save and checkpoint
  off the GUI thread),
  `test_task_chain.DriverConcurrencyTests.test_two_runners_never_duplicate_a_step_task`
  (orchestrator G6TCFLAKE 2026-10-11: one runner died on CI shard 3/4, run
  38093652961, test 26.6 s there vs 1.3 s locally; a runner whose write waits
  past the store's 5 s busy timeout raises `database is locked` out of
  `run_chain`; the test now puts each runner's traceback in its failure
  message). `scripts/test_parallel.py`
  reruns only `test_ui` ids itself; rule D for the others is applied by hand.
""",
    # 6 version(s), first 84363d9
    """- Load-sensitive list (RUNBOOK rule D; only the orchestrator edits):
  `test_ui.RailSwitchTests.test_switching_cards_closes_a_then_opens_b`,
  `test_ui.PrePolishTests.test_the_gauges_show_the_kernel_s_figures_or_nothing_at_all`
  and
  `test_browser_lifecycle.FailClosedTests.test_a_refusal_the_browser_will_not_acknowledge_destroys_the_tab`
  (orchestrator 2026-10-08: CDP timing under load; passes alone 3/3; follow-up
  F-bl makes its wait event-driven),
  `test_ui.ConversationUxTests.test_a_new_reply_glides_once_to_the_end_and_idle_does_not_move`
  and
  `test_ui.ConversationSurfaceTests.test_conversation_scrolling_keeps_the_reading_position`
  (orchestrator 2026-10-08: scroll-animation timing under load; pass alone;
  follow-up F-sc makes their waits event-driven),
  `test_ui.AuthorityTests.test_background_work_does_not_block_the_gui_thread`
  (orchestrator 2026-10-10: GUI-thread SQLite commit + WAL checkpoint takes
  0.03 s alone, 0.57 s only under full-suite disk load; follow-up F-gt (T2,
  memory.py/bridge save order, V2.1): move the user-turn save and checkpoint
  off the GUI thread),
  `test_task_chain.DriverConcurrencyTests.test_two_runners_never_duplicate_a_step_task`
  (orchestrator G6TCFLAKE 2026-10-11: one runner died on CI shard 3/4, run
  38093652961, test 26.6 s there vs 1.3 s locally; a runner whose write waits
  past the store's 5 s busy timeout raises `database is locked` out of
  `run_chain`; the test now puts each runner's traceback in its failure
  message),
  `test_bg_run_6g` (whole module; orchestrator G6BGFLAKE 2026-10-11:
  `test_t4_the_running_conversation_refuses_its_mutations_with_zero_writes`
  timed out its 10 s wait for the approval card on CI shard 4/4, run
  38109324177, test 15.3 s and module 74 s there vs 7 s locally; every test
  pauses a real worker thread, so all of them depend on timing. Its waits are now
  60 s and a timeout names its condition and the bridge state). `scripts/test_parallel.py`
  reruns only `test_ui` ids itself; rule D for the others is applied by hand.
""",
    # 1 version(s), first 6e1fec0
    """- Load-sensitive list (RUNBOOK rule D; only the orchestrator edits):
  `test_ui.RailSwitchTests.test_switching_cards_closes_a_then_opens_b`,
  `test_ui.PrePolishTests.test_the_gauges_show_the_kernel_s_figures_or_nothing_at_all`
  and
  `test_browser_lifecycle.FailClosedTests.test_a_refusal_the_browser_will_not_acknowledge_destroys_the_tab`
  (orchestrator 2026-10-08: CDP timing under load; passes alone 3/3; follow-up
  F-bl makes its wait event-driven),
  `test_ui.ConversationUxTests.test_a_new_reply_glides_once_to_the_end_and_idle_does_not_move`
  and
  `test_ui.ConversationSurfaceTests.test_conversation_scrolling_keeps_the_reading_position`
  (orchestrator 2026-10-08: scroll-animation timing under load; pass alone;
  follow-up F-sc makes their waits event-driven),
  `test_ui.AuthorityTests.test_background_work_does_not_block_the_gui_thread`
  (orchestrator 2026-10-10: GUI-thread SQLite commit + WAL checkpoint takes
  0.03 s alone, 0.57 s only under full-suite disk load; follow-up F-gt (T2,
  memory.py/bridge save order, V2.1): move the user-turn save and checkpoint
  off the GUI thread; Gate 6G C-7: it stays on this list only until F-gt
  lands in V2.1 and must not hide a real stall),
  `test_task_chain.DriverConcurrencyTests.test_two_runners_never_duplicate_a_step_task`
  (orchestrator G6TCFLAKE 2026-10-11: one runner died on CI shard 3/4, run
  38093652961, test 26.6 s there vs 1.3 s locally; a runner whose write waits
  past the store's 5 s busy timeout raises `database is locked` out of
  `run_chain`; the test now puts each runner's traceback in its failure
  message),
  `test_bg_run_6g` (whole module; orchestrator G6BGFLAKE 2026-10-11:
  `test_t4_the_running_conversation_refuses_its_mutations_with_zero_writes`
  timed out its 10 s wait for the approval card on CI shard 4/4, run
  38109324177, test 15.3 s and module 74 s there vs 7 s locally; every test
  pauses a real worker thread, so all of them depend on timing. Its waits are now
  60 s and a timeout names its condition and the bridge state). `scripts/test_parallel.py`
  reruns only `test_ui` ids itself; rule D for the others is applied by hand.
""",
    # 3 version(s), first 523eefb
    """- Load-sensitive list (RUNBOOK rule D; only the orchestrator edits):
  `test_ui.RailSwitchTests.test_switching_cards_closes_a_then_opens_b`,
  `test_ui.PrePolishTests.test_the_gauges_show_the_kernel_s_figures_or_nothing_at_all`
  and
  `test_browser_lifecycle.FailClosedTests.test_a_refusal_the_browser_will_not_acknowledge_destroys_the_tab`
  (orchestrator 2026-10-08: CDP timing under load; passes alone 3/3; follow-up
  F-bl makes its wait event-driven),
  `test_ui.ConversationUxTests.test_a_new_reply_glides_once_to_the_end_and_idle_does_not_move`
  and
  `test_ui.ConversationSurfaceTests.test_conversation_scrolling_keeps_the_reading_position`
  (orchestrator 2026-10-08: scroll-animation timing under load; pass alone;
  follow-up F-sc makes their waits event-driven),
  `test_ui.AuthorityTests.test_background_work_does_not_block_the_gui_thread`
  (orchestrator 2026-10-10: GUI-thread SQLite commit + WAL checkpoint takes
  0.03 s alone, 0.57 s only under full-suite disk load; follow-up F-gt (T2,
  memory.py/bridge save order, V2.1): move the user-turn save and checkpoint
  off the GUI thread; Gate 6G C-7: it stays on this list only until F-gt
  lands in V2.1 and must not hide a real stall),
  `test_task_chain.DriverConcurrencyTests.test_two_runners_never_duplicate_a_step_task`
  (orchestrator G6TCFLAKE 2026-10-11: one runner died on CI shard 3/4, run
  38093652961, test 26.6 s there vs 1.3 s locally; a runner whose write waits
  past the store's 5 s busy timeout raises `database is locked` out of
  `run_chain`; the test now puts each runner's traceback in its failure
  message),
  `test_bg_run_6g` (whole module; orchestrator G6BGFLAKE 2026-10-11:
  `test_t4_the_running_conversation_refuses_its_mutations_with_zero_writes`
  timed out its 10 s wait for the approval card on CI shard 4/4, run
  38109324177, test 15.3 s and module 74 s there vs 7 s locally; every test
  pauses a real worker thread, so all of them depend on timing. Its waits are now
  60 s and a timeout names its condition and the bridge state),
  `test_dfreply.LongMarkdownTests.test_a_50000_character_markdown_reply_renders_whole`
  and
  `test_dfwin.WindowPowerV2Tests.test_the_power_up_ignites_the_core_then_unfolds_the_content`
  (orchestrator 2026-10-13: render/animation timing under parallel lanes; pass alone).
  `scripts/test_parallel.py` reruns every listed `module.Class.test` id itself; rule D
  for whole-module entries is applied by hand.
""",
    # 2 version(s), first ecb4650
    """- Load-sensitive list (RUNBOOK rule D; only the orchestrator edits):
  `test_ui.RailSwitchTests.test_switching_cards_closes_a_then_opens_b`,
  `test_ui.PrePolishTests.test_the_gauges_show_the_kernel_s_figures_or_nothing_at_all`
  and
  `test_browser_lifecycle.FailClosedTests.test_a_refusal_the_browser_will_not_acknowledge_destroys_the_tab`
  (orchestrator 2026-10-08: CDP timing under load; passes alone 3/3; follow-up
  F-bl makes its wait event-driven),
  `test_ui.ConversationUxTests.test_a_new_reply_glides_once_to_the_end_and_idle_does_not_move`
  and
  `test_ui.ConversationSurfaceTests.test_conversation_scrolling_keeps_the_reading_position`
  (orchestrator 2026-10-08: scroll-animation timing under load; pass alone;
  follow-up F-sc makes their waits event-driven),
  `test_ui.AuthorityTests.test_background_work_does_not_block_the_gui_thread`
  (orchestrator 2026-10-10: GUI-thread SQLite commit + WAL checkpoint takes
  0.03 s alone, 0.57 s only under full-suite disk load; follow-up F-gt (T2,
  memory.py/bridge save order, V2.1): move the user-turn save and checkpoint
  off the GUI thread; Gate 6G C-7: it stays on this list only until F-gt
  lands in V2.1 and must not hide a real stall),
  `test_task_chain.DriverConcurrencyTests.test_two_runners_never_duplicate_a_step_task`
  (orchestrator G6TCFLAKE 2026-10-11: one runner died on CI shard 3/4, run
  38093652961, test 26.6 s there vs 1.3 s locally; a runner whose write waits
  past the store's 5 s busy timeout raises `database is locked` out of
  `run_chain`; the test now puts each runner's traceback in its failure
  message),
  `test_bg_run_6g` (whole module; orchestrator G6BGFLAKE 2026-10-11:
  `test_t4_the_running_conversation_refuses_its_mutations_with_zero_writes`
  timed out its 10 s wait for the approval card on CI shard 4/4, run
  38109324177, test 15.3 s and module 74 s there vs 7 s locally; every test
  pauses a real worker thread, so all of them depend on timing. Its waits are now
  60 s and a timeout names its condition and the bridge state),
  `test_dfreply.LongMarkdownTests.test_a_50000_character_markdown_reply_renders_whole`
  and
  `test_dfwin.WindowPowerV2Tests.test_the_power_up_ignites_the_core_then_unfolds_the_content`
  (orchestrator 2026-10-13: render/animation timing under parallel lanes; pass alone)
  and
  `test_live_stop.RaceTests.test_11_a_simultaneous_signal_and_completion_finalize_once`
  (orchestrator LOADSENS1 2026-11-15: CI took 49.7 s on a 10 s wait under load,
  INT-TESTSTR1-AFX; code unrelated).
  `scripts/test_parallel.py` reruns every listed `module.Class.test` id itself; rule D
  for whole-module entries is applied by hand.
""",
)
SIX = {RAIL, GAUGES, BROWSER, GLIDE, SCROLL, GUI_THREAD}
RECORDED_IDS = (
    {RAIL, GAUGES, TYPOGRAPHY}, {RAIL, GAUGES}, {RAIL, GAUGES}, {RAIL, GAUGES, BROWSER}, SIX - {GUI_THREAD}, SIX,
    SIX | {RUNNERS}, SIX | {RUNNERS, "test_bg_run_6g"}, SIX | {RUNNERS, "test_bg_run_6g"},
    SIX | {RUNNERS, "test_bg_run_6g", MARKDOWN, POWER_UP},
    SIX | {RUNNERS, "test_bg_run_6g", MARKDOWN, POWER_UP, SIGNAL})


class EntryStartTests(unittest.TestCase):
    """LOADSENS3RL: only the exact id an entry starts with counts; the rest is named on stderr."""

    def load(self, text: str):
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder) / "JARVIS_ACTIVE_STATE.md"
            state.write_text(text, encoding="utf-8")
            err = io.StringIO()
            with mock.patch.object(tp, "STATE", state), contextlib.redirect_stdout(io.StringIO()), \
                    contextlib.redirect_stderr(err):
                return tp.load_sensitive(), err.getvalue()

    def check(self, body: str, expected: set, named: str | None):
        with self.subTest(body=body):
            listed, err = self.load(f"- Load-sensitive list (rule D): {body}\n")
            self.assertEqual(expected, listed)
            if named is None:
                self.assertEqual("", err)
            else:
                self.assertRegex(err, r"\AWARNING: load-sensitive list: no exact id, ignored from here on: .+\n\Z")
                self.assertIn(named, err)

    def test_neg_reruns_only_test_ui_ids_itself_is_not_an_entry(self):
        prose = "`scripts/test_parallel.py` reruns only `test_ui` ids itself"
        self.check(prose, set(), "reruns only `test_ui` ids itself")
        self.check(f"`test_jobs.A.test_b` (reason). {prose}.", {"test_jobs.A.test_b"}, "reruns only `test_ui` ids")

    def test_neg_no_separator_after_reason_text_starts_an_entry(self):
        for sep in (",", ":", ".", ";", " and", ", and"):
            self.check(f"`test_jobs.A.test_b` slow under load{sep} `test_ui` ids rerun too",
                       {"test_jobs.A.test_b"}, "slow under load")
            self.check(f"`test_jobs.A.test_b` slow under load{sep} `test_ui`", {"test_jobs.A.test_b"}, "slow under load")
        for sep in (":", ".", ";", "", " (why)"):   # directly after the id: not a separator between entries
            self.check(f"`test_jobs.A.test_b`{sep} `test_ui` ids rerun too", {"test_jobs.A.test_b"}, "`test_ui` ids")
            self.check(f"`test_jobs.A.test_b`{sep} `test_ui`", {"test_jobs.A.test_b"}, "`test_ui`")

    def test_neg_a_whole_module_followed_by_prose_is_not_an_entry(self):
        for sep in (" (slow),", ",", " and", ", and", " (slow) and"):
            for prose in ("`test_ui` ids rerun too", "`test_ui` (all) ids rerun too", "`test_ui`: rerun too"):
                self.check(f"`test_jobs.A.test_b`{sep} {prose}", {"test_jobs.A.test_b"}, "`test_ui`")
        self.check("`test_ui` ids rerun too", set(), "`test_ui` ids")

    def test_a_whole_module_that_ends_its_entry_counts(self):
        for end in ("; rerun alone", ". Rerun alone", " (slow); rerun alone"):
            self.check(f"`test_jobs`{end}", {"test_jobs"}, "erun alone")

    def test_neg_an_entry_that_starts_with_prose_adds_nothing(self):
        self.check("flaky `test_ui`, `test_jobs`", set(), "flaky `test_ui`")
        self.check("(note) `test_ui`", set(), "`test_ui`")
        self.check("`test_jobs`, the `test_ui` ids and `test_dfwin`", {"test_jobs"}, "the `test_ui` ids")
        self.check("`test_jobs`, (see) `test_ui`", {"test_jobs"}, "`test_ui`")

    def test_neg_only_the_exact_form_of_an_id_counts(self):
        for body in ("test_ui-related", "test_ui.A.test_b.c", "test_ui/x", "test_ui.py/x", "`test_ui", "test_ui`",
                     "`test_ui ids`", "xtest_ui", "tests.test_ui", "test_ui(open", "`test_ui`)"):
            self.check(body, set(), body)

    def test_neg_an_unclosed_bracket_ends_the_list(self):
        self.check("`test_jobs.A` (open, `test_ui`, `test_dfwin`", {"test_jobs.A"}, "(open, `test_ui`")
        self.check("`test_jobs` (open, `test_ui`, `test_dfwin`", set(), "`test_jobs` (open, `test_ui`")

    def test_neg_an_extra_closing_bracket_in_a_reason_never_adds_an_id(self):
        for reason in ("(smile :), `test_ui`, etc)", "(a), `test_ui`, b) busy)", "(a) and `test_ui`, b) busy)",   # F1
                       "(1) slow, 2) busy), `test_ui`", "(a)), `test_ui`", "(a (b)), `test_ui`, c)",
                       "(a), `test_ui` (b), c)", "(a), `test_ui`, c), `test_dfwin` (open",
                       "(a),\n  `test_ui`,\n  b)", "(a), test_ui.A.test_x, b)", "(`\\)`), `test_ui`",
                       "(a), `test_ui`. Later prose, 1) here"):
            with self.subTest(reason=reason):
                listed, err = self.load(f"- Load-sensitive list: `test_a`, `test_jobs.A.test_b` {reason}.\n")
                self.assertEqual({"test_a", "test_jobs.A.test_b"}, listed)   # entries before the reason stay
                self.assertIn("test_ui", err)
                self.assertIn('extra ")"', err)

    def test_neg_an_extra_closing_bracket_in_the_header_lists_nothing(self):
        for item in ("(smile :): `test_ui`, etc): `test_jobs`", "(rule D): `test_jobs` (smile :), `test_ui`, etc)"):
            with self.subTest(item=item):
                listed, err = self.load(f"- Load-sensitive list {item}\n")
                self.assertEqual(set(), listed)
                self.assertIn("`test_ui`", err)
                self.assertIn('extra ")"', err)

    def test_neg_an_extra_closing_bracket_does_not_turn_prose_into_a_module_entry(self):
        listed, _ = self.load("- Load-sensitive list: `test_ui` (all) ids rerun too, etc)\n")
        self.assertEqual(set(), listed)

    def refused(self, form: str, text: str, expected: set, named: str = "test_ui"):
        """``text`` lists exactly ``expected``; the text that lists nothing is named on stderr."""
        with self.subTest(form=form):
            listed, err = self.load(text)
            self.assertEqual(expected, listed)
            self.assertIn(named, err)

    def test_neg_a_line_that_may_end_the_item_never_hides_a_bracket(self):   # PSRBFIX2 F1 a
        self.refused("review a", "- Load-sensitive list: test_jobs.A.test_b (smile :), test_ui,\n#123 is still open).\n",
                     {"test_jobs.A.test_b"})
        for line in ("* b) x", "+ b) x", "1. b) x", "2) x", "  - b) x", "  ## b) x", "> b) x", "| b) x |", "```", "~~~",
                     "---", "===", "\n  b) x", "\n\tb) x"):
            self.refused(repr(line), f"- Load-sensitive list: test_jobs.A.test_b (smile :), test_ui,\n{line}\n",
                         {"test_jobs.A.test_b"})
        self.refused("lone CR", "- Load-sensitive list: test_jobs.A.test_b (smile :), test_ui,\r* b) x\n",
                     {"test_jobs.A.test_b"})

    def test_neg_a_bracket_that_code_or_a_comment_may_hide_never_adds_an_id(self):   # PSRBFIX2 F1 b
        for reason in ("(example `foo), test_ui, bar` is incomplete)", "(example `foo), test_ui, bar` is incomplete",
                       "(``foo`), test_ui, bar`` x)", "(a \\), test_ui, b)", "(a \\), test_ui, (b)", "(a <!-- ), test_ui, --> b)",
                       "(\\`a), test_ui, b\\`)", "(`a), test_ui, b"):
            self.refused(reason, f"- Load-sensitive list: test_jobs.A.test_b {reason}\n", {"test_jobs.A.test_b"})

    def test_an_entry_swallowed_by_an_unclear_bracket_is_never_silent(self):
        self.refused("swallowed", "- Load-sensitive list: test_a.B (`a(`), test_ui, (`)`)\n", {"test_a.B"}, "unclear where")

    def test_neg_an_id_inside_a_longer_word_or_phrase_is_no_entry(self):   # PSRBFIX2 F1 c and d
        for body in ("test_ui and/or its classes are excluded.", "test_ui().run()", "test_ui.PrePolishTests::test_x",
                     "test_ui and its classes", "test_ui and test_jobs ids", "test_ui/x, others",
                     "test_ui (x).run()", "test_ui.A.test_b().run()", "test_ui (x)::test_y", "test_ui.A ::test_x",
                     "`test_ui`s, others", "test_ui.A:test_b", "test_ui;x", "test_ui and"):
            self.refused(body, f"- Load-sensitive list: {body}\n", set())

    def load_with_output(self, text: str):
        with tempfile.TemporaryDirectory() as folder:
            state, out = Path(folder) / "JARVIS_ACTIVE_STATE.md", io.StringIO()
            state.write_bytes(text.encode())
            with mock.patch.object(tp, "STATE", state), contextlib.redirect_stdout(out), \
                    contextlib.redirect_stderr(out):
                return tp.load_sensitive(), out.getvalue()

    def refused_lines(self, form: str, text: str, numbers: str):
        """``text`` gives no id and exactly one warning line, which names the item lines ``numbers``."""
        with self.subTest(form=form):
            listed, out = self.load_with_output(text)
            self.assertEqual(set(), listed)
            self.assertRegex(out, r"\AWARNING: load-sensitive list: [^\n]+; 0 ids\n\Z")
            self.assertIn(f"item lines: {numbers};", out)

    def test_neg_an_example_before_the_real_item_lists_nothing(self):   # PSRBFIX3 F1
        example = "- Load-sensitive list: `test_ui`.\n"
        for form, before, after in (
                ("a", "~~~\n    ~~~\n", "~~~\n"), ("b", "```\n\t```\n", "```\n"), ("c", "    ~~~\n\n~~~\n", "~~~\n"),
                ("d", "<pre>\n", "</pre>\n"), ("e", "<textarea>\n", "</textarea>\n"), ("f", "<div>\n", "</div>\n"),
                ("plain tildes", "~~~\n", "~~~\n"), ("plain backticks", "```\n", "```\n"),
                ("comment", "<!--\n", "-->\n"), ("script", "<script>\n", "</script>\n"),
                ("details", "<details>\n\n", "</details>\n"), ("no block", "", "")):
            first = before.count("\n") + 1
            second = first + after.count("\n") + 2   # RECORDED[-1] starts with its item line; one blank line between
            self.refused_lines(form, f"{before}{example}{after}\n{RECORDED[-1]}", f"{first}, {second}")

    def test_neg_a_second_item_line_anywhere_lists_nothing(self):   # PSRBFIX3 F1
        real = "- Load-sensitive list: test_jobs.\n"
        self.refused_lines("after", f"{real}- other\n```\n- Load-sensitive list: test_ui.\n```\n", "1, 4")
        self.refused_lines("same item twice", real + real, "1, 2")
        self.refused_lines("three", real * 3, "1, 2, 3")
        self.refused_lines("CR line ends", "- Load-sensitive list: test_ui.\r- Load-sensitive list: test_jobs.\r", "1, 2")
        for copy in ("    - Load", "\t- Load", "> - Load", "* Load", "+ Load", "-  Load", "1. Load"):
            self.refused_lines(repr(copy), f"{copy}-sensitive list: test_ui.\n{real}", "1, 2")

    def test_neg_no_item_line_at_the_start_of_a_line_lists_nothing(self):   # PSRBFIX3 F1
        self.refused_lines("empty file", "", "none")
        self.refused_lines("prose", "The Load-sensitive list: test_ui.\n", "none")
        self.refused_lines("indented", "    - Load-sensitive list: test_ui.\n", "1")
        self.refused_lines("quoted", "> - Load-sensitive list: test_ui.\n", "1")

    def test_exactly_one_item_line_counts_whatever_stands_before_it(self):   # PSRBFIX3 F1
        for before in ("<!-- one line -->\n", "```\n", "~~~\nx\n~~~\n", "<div>\n", "See the Load-sensitive list.\n"):
            with self.subTest(before=before):
                self.assertEqual(({"test_jobs"}, ""), self.load(before + "- Load-sensitive list: test_jobs.\n"))

    def test_neg_a_paragraph_after_the_item_lists_nothing(self):   # PSRBFIX2 F1 e
        for gap in ("\n", "\n\n", "  \n", "\r\n"):
            for head in ("- Load-sensitive list:\n", "- Load-sensitive list: test_jobs,\n"):
                with self.subTest(gap=gap, head=head):
                    self.assertEqual({"test_jobs"} if "jobs" in head else set(), self.load(f"{head}{gap}test_ui.\n")[0])
        self.check("test_a.B (why), test_jobs.\n\nLater (prose), test_ui", {"test_a.B", "test_jobs"}, None)
        self.refused("indented", "- Load-sensitive list:\n\n  test_ui.\n", set())

    def test_a_balanced_bracket_in_a_code_span_keeps_the_later_entries(self):
        self.check("`test_a.B` (calls `run()`), `test_jobs`.", {"test_a.B", "test_jobs"}, None)

    def test_neg_a_nul_byte_refuses_the_file(self):   # PSRBFIX2 F3
        for text in ("- Load-sensitive list: test_ui \0, test_jobs\n", "\0\n- Load-sensitive list: test_ui\n"):
            with self.subTest(text=text), tempfile.TemporaryDirectory() as folder:
                state, out = Path(folder) / "state.md", io.StringIO()
                state.write_bytes(text.encode())
                with mock.patch.object(tp, "STATE", state), contextlib.redirect_stdout(out):
                    self.assertEqual(set(), tp.load_sensitive())
                self.assertIn("holds a NUL byte", out.getvalue())

    def load_bytes(self, raw: bytes):
        with tempfile.TemporaryDirectory() as folder:
            state, out = Path(folder) / "state.md", io.StringIO()
            state.write_bytes(raw)
            with mock.patch.object(tp, "STATE", state), contextlib.redirect_stdout(out), \
                    contextlib.redirect_stderr(out):
                return tp.load_sensitive(), out.getvalue()

    def test_neg_bom_does_not_hide_the_first_item(self):   # LOADSENS4 F1
        listed, out = self.load_bytes(codecs.BOM_UTF8 + b"- Load-sensitive list: test_bg_run_6g.\nExample only:\n"
                                      b"- Load-sensitive list: test_ui.\n")
        self.assertEqual(set(), listed)
        self.assertIn("item lines: 1, 3;", out)

    def test_bom_before_a_single_item(self):   # LOADSENS4 F1
        listed, out = self.load_bytes(codecs.BOM_UTF8 + b"- Load-sensitive list: test_bg_run_6g, `test_ui.PrePolishTests`.\n")
        self.assertEqual({"test_bg_run_6g", "test_ui.PrePolishTests"}, listed)
        self.assertNotIn("WARNING", out)

    def test_neg_not_utf8_file_lists_nothing(self):   # LOADSENS4, CLREV F1: the bad byte is on no item's line
        for raw in (b"note \xff\n- Load-sensitive list: `test_bg_run_6g`.\n",
                    b"- Load-sensitive list: `test_bg_run_6g`.\n- next \xc3\n",
                    codecs.BOM_UTF8 + b"note \xff\n- Load-sensitive list: `test_bg_run_6g`.\n",
                    codecs.BOM_UTF16_LE + "- Load-sensitive list: `test_bg_run_6g`.\n".encode("utf-16-le")):
            with self.subTest(raw=raw[:20]):
                listed, out = self.load_bytes(raw)
                self.assertEqual(set(), listed)
                self.assertIn("not readable", out)

    def test_neg_wrapped_dotted_id_names_no_module(self):   # LOADSENS4 F7
        name = GAUGES.partition(".")[2]
        for body in (f"test_ui.\n  {name}", f"test_ui.\n  {name}.", "test_ui.\n  PrePolishTests",
                     "test_ui.PrePolishTests.\n  test_x", "test_ui.PrePolishTests\n  .test_x", f"test_ui\n  .{name}",
                     f"`test_ui`.\n  {name}", "`test_ui.PrePolishTests`\n  .test_x", f"`test_ui.\n  {name}`",
                     f"test_ui (slow).\n  {name}", "test_ui.\n  (slow) PrePolishTests"):
            self.check(body, set(), "test_ui")
            self.check(f"`test_jobs.A.test_b` (why), {body}", {"test_jobs.A.test_b"}, "test_ui")

    def test_a_period_that_ends_the_sentence_keeps_the_entry(self):   # LOADSENS4 F7, the other side
        self.check("test_jobs.A, test_ui.", {"test_jobs.A", "test_ui"}, None)
        for body in ("`test_ui`. Rerun alone", "`test_ui`.\n  `scripts/test_parallel.py` reruns it",
                     "test_ui (slow). Rerun alone"):
            self.check(body, {"test_ui"}, "erun")

    def test_a_definition_is_read_from_its_own_line_only(self):   # LOADSENS4 F9: "\s*" ran over every blank line
        self.assertIsNone(tp._DEFINITION.match("\n\nclass A:"))
        self.assertEqual([("class", "A"), ("def", "test_x"), ("def", "test_y")], tp._DEFINITION.findall(
            "\n\nclass A:\n\n    def test_x(self): pass\n \n\tdef test_y(self): pass\n"))

    def test_neg_unmatched_opening_brackets_keep_one_buffer(self):   # PSRBFIX2 F2
        item = "test_a.B " + "(" * 200_000 + ", test_ui"
        tracemalloc.start()
        try:
            flat = tp._mark_reasons(item, False)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertTrue(flat == (item, False, False))   # no 200000-character message
        self.assertLess(peak, 4 * len(item))   # a list per bracket took over 100 bytes each

    def check_modules(self, ids: str, **patches):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "test_a.py").write_text("class A:\n    def test_x(self): pass\nclass B: pass\n")
            state, out = Path(folder) / "state.md", io.StringIO()
            state.write_text(f"- Load-sensitive list: {ids}.\n", encoding="utf-8")
            with mock.patch.object(tp, "STATE", state), mock.patch.object(tp, "TESTS", Path(folder)), \
                    mock.patch.multiple(Path, **patches), contextlib.redirect_stdout(out):
                return tp.load_sensitive(), out.getvalue()

    def test_neg_a_path_check_that_raises_is_a_warning(self):   # PSRBFIX2 F4
        def too_long(path):
            raise OSError(36, "File name too long")
        listed, out = self.check_modules("test_a.A", is_file=too_long)
        self.assertEqual({"test_a.A"}, listed)
        self.assertIn("entry not validated: test_a.A", out)
        self.assertNotIn("matches no test", out)

    def test_each_module_is_read_once_however_many_entries_name_it(self):   # PSRBFIX2 F5
        reads, real = [], Path.read_text

        def counted(path, *args, **kwargs):
            reads.append(path.name)
            return real(path, *args, **kwargs)
        listed, out = self.check_modules("test_a, test_a.A, test_a.A.test_x, test_a.B, test_a.C, test_no.A, test_no.B",
                                         read_text=counted)
        self.assertEqual(7, len(listed))
        self.assertEqual(["test_a.py"], reads)
        self.assertEqual(["test_a.C", "test_no.A", "test_no.B"], re.findall(r"matches no test: (\S+)", out))

    def test_neg_a_header_without_a_colon_lists_nothing(self):
        listed, err = self.load("- Load-sensitive list `test_ui`\n")
        self.assertEqual(set(), listed)
        self.assertIn("- Load-sensitive list `test_ui`", err)

    def test_entries_in_every_separator_form_count_without_a_warning(self):
        self.check("`test_a`, test_b.C and `test_c.D.test_e` (why, `test_ui`: and (nested)), and `test_f`(x),\n"
                   "  `test_g`.", {"test_a", "test_b.C", "test_c.D.test_e", "test_f", "test_g"}, None)

    def test_the_recorded_forms_give_exactly_their_entries(self):
        self.assertEqual(len(RECORDED), len(RECORDED_IDS))
        for number, (text, expected) in enumerate(zip(RECORDED, RECORDED_IDS)):
            with self.subTest(form=number):
                self.assertEqual(expected, self.load(text)[0])

    def test_todays_list_gives_the_same_11_real_entries_as_before(self):
        # RECORDED[-1] is the list of 2026-12-22 word for word, frozen: the orchestrator edits the live file.
        # The old parser added a 12th id, test_t4_..., that stands only inside a bracketed reason
        self.assertIn("`test_t4_the_running_conversation_refuses_its_mutations_with_zero_writes`", RECORDED[-1])
        self.assertEqual({
            "test_bg_run_6g",
            "test_browser_lifecycle.FailClosedTests.test_a_refusal_the_browser_will_not_acknowledge_destroys_the_tab",
            "test_dfreply.LongMarkdownTests.test_a_50000_character_markdown_reply_renders_whole",
            "test_dfwin.WindowPowerV2Tests.test_the_power_up_ignites_the_core_then_unfolds_the_content",
            "test_live_stop.RaceTests.test_11_a_simultaneous_signal_and_completion_finalize_once",
            "test_task_chain.DriverConcurrencyTests.test_two_runners_never_duplicate_a_step_task",
            "test_ui.AuthorityTests.test_background_work_does_not_block_the_gui_thread",
            "test_ui.ConversationSurfaceTests.test_conversation_scrolling_keeps_the_reading_position",
            "test_ui.ConversationUxTests.test_a_new_reply_glides_once_to_the_end_and_idle_does_not_move",
            "test_ui.PrePolishTests.test_the_gauges_show_the_kernel_s_figures_or_nothing_at_all",
            "test_ui.RailSwitchTests.test_switching_cards_closes_a_then_opens_b",
        }, self.load(RECORDED[-1])[0])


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
