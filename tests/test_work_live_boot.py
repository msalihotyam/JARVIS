"""AC2LIVEGIVE1: the boot ports of one run, and the budget of a small job."""

import json
import unittest
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

from jarvis import n6_boot
from jarvis.n6_boot import Action, Item
from jarvis.work_controls import Budget, budget_for
from jarvis.work_ledger import (
    EventKind, RunSize, StepState, WorkEvent, WorkStep, advance_step, event_payload_json, step_key)
from jarvis.work_live_boot import BootRefused, boot_ports, small_job_budget
from jarvis.work_plan import Refusal
from tests import test_work_resume  # the module, not its class: the loader would run that again

T0 = test_work_resume.T0
FACTS = {"target_folders": ["C:/p"], "existing_repo": False, "outgoing_actions": False, "money_actions": False,
         "manual_checks": False, "jarvis_repo": False}


class BootPortTests(unittest.TestCase):
    def setUp(self):
        test_work_resume.WorkResumeTests.setUp(self)
        self.lease = Path(self.root) / "n6.lease"
        self.mine, self.other = self.run_of("r1"), self.run_of("r2")

    def run_of(self, run_id):
        """A new run with one pending step; the step."""
        self.core.create_project_run(run_id, self.plan, project_root=self.root, jarvis_repo=False,
                                     size=RunSize.LARGE, boot_id="old", at=T0)
        step = WorkStep(run_id, step_key(run_id, 1, "s1"), 1, "s1", StepState.PENDING, T0)
        self.memory.append_work_step(step)
        return step

    def event(self, step, state, attempt=1, *, key=True):
        """The event that the driver writes at each move of a step, before the row is saved."""
        self.memory.append_work_event(WorkEvent(
            step.run_id, self.memory.work_events(step.run_id)[-1].seq + 1, EventKind.STEP_STATE, T0,
            step_key=step.key if key else None,
            payload_json=event_payload_json({"state": state.value, "attempt": attempt})))

    def ports(self, run_id="r1", boot_id="new"):
        return boot_ports(self.memory, run_id, boot_id=boot_id, lease_path=self.lease,
                          clock=lambda: T0 + timedelta(minutes=5))

    def refs(self, **changes):
        return [item.ref for item in self.ports(**changes)["boot_scan"]().items]

    def boot(self, **changes):
        """What the driver does before a step: scan, then act on the report."""
        ports = self.ports(**changes)
        return n6_boot.act(ports["boot_scan"](), self.lease, T0.timestamp(), ports["boot_record"],
                           ports["boot_resume"])

    def log(self, run_id="r1"):
        return [(e.seq, e.kind, e.step_key, e.payload_json) for e in self.memory.work_events(run_id)]

    def notes(self, run_id="r1"):
        return [e for e in self.memory.work_events(run_id) if e.kind is EventKind.INTERRUPTED]

    def assertRefused(self, code, port, item):
        before = self.log("r1"), self.log("r2")
        with self.assertRaises(BootRefused) as caught:
            port(item)
        self.assertEqual(code, caught.exception.code)
        self.assertEqual(before, (self.log("r1"), self.log("r2")))

    def test_neg_a_cut_step_is_never_continued_by_itself(self):
        for state in (StepState.RUNNING, StepState.ACCEPTING):
            self.event(self.mine, state)
            with self.subTest(state=state):
                (item,) = self.ports()["boot_scan"]().items
                self.assertEqual(Item("slice", self.mine.key, Action.ATTENTION, n6_boot.UNKNOWN_OUTCOME), item)
                for asked in (item, replace(item, action=Action.RESUME)):
                    self.assertRefused("cut_session_is_not_continued", self.ports()["boot_resume"], asked)
                self.assertTrue(self.boot())  # act never asks for a resume, else it would raise
        self.assertEqual([StepState.PENDING], [s.state for s in self.memory.work_steps("r1")])

    def test_neg_a_step_of_another_run_is_not_touched(self):
        self.event(self.other, StepState.RUNNING)
        before = self.log("r2")
        self.assertEqual([], self.refs())
        self.assertRefused("not_a_cut_step_of_this_run", self.ports()["boot_record"],
                           Item("slice", self.other.key, Action.ATTENTION, n6_boot.UNKNOWN_OUTCOME))
        self.event(self.mine, StepState.RUNNING)
        self.assertTrue(self.boot())
        self.assertEqual(before, self.log("r2"))
        self.assertEqual([self.other.key], self.refs(run_id="r2"))

    def test_neg_only_a_cut_slice_can_be_recorded(self):
        record = self.ports()["boot_record"]
        good = Item("slice", self.mine.key, Action.ATTENTION, n6_boot.UNKNOWN_OUTCOME)
        self.assertRefused("not_a_cut_step_of_this_run", record, good)  # it never started
        self.event(self.mine, StepState.RUNNING)
        for wrong in (replace(good, kind="outbox"), replace(good, ref="s1"), replace(good, ref="")):
            with self.subTest(wrong=wrong):
                self.assertRefused("not_a_cut_step_of_this_run", record, wrong)
        record(good)
        self.assertEqual(1, len(self.notes()))

    def test_a_first_start_has_nothing_to_report(self):
        before = self.log()
        report = self.ports()["boot_scan"]()
        self.assertEqual(("new", None, (), self.lease, (T0 + timedelta(minutes=5)).timestamp()),
                         (report.owner, report.lease, report.items, report.lease_path, report.now))
        self.assertFalse(report.hold)
        self.assertTrue(self.boot())
        self.assertEqual(before, self.log())
        self.assertFalse(self.lease.exists())

    def test_a_cut_step_is_recorded_as_unknown_once(self):
        self.event(self.mine, StepState.RUNNING)
        cut = self.log()[-1][0]
        late = self.ports()  # a second reader that scanned before the first one wrote
        (item,) = late["boot_scan"]().items
        self.assertTrue(self.boot())
        late["boot_record"](item)
        self.assertTrue(self.boot(boot_id="newer"))
        (note,) = self.notes()
        self.assertEqual((self.mine.key, {"outcome": "unknown", "cut_seq": cut, "boot_id": "new"}),
                         (note.step_key, json.loads(note.payload_json)))
        self.assertEqual([], self.refs())
        self.event(self.mine, StepState.RUNNING)  # the new session is cut as well
        self.assertEqual([self.mine.key], self.refs())
        self.assertTrue(self.boot())
        self.assertEqual(2, len(self.notes()))

    def test_a_step_that_ended_or_was_saved_is_not_cut(self):
        self.event(self.mine, StepState.RUNNING, key=False)  # an event of the run, not of a step
        self.assertEqual([], self.refs())
        running = advance_step(self.mine, StepState.RUNNING, at=T0)
        accepting = advance_step(running, StepState.ACCEPTING, at=T0)
        self.event(self.mine, StepState.ACCEPTING)
        self.memory.append_work_step(accepting)  # it waits for an answer: the drive returned
        self.assertEqual([], self.refs())
        self.event(self.mine, StepState.RUNNING, 2)  # the same step again, and this session is cut
        self.assertEqual([self.mine.key], self.refs())
        self.event(self.mine, StepState.ACCEPTING, 2)  # the saved row is of the attempt before
        self.assertEqual([self.mine.key], self.refs())
        for ended in (StepState.ACCEPTED, StepState.NEEDS_INPUT, StepState.TIMEOUT, StepState.FAILED_AFTER_CAP):
            self.event(self.mine, ended, 2)
            with self.subTest(ended=ended):
                self.assertEqual([], self.refs())


class SmallJobBudgetTests(unittest.TestCase):
    def setUp(self):
        test_work_resume.WorkResumeTests.setUp(self)

    def of(self, facts=FACTS, **caps):
        return small_job_budget(replace(self.plan, budgets=replace(self.plan.budgets, **caps)), facts)

    def test_neg_a_medium_plan_gets_no_live_budget(self):
        for size, facts in (("medium", {**FACTS, "existing_repo": True}),
                            ("large", {**FACTS, "outgoing_actions": True}), ("large", {})):
            with self.subTest(facts=facts):
                got = self.of(facts)
                self.assertIs(Refusal, type(got))
                self.assertEqual("too_large", got.code)
                self.assertTrue(got.detail.startswith(f"{size}: "), got.detail)

    def test_neg_the_budget_is_never_above_the_small_envelope_or_the_plan(self):
        small = budget_for("small", model_calls=50)
        self.assertEqual(Budget(10, 7200, 50), small)
        self.assertEqual(small, self.of())
        self.assertEqual(small, self.of(worker_sessions=11, wall_clock_seconds=7201))
        self.assertEqual(Budget(9, 7200, 50), self.of(worker_sessions=9))
        self.assertEqual(Budget(10, 7199, 50), self.of(wall_clock_seconds=7199))
        self.assertEqual(Budget(10, 7200, 3), self.of(model_calls=3))


if __name__ == "__main__":
    unittest.main()
