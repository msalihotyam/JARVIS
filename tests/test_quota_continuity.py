"""QUOTACONT1 (AC9): when the quota runs out no job state is lost, UNKNOWN_OUTCOME stays
visible and is never retried. Test only: temp memory DB, FakePorts, fixed clocks."""

import itertools
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from jarvis import brain_autoup, job_sources
from jarvis import job_registry as jr
from jarvis.contracts import RunStatus
from jarvis.core import AgentCore, ResumeRefused
from jarvis.memory import SQLiteMemoryStore
from jarvis.registry import ToolRegistry
from jarvis.work_controls import Budget, Usage
from jarvis.work_ledger import RunSize, RunState
from jarvis.work_plan import Plan, PlanBudget, PlanCheck, PlanSlice
from tests.test_work_driver import FakePorts, result

NOW = datetime(2026, 10, 1, 9, tzinfo=timezone.utc)
LEASE = timedelta(minutes=10)
ROOT = "C:/QUOTACONT1-project"
TARGETS = ("src/a.py", "src/b.py")


def fold(target):
    return target.replace("\\", "/").upper().casefold()


class QuotaEndRunTests(unittest.TestCase):
    """A project run that meets an exhausted budget, then a restart, then a resume without quota."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.memory = SQLiteMemoryStore(Path(temp.name) / "quota.sqlite")
        self.core = AgentCore(ToolRegistry(), self.memory)
        self.plan = Plan(
            goal="repair source", project_root=ROOT,
            slices=(PlanSlice("s1", "repair a", ("src/a.py",), ("c1",)),
                    PlanSlice("s2", "repair b", ("src/b.py",), ("c1",))),
            targets=TARGETS, connector_classes=(), operation_classes=(),
            checks=(PlanCheck("c1", ("python", "-m", "unittest", "tests.test_a"), 60, 4096, ()),),
            budgets=PlanBudget(10, 5, 3, 7200, 50), child_count=1,
            expires_at=4102444800, new_dependencies=(),
        )
        self.session = self.core.start_session("project")
        self.core.project_drive = lambda run_id, step: {
            "boot_id": "new", "now": NOW + timedelta(minutes=2), "lease": LEASE,
            "granted_targets": frozenset({"src/"}), "usage": Usage(),
            "large_budget": Budget(10, 7200, 50), "worker": mock.Mock(),
        }
        self.built = []
        mock.patch("jarvis.work_ports.build_ports", side_effect=self.build_fake).start()
        self.addCleanup(mock.patch.stopall)

    def build_fake(self, **_):
        ports = FakePorts({"s1": [result()], "s2": [result()]}, budget_exhausted=[True])
        ports.now = NOW + timedelta(minutes=2)
        self.built.append(ports)
        return ports

    def state(self):
        return self.memory.latest_work_run("r").state

    def blocked(self):
        """Boot "old" plans the run, boot "new" drives slice 1 into an exhausted budget."""
        self.core.create_project_run(
            "r", self.plan, project_root=ROOT, jarvis_repo=False,
            size=RunSize.LARGE, boot_id="old", at=NOW,
        )
        self.core.advance_project_run("r", RunState.AWAITING_APPROVAL, boot_id="old", at=NOW)
        self.core.approve_project_plan(
            "r", self.plan.plan_hash, approver="operator", boot_id="old", at=NOW,
            expires_at=NOW + timedelta(days=1),
        )
        self.core.recover_project_runs("new", now=NOW + timedelta(minutes=1))
        first, _ = self.core.create_project_slice_tasks(self.session.id, "r", at=NOW)
        return self.core.resume(self.session.id, first.id)

    def recovered(self):
        """The quota ended the run; the service then restarts as boot "third"."""
        self.blocked()
        self.assertEqual(self.core.recover_project_runs("third", now=NOW + timedelta(minutes=5)), ["r"])

    def test_budget_exhausted_blocks_run(self):
        got = self.blocked()
        self.assertIs(got.status, RunStatus.FAILED)
        self.assertIs(self.state(), RunState.BLOCKED_BUDGET)
        self.assertEqual(len(self.built), 1)
        self.assertEqual([len(w.tasks) for w in self.built[0].workers.values()], [0, 0])  # no worker started
        self.assertIn(RunState.BLOCKED_BUDGET, [run.state for run in self.memory.work_runs_open()])

    def test_recover_interrupts_never_resumes(self):
        self.recovered()
        self.assertIs(self.state(), RunState.INTERRUPTED)
        events = self.memory.work_events("r")
        # Later sweeps, by the same or another boot, never move an interrupted run.
        self.assertEqual(self.core.recover_project_runs("third", now=NOW + timedelta(minutes=6)), [])
        self.assertEqual(self.core.recover_project_runs("fourth", now=NOW + timedelta(minutes=7)), [])
        self.assertIs(self.state(), RunState.INTERRUPTED)
        self.assertEqual(self.memory.work_events("r"), events)
        self.assertEqual(len(self.built), 1)  # recovery built no ports and drove nothing

    def test_resume_refused_without_quota_keeps_state(self):
        self.recovered()
        events = self.memory.work_events("r")
        before = self.memory.latest_work_run("r")
        later = NOW + timedelta(minutes=8)
        got = self.core.resume_project_run(
            "r", boot_id="third", now=later, granted_targets=frozenset({"src/"}), lease=LEASE,
            usage=Usage(), quota_available=False, large_budget=Budget(10, 7200, 50),
        )
        self.assertIsInstance(got, ResumeRefused)
        self.assertEqual(got.code, "budget")
        self.assertIs(self.state(), RunState.INTERRUPTED)
        self.assertEqual(self.memory.latest_work_run("r"), before)  # run row untouched
        self.assertEqual(self.memory.work_events("r"), events)  # every event row kept, none added
        for target in TARGETS:
            row = self.memory.work_leases(fold(target))[-1]
            self.assertEqual((row["boot_id"], row["claimed_at"]), ("third", row["expires_at"]))  # released
        self.assertEqual(len(self.built), 1)


class UnknownOutcomeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.src = job_sources.make(Path(tmp.name), clock=lambda: 1000.0)

    def test_unknown_outcome_visible_not_stoppable(self):
        self.assertEqual(self.src.recovered({"in:pc:b1-1": "r1"}), 1)
        self.assertIsInstance(self.src.stop("r1"), job_sources.Refused)
        self.src.end("r1", True)  # a late "done" never rewrites it
        (job,) = self.src.jobs()
        self.assertEqual((job.id, job.state, job.stoppable), ("r1", jr.UNKNOWN_OUTCOME, False))

    def test_unknown_outcome_never_retried(self):
        for effort, *flags in itertools.product(("low", "high", None), *[(True, False, None)] * 3):
            got = brain_autoup.decide("unknown_outcome", effort, *flags)
            self.assertEqual((got.action, got.next_effort), (brain_autoup.NEVER_RETRY, None))


if __name__ == "__main__":
    unittest.main()
