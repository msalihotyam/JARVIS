"""VXBUDGET1: a live job runs with a counted number of model calls.

Every writer start and every review leaves one row in the run's own record before it runs; at the plan's
limit none starts. The harness is the one of ``tests.test_live_chain``: two small fake programs, really
started, offline, in a temp folder. Nothing here opens the start of a medium or large job.
"""

import types
from dataclasses import replace
from datetime import timedelta
from unittest.mock import Mock, patch

from jarvis import work_live_boot, work_ports, work_proc, work_provider
from jarvis.work_controls import Budget, Usage, budget_for
from jarvis.work_ledger import RunState
from jarvis.work_live_ports import LivePorts, Refused
from jarvis.work_plan import Refusal
from tests.test_live_chain import BLOCKER, NOW, RUN, TARGETS, Chain, Died


class Counted(Chain):
    def calls(self, limit):
        """The plan of the job with that many model calls."""
        self.plan = replace(self.plan, budgets=replace(self.plan.budgets, model_calls=limit))

    def count(self):
        return work_ports.model_calls(self.memory, RUN)

    def drive(self, wraps=True, *, cap="plan", budget=None, usage=None, blind=False):
        """As ``Chain.drive``, with the model-call limit handed over as ``work_proc`` does."""
        live, driven = self.live(), []
        self.assertIsInstance(live, LivePorts, live)
        cap = self.plan.budgets.model_calls if cap == "plan" else cap

        def deps(run_id, step):
            driven.append(step)
            given = live(run_id, step)
            return given if isinstance(given, Refused) else {**given, "model_call_cap": cap, **work_live_boot.boot_ports(
                self.memory, run_id, boot_id=self.boot, lease_path=self.root / "n6.lease", clock=lambda: NOW)}

        real = work_ports.build_ports

        def build(**given):
            ports, review = real(**given), live.review_of(driven[-1])
            ports.run_checks = review.wrap_checks(ports.run_checks)
            ports.regress = review.wrap_regress(ports.regress)
            if blind:  # the port that asks first is out of the way: the start itself has to refuse
                ports.budget_exhausted = lambda: False
            return ports

        self.core.project_drive = work_provider.project_drive(
            boot_id=self.boot, clock=lambda: NOW, lease=timedelta(minutes=10), granted_targets=TARGETS,
            usage=usage or (lambda run: work_proc.run_usage(self.root / "ledger.db", run)),
            quota_available=lambda: True, deps=deps,
            large_budget=work_proc.live_budget(self.plan, self.facts, "large") if budget is None else budget)
        with patch.object(work_ports, "build_ports", build):
            try:
                for one in work_provider.slice_steps()(self.core, RUN):
                    one()
            except work_provider.SliceNotAccepted as refused:
                return str(refused)
        return None

    def cut_writer(self):
        """Boot 1 dies while its writer runs: one model call is spent. Then the process of boot 2."""
        self.scenario(hang=True)
        self.on_sleep = lambda: self.die() if self.starts("claude") else None
        with self.assertRaises(Died):
            self.drive()
        self.end_programs()
        self.scenario()
        self.open("boot-2")
        self.core.recover_project_runs("boot-2", now=NOW)

    def proc_live(self, budget):
        """The ``_Live`` of the child with this job loaded; its ports and its mark are stand-ins."""
        pairs = {flag: str(self.root / "unused") for flag in work_proc._LIVE}
        pairs.update({"--db": str(self.root / "ledger.db"), "--run": RUN, "--boot": self.boot,
                      "--lease-dir": str(self.root / "work")})
        live = work_proc._Live(pairs, {})
        live._job, live.budget = (self.plan, self.brief, self.folder), budget
        live._ports = Mock(return_value={"worker": None, "run_check": None})
        live._mark = lambda _run: {"size": "small"}
        return live


class LiveBudgetNegativeTests(Counted):
    def test_neg_one_call_over_the_budget_is_refused(self):
        self.calls(1)
        self.approve()
        self.assertIsNotNone(self.drive())  # the writer is call 1 of 1: the review would be one over (F4)
        self.assertEqual((1, 0), (len(self.claude.started), len(self.codex.started)))
        self.assertEqual(1, self.count())
        self.assertIn(work_ports.CALLS_USED_UP + " (1 calls)", self.rows())
        self.assertIn(("review", False), self.gates())
        self.assert_nothing_delivered()
        self.assertIsNotNone(self.drive())  # and no later drive starts a program either
        self.assertEqual((1, 0, 1), (len(self.claude.started), len(self.codex.started), self.count()))

    def test_neg_a_budget_that_differs_from_the_plan_is_refused(self):
        self.approve()
        refused = self.drive(budget=Budget(4, 7200, 8))  # the plan says 9
        self.assertIn("conflicting model-call caps", str(refused))
        self.assertEqual((0, 0, 0), (len(self.claude.started), len(self.codex.started), self.count()))
        self.assert_nothing_delivered()
        step = types.SimpleNamespace(ordinal=1)
        for wrong in (Budget(4, 7200, 8), Budget(4, 7200, 10), types.SimpleNamespace(model_calls=9.0), None,
                      Refusal("too_large", "x")):
            with self.subTest(budget=wrong):
                live = self.proc_live(wrong)
                self.assertEqual({}, live.deps(RUN, step))
                self.assertTrue(live._reason.startswith("live: budget: the job's budget allows"), live._reason)
                self.assertIn("its plan 9", live._reason)
                live._ports.assert_not_called()

    def test_neg_a_restart_does_not_reset_the_count(self):
        self.calls(2)
        self.approve()
        self.cut_writer()
        self.assertEqual(1, self.count())  # read by the store of the new process
        self.assertEqual(1, work_proc.run_usage(self.root / "ledger.db", RUN).model_calls)
        self.assertIsNotNone(self.drive())  # the writer again is call 2 of 2; the review is refused
        # the log of the stand-in is kept over both boots: the cut start and this one, each counted once
        self.assertEqual((2, 0, 2), (len(self.starts("claude")), len(self.codex.started), self.count()))
        self.assertIn(work_ports.CALLS_USED_UP, self.rows())
        self.assert_nothing_delivered()

    def test_neg_at_the_limit_the_budget_port_stops_the_slice_before_the_writer(self):
        self.calls(1)
        self.approve()
        self.cut_writer()
        self.assertIsNotNone(self.drive(usage=lambda _run: Usage(sessions=0)))  # core's own count is out of the way
        self.assertEqual((1, 0, 1), (len(self.starts("claude")), len(self.codex.started), self.count()))  # no new start
        self.assertNotIn(work_ports.CALLS_USED_UP, self.rows())  # stopped as budget, not as a failed start
        self.assertIs(RunState.BLOCKED_BUDGET, self.memory.latest_work_run(RUN).state)

    def test_neg_a_writer_start_at_the_limit_is_refused(self):
        self.calls(1)
        self.approve()
        self.cut_writer()
        self.assertIsNotNone(self.drive(usage=lambda _run: Usage(sessions=0), blind=True))
        self.assertEqual((1, 0, 1), (len(self.starts("claude")), len(self.codex.started), self.count()))  # no new start
        self.assertIn(work_ports.CALLS_USED_UP + " (1 calls)", self.rows())
        self.assert_nothing_delivered()

    def test_neg_a_record_that_cannot_be_read_counts_as_spent(self):
        row = types.SimpleNamespace
        for rows in ([row(payload_json="[1]")], [row(payload_json="{half")], [row(payload_json=None)]):
            with self.subTest(rows=rows):
                self.assertIsNone(work_ports.model_calls(types.SimpleNamespace(work_events=lambda _run: rows), RUN))
        self.assertIsNone(work_ports.model_calls(types.SimpleNamespace(work_events=Mock(side_effect=OSError)), RUN))
        self.approve()
        with patch.object(work_ports, "model_calls", lambda _store, _run: None):
            self.assertIsNone(work_proc.run_usage(self.root / "ledger.db", RUN))
            for blind in (False, True):
                self.assertIsNotNone(self.drive(usage=lambda _run: Usage(sessions=0), blind=blind))
                self.assertEqual((0, 0), (len(self.claude.started), len(self.codex.started)))
        self.assertEqual(0, self.count())
        self.assert_nothing_delivered()

    def test_neg_a_limit_that_is_no_number_counts_as_spent(self):
        self.approve()
        for cap in (True, "9", 9.0):
            with self.subTest(cap=cap):
                self.assertIsNotNone(self.drive(cap=cap, usage=lambda _run: Usage(sessions=0)))
                self.assertEqual((0, 0, 0), (len(self.claude.started), len(self.codex.started), self.count()))

    def test_neg_a_size_that_is_none_gets_no_budget(self):
        for size in ("huge", "", None, "LARGE"):
            with self.subTest(size=size):
                got = work_proc.live_budget(self.plan, self.facts, size)
                self.assertIsInstance(got, Refusal, got)
                self.assertEqual("size_invalid", got.code)


class LiveBudgetTests(Counted):
    def test_a_large_job_runs_inside_its_budget(self):
        budget = work_proc.live_budget(self.plan, self.facts, "large")
        self.assertEqual(Budget(4, 7200, 9), budget)
        self.approve()
        self.assertIsNone(self.drive(budget=budget))
        self.assertEqual((1, 1, 2), (len(self.starts("claude")), len(self.starts("codex")), self.count()))
        self.assertEqual(Usage(sessions=1, model_calls=2), work_proc.run_usage(self.root / "ledger.db", RUN))
        self.assertNotIn(work_ports.CALLS_USED_UP, self.rows())
        self.assert_delivered(self.finish())

    def test_the_budget_of_each_size_has_the_calls_of_the_plan(self):
        self.assertEqual(work_live_boot.small_job_budget(self.plan, self.facts),
                         work_proc.live_budget(self.plan, self.facts, "small"))
        medium = budget_for("medium", model_calls=9)
        self.assertEqual(Budget(min(medium.sessions, 4), min(medium.wall_seconds, 7200), 9),
                         work_proc.live_budget(self.plan, self.facts, "medium"))
        for size in ("small", "medium", "large"):
            self.assertIsNone(work_proc.budget_misfit(self.plan, work_proc.live_budget(self.plan, self.facts, size)))

    def test_the_child_hands_the_limit_of_the_plan_to_the_ports(self):
        live = self.proc_live(work_proc.live_budget(self.plan, self.facts, "large"))
        with patch.object(work_live_boot, "boot_ports", lambda *_a, **_k: {"boot": 1}):
            got = live.deps(RUN, types.SimpleNamespace(ordinal=1))
        self.assertIsNone(live._reason)
        self.assertEqual(9, got["model_call_cap"])
        self.assertEqual(1, got["boot"])

    def test_the_end_word_of_a_used_up_budget_is_the_plain_sentence(self):
        self.calls(1)
        self.approve()
        self.cut_writer()
        live = self.proc_live(None)
        live._state = lambda: "blocked:budget"
        notes = {}
        self.assertEqual("failed", live.end("failed", notes))
        self.assertEqual("live: the job's model-call budget is used up", notes["reason"])
        self.calls(9)  # the same count under a plan with calls left: the stop was of time or sessions
        live, notes = self.proc_live(None), {}
        live._state = lambda: "blocked:budget"
        self.assertEqual("failed", live.end("failed", notes))
        self.assertEqual("live: paused", notes["reason"])


class LiveReviewBudgetTests(Counted):
    """VXBUDGET1FIX: the live ports ask the real count too, as in ``work_proc``. The row of a review is
    written before the review asks its budget, so that row is not one of the calls before it."""

    def live(self, **changes):
        return super().live(**{"usage": lambda run: work_proc.run_usage(self.root / "ledger.db", run), **changes})

    def spent(self):
        """Started writers, started reviewers and the calls of the record."""
        return len(self.starts("claude")), len(self.starts("codex")), self.count()

    def accepted_at(self, limit):
        self.calls(limit)
        self.approve()
        self.assertIsNone(self.drive())
        self.assertEqual((1, 1, 2), self.spent())
        self.assertNotIn(work_ports.CALLS_USED_UP, self.rows())
        self.assert_delivered(self.finish())

    def test_two_calls_are_one_writer_and_one_review(self):
        self.accepted_at(2)

    def test_three_calls_admit_one_writer_and_one_review(self):
        self.accepted_at(3)

    def test_four_calls_admit_one_writer_and_one_review(self):
        self.accepted_at(4)

    def test_the_last_call_after_a_restart_is_a_review(self):
        self.calls(3)
        self.approve()
        self.cut_writer()
        self.assertIsNone(self.drive())  # the cut writer, the writer again, and the review is call 3 of 3
        self.assertEqual((2, 1, 3), self.spent())
        self.assert_delivered(self.finish())

    def test_neg_one_call_admits_no_review(self):
        self.calls(1)
        self.approve()
        self.assertIsNotNone(self.drive())
        self.assertEqual((1, 0, 1), self.spent())
        self.assertIn(work_ports.CALLS_USED_UP + " (1 calls)", self.rows())
        self.assert_nothing_delivered()

    def test_neg_a_second_round_at_two_calls_is_refused(self):
        self.calls(2)
        self.approve()
        self.scenario(review=BLOCKER)
        self.assertIsNotNone(self.drive())
        self.assertEqual((1, 1, 2), self.spent())
        self.assertIn("it loses the sum", self.rows())  # the review ran and was read
        self.assertIs(RunState.BLOCKED_BUDGET, self.memory.latest_work_run(RUN).state)  # round two did not start
        self.scenario()
        self.assertIsNotNone(self.drive())
        self.assertEqual((1, 1, 2), self.spent())
        self.assertIs(RunState.BLOCKED_BUDGET, self.memory.latest_work_run(RUN).state)
        self.assert_nothing_delivered()

    def test_neg_a_review_after_a_cut_writer_at_two_calls_is_refused(self):
        self.calls(2)
        self.approve()
        self.cut_writer()
        self.assertIsNotNone(self.drive())  # the writer again is call 2 of 2
        self.assertEqual((2, 0, 2), self.spent())
        self.assertIn(work_ports.CALLS_USED_UP + " (2 calls)", self.rows())
        self.assert_nothing_delivered()
