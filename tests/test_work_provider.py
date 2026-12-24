"""AC2PROV1: the production drive mapping and slice steps, through the real core and work_proc.

Only work_driver.drive is faked; build_ports is the real one. No worker, model, check process
or network call runs, the provider's clock is fixed and every path lies under TEMP.
"""
import json
import os
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from jarvis import job_registry as jr, job_sources, n6_lease, work_proc
from jarvis.contracts import VISIBILITY_MAX_LIMIT, RunStatus, Task
from jarvis.core import AgentCore
from jarvis.memory import SQLiteMemoryStore
from jarvis.registry import ToolRegistry
from jarvis.work_controls import Budget, Usage
from jarvis.work_ledger import RunSize, RunState, StepState
from jarvis.work_plan import Plan, PlanBudget, PlanCheck, PlanSlice
from jarvis.work_provider import SliceNotAccepted, project_drive, slice_steps
from jarvis.work_regress import TestResult
from jarvis.write_stage import StageManager

NOW = datetime(2026, 10, 1, 9, tzinfo=timezone.utc)
LATER = NOW + timedelta(minutes=2)
LEASE = timedelta(minutes=10)
BOOT = "0123456789abcdef"
ROOT = "C:/PM26W1-project"
DEPS = ("manager", "target", "checks", "base_result", "locked_fixture_hash", "fixture_hash", "review", "worker",
        "route", "task", "budget_exhausted", "needs_input", "verify_cwd", "link_rescan")


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db, self.state = self.root.joinpath(*job_sources.WORK_DB), self.root / "talk" / "state"
        self.db.parent.mkdir(parents=True)
        self.state.mkdir(parents=True)
        self.core = AgentCore(ToolRegistry(), SQLiteMemoryStore(self.db))
        self.session = self.core.start_session("project").id
        self.tasks = self.seed("r")
        self.deps = {name: mock.Mock(name=name) for name in DEPS} | {
            "manager": mock.Mock(spec=StageManager), "target": self.root / "repo",
            "checks": (("python", "-m", "unittest"),), "base_result": TestResult(3, frozenset()),
            "locked_fixture_hash": "a" * 64}
        self.driven, self.ports, self.outcome, self.on_drive = [], [], {}, lambda slug: None
        patch = mock.patch("jarvis.work_driver.drive", side_effect=self.fake_drive)
        patch.start()
        self.addCleanup(patch.stop)

    def seed(self, run_id, tasks=True):
        """One approved BUILDING run; plan order s2, s1 is not the alphabetical order."""
        plan = Plan(goal="repair source", project_root=ROOT,
                    slices=(PlanSlice("s2", "repair b", ("src/b.py",), ("c1",)),
                            PlanSlice("s1", "repair a", ("src/a.py",), ("c1",))),
                    targets=("src/a.py", "src/b.py"), connector_classes=(), operation_classes=(),
                    checks=(PlanCheck("c1", ("python", "-m", "unittest", "tests.test_a"), 60, 4096, ()),),
                    budgets=PlanBudget(10, 5, 3, 7200, 50), child_count=1, expires_at=4102444800,
                    new_dependencies=())
        self.core.create_project_run(run_id, plan, project_root=ROOT, jarvis_repo=False, size=RunSize.LARGE,
                                     boot_id="old", at=NOW)
        self.core.advance_project_run(run_id, RunState.AWAITING_APPROVAL, boot_id="old", at=NOW)
        self.core.approve_project_plan(run_id, plan.plan_hash, approver="operator", boot_id="old", at=NOW,
                                       expires_at=NOW + timedelta(days=1))
        return self.core.create_project_slice_tasks(self.session, run_id, at=NOW) if tasks else []

    def fake_drive(self, run, steps, ports, *, only):
        self.ports.append(ports)
        slug = next(step.slug for step in steps if step.key == only)
        self.driven.append(slug)
        self.on_drive(slug)
        state = self.outcome.get(slug, StepState.ACCEPTED)
        return run, tuple(replace(step, state=state, updated_at=LATER) if step.key == only else step
                          for step in steps)

    def provider(self, **over):
        return project_drive(**{
            "boot_id": BOOT, "clock": lambda: LATER, "lease": LEASE, "granted_targets": {"src/"},
            "usage": lambda _run: Usage(), "quota_available": lambda: True,
            "deps": lambda _run, _step: self.deps, "large_budget": Budget(10, 7200, 50)} | over)

    def resume_first(self, **over):
        self.core.project_drive = self.provider(**over)
        return self.core.resume(self.session, self.tasks[0].id)

    def run_state(self):
        return self.core.memory.latest_work_run("r").state

    def child(self, session=None, held=None, **over):
        """The real child body with the production drive and steps."""
        report = self.root / "rep.json"
        argv = ["--mode", "run", "--db", str(self.db), "--state", str(self.state),
                "--lease-dir", str(self.root / "build" / "work_leases"), "--boot", BOOT, "--report", str(report),
                "--run", "r", "--job", "work_run-1", "--inbox", str(self.state / "work_runs"),
                "--snapshot", str(self.state / "work_runs" / "work_run-1.snap.json")]
        code = work_proc.main(argv, drive=self.provider(held=held, **over), held=held,
                              steps=slice_steps(session or self.session))
        return code, job_sources.read_work_report(report)["end"]


class ProjectDriveTests(Base):
    def test_no_granted_targets_is_refused(self):
        for bad in ((), [], set(), frozenset(), None, "src/", {"src/": 1}, [""], ["src/", " "], ["src/", 1]):
            with self.subTest(bad=bad):
                self.assertEqual(self.provider(granted_targets=bad), jr.Refused("granted_targets"))

    def test_missing_dep_is_drive_deps(self):
        for name in DEPS:
            with self.subTest(name=name):
                rest = {key: value for key, value in self.deps.items() if key != name}
                got = self.resume_first(deps=lambda _run, _step, rest=rest: rest)
                self.assertIs(got.status, RunStatus.FAILED)
                self.assertTrue(got.result.summary.startswith("refused: drive_deps ("), got.result.summary)
                self.assertIn(f"'{name}'", got.result.summary)
        self.assertIs(self.run_state(), RunState.BUILDING)
        self.assertEqual(self.driven, [])

    def test_target_outside_the_grant_is_refused(self):
        got = self.resume_first(granted_targets=["src/b.py"])
        self.assertIs(got.status, RunStatus.FAILED)
        self.assertEqual(got.result.summary, "refused: scope_narrowed: no longer granted: src/a.py")
        self.assertEqual(self.driven, [])

    def test_exhausted_quota_or_usage_is_refused(self):
        for over in ({"quota_available": lambda: False}, {"usage": lambda _run: Usage(sessions=10)}):
            with self.subTest(over=list(over)):
                self.assertIn("refused: budget", self.resume_first(**over).result.summary)
        self.assertEqual(self.driven, [])

    def test_naive_clock_is_refused_before_the_run_moves(self):
        naive = LATER.replace(tzinfo=None)
        self.assertEqual(self.provider(clock=lambda: naive)("r", None), jr.Refused("naive_clock"))
        self.assertIn("refused: drive_deps", self.resume_first(clock=lambda: naive).result.summary)
        self.assertIs(self.run_state(), RunState.BUILDING)

    def test_lease_dir_from_deps_is_refused(self):
        drive = self.provider(deps=lambda _run, _step: self.deps | {"lease_dir": self.root})
        self.assertEqual(drive("r", None), jr.Refused("lease_dir"))

    def test_held_lease_from_deps_is_refused(self):
        drive = self.provider(deps=lambda _run, _step: self.deps | {"held_lease": None})
        self.assertEqual(drive("r", None), jr.Refused("held_lease"))

    def test_a_port_of_the_wrong_type_is_refused_before_the_run_moves(self):
        bad = {"manager": [None, mock.Mock()], "target": [None, 3, b"repo"], "base_result": [None, (3, ())],
               "checks": [None, "python", ["python"], [[]], [["python", 1]], [("python",), "x"]],
               "locked_fixture_hash": [None, 7, b"a"], "binary_targets": [None, "a.png", [1], {"a.png": 1}]}
        bad |= dict.fromkeys(("fixture_hash", "review", "worker", "route", "task", "budget_exhausted",
                              "needs_input", "verify_cwd", "link_rescan", "run_check"), [None, "x"])
        for name, values in bad.items():
            for value in values:
                with self.subTest(name=name, value=value):
                    deps = self.deps | {name: value}
                    self.assertEqual(self.provider(deps=lambda *_a, deps=deps: deps)("r", None),
                                     jr.Refused(f"port_type: {name}"))
        got = self.resume_first(deps=lambda _run, _step: self.deps | {"checks": "python"})
        self.assertIn("refused: drive_deps", got.result.summary)
        self.assertIs(self.run_state(), RunState.BUILDING)
        self.assertEqual(self.driven, [])

    def test_a_held_mapping_without_a_lease_is_refused(self):
        for held in ({}, {"lease_dir": self.root}, 3):
            with self.subTest(held=held):
                self.assertIsInstance(self.provider(held=held)("r", None), jr.Refused)
        self.assertIn("refused: drive_deps", self.resume_first(held={}).result.summary)
        self.assertIs(self.run_state(), RunState.BUILDING)

    def test_held_none_refused(self):
        lease = n6_lease.Lease.__new__(n6_lease.Lease)  # only its type is looked at here
        good = {"lease_dir": self.root, "held_lease": lease}
        self.assertIs(self.provider(held=good)("r", None)["held_lease"], lease)
        for name, values in {"lease_dir": (None, str(self.root), 3), "held_lease": (None, "lease", {})}.items():
            for value in values:
                with self.subTest(name=name, value=value):
                    self.assertEqual(self.provider(held=good | {name: value})("r", None),
                                     jr.Refused(f"held: {name}"))
        got = self.resume_first(held={"lease_dir": None, "held_lease": None})
        self.assertIn("refused: drive_deps", got.result.summary)
        self.assertIs(self.run_state(), RunState.BUILDING)
        self.assertEqual(self.driven, [])

    def test_bytes_path_refused(self):
        with os.scandir(os.fsencode(self.root)) as entries:
            entry = next(entries)
        self.assertIsInstance(os.fspath(entry), bytes)
        self.assertEqual(self.provider(deps=lambda _run, _step: self.deps | {"target": entry})("r", None),
                         jr.Refused("port_type: target"))
        got = self.resume_first(deps=lambda _run, _step: self.deps | {"target": entry})
        self.assertIn("refused: drive_deps", got.result.summary)
        self.assertIs(self.run_state(), RunState.BUILDING)
        self.assertEqual(self.driven, [])
        self.assertIsInstance(self.provider(deps=lambda _run, _step: self.deps | {"target": str(self.root)})(
            "r", None), dict)

    def test_a_failing_or_unusable_input_is_refused_not_raised(self):
        def boom(*_args):
            raise OSError("gone")
        for over in ({"deps": boom}, {"clock": boom}, {"usage": boom}, {"quota_available": boom}):
            with self.subTest(over=list(over)):
                self.assertEqual(self.provider(**over)("r", None), jr.Refused("deps: OSError"))
        for over in ({"deps": None}, {"deps": lambda *_a: None}, {"clock": None}, {"usage": 3}):
            with self.subTest(over=list(over)):
                self.assertIsInstance(self.provider(**over)("r", None), jr.Refused)
        self.assertIn("refused: drive_deps", self.resume_first(deps=boom).result.summary)
        self.assertIs(self.run_state(), RunState.BUILDING)

    def test_deps_cannot_replace_the_grant_budget_or_boot(self):
        grant = ["src/"]
        drive = self.provider(granted_targets=grant, deps=lambda _run, _step: self.deps | {
            "granted_targets": ["/"], "usage": None, "quota_available": None, "large_budget": None,
            "boot_id": "x", "now": None, "lease": None, "clock": None})
        grant.append("docs/")
        got = drive("r", None)
        self.assertEqual({key: got[key] for key in got if key not in DEPS and key != "clock"}, {
            "boot_id": BOOT, "now": LATER, "lease": LEASE, "granted_targets": ("src/",), "usage": Usage(),
            "quota_available": True, "large_budget": Budget(10, 7200, 50)})
        self.assertEqual(got["clock"](), LATER)

    def test_mapping_is_accepted_by_drive_project_step(self):
        got = self.resume_first()
        self.assertIs(got.status, RunStatus.COMPLETED, got.result)
        self.assertEqual(self.driven, ["s2"])
        self.assertTrue(callable(self.ports[0].lease_claim))
        self.assertIs(self.run_state(), RunState.BUILDING)


class SliceStepsTests(Base):
    def test_the_ports_write_under_the_lease_of_the_child(self):
        path, seen = self.root / "build" / "work_leases" / "r.json", []

        def on_drive(_slug):
            ports = self.ports[-1]
            claim = ports.lease_claim(mock.Mock())
            seen.append((claim.epoch, claim.owner, ports.lease_fenced(claim, lambda: None)))
            ports.lease_release(mock.Mock())
            seen.append(n6_lease.acquire(path, "other", "r", 60.0, LATER.timestamp()))
        self.on_drive = on_drive
        # work_proc and the ports share one time frame, as in production.
        with mock.patch("jarvis.work_proc.time.time", return_value=LATER.timestamp()):
            self.assertEqual(self.child(held={}), (0, "done"))
        self.assertEqual(seen, [(1, BOOT, True), None] * 2)

    def test_slices_behind_more_than_a_hundred_newer_tasks_are_found(self):
        for number in range(VISIBILITY_MAX_LIMIT + 1):
            self.core.memory.save_task(self.session, Task(objective=f"later {number}", capability="other", scope=self.tasks[0].scope))
        newest = self.core.memory.list_tasks(self.session, VISIBILITY_MAX_LIMIT)
        self.assertFalse({task.id for task in self.tasks} & {task.id for task in newest})
        self.assertEqual(len(slice_steps(self.session)(self.core, "r")), 2)

    def test_a_project_step_that_is_not_an_exact_int_is_refused(self):
        for value in (True, 1.0, "1", None):
            with self.subTest(value=value):
                self.edit(self.tasks[0].id, value)
                self.assertEqual(slice_steps(self.session)(self.core, "r"), jr.Refused("slice_tasks"))
        self.edit(self.tasks[0].id, 1)
        self.assertEqual(len(slice_steps(self.session)(self.core, "r")), 2)

    def edit(self, task_id, project_step):
        with sqlite3.connect(self.db) as db:
            state = json.loads(db.execute("SELECT state_json FROM tasks WHERE id = ?", (task_id,)).fetchone()[0])
            state["preferences"]["project_step"] = project_step
            db.execute("UPDATE tasks SET state_json = ? WHERE id = ?", (json.dumps(state), task_id))
        db.close()

    def test_a_broken_row_of_another_task_does_not_hide_the_slices(self):
        other = Task(objective="look", capability="other", scope=self.tasks[0].scope)
        self.core.memory.save_task(self.session, other)
        with sqlite3.connect(self.db) as db:
            db.execute("UPDATE tasks SET state_json = '{' WHERE id = ?", (other.id,))
        db.close()
        self.assertEqual(len(slice_steps(self.session)(self.core, "r")), 2)

    def test_without_a_session_each_slice_runs_in_its_own(self):
        self.core.project_drive = self.provider()
        for step in slice_steps()(self.core, "r"):
            step()
        self.assertEqual(self.driven, ["s2", "s1"])
        self.assertEqual(slice_steps()(self.core, "unknown"), jr.Refused("slice_tasks"))

    def test_stop_mark_ends_between_steps(self):
        self.on_drive = lambda slug: jr.FileStopMarkStore(self.state).append("work_run-1")
        self.assertEqual(self.child(), (1, "interrupted"))
        self.assertEqual(self.driven, ["s2"])
        self.assertIs(self.run_state(), RunState.INTERRUPTED)

    def test_steps_follow_the_approved_plan_order(self):
        self.seed("other")  # its tasks share the session and stay out
        self.assertEqual(self.child(), (0, "done"))
        self.assertEqual(self.driven, ["s2", "s1"])

    def test_an_unaccepted_last_slice_never_ends_done(self):
        for state in (StepState.NEEDS_INPUT, StepState.FAILED_AFTER_CAP):
            with self.subTest(state=state):
                self.outcome = {"s1": state}
                self.assertEqual(self.child(), (1, "failed"))
                self.assertEqual(self.driven.pop(), "s1")

    def test_a_refused_step_raises_with_the_reason(self):
        self.core.project_drive = self.provider(granted_targets=["docs/"])
        with self.assertRaisesRegex(SliceNotAccepted, "scope_narrowed"):
            slice_steps(self.session)(self.core, "r")[0]()

    def test_an_accepted_slice_is_not_driven_again(self):
        self.resume_first()
        self.assertEqual(self.child(), (0, "done"))
        self.assertEqual(self.driven, ["s2", "s1"])

    def test_a_run_without_exactly_one_task_per_step_is_refused(self):
        steps, refused = slice_steps(self.session), jr.Refused("slice_tasks")
        self.seed("bare", tasks=False)
        self.assertEqual(steps(self.core, "bare"), refused)
        self.assertEqual(steps(self.core, "unknown"), refused)
        self.assertEqual(slice_steps("another")(self.core, "r"), refused)
        self.assertEqual(self.child(session="another"), (1, "failed"))
        copy = Task(objective="again", capability="project_slice", scope=self.tasks[0].scope,
                    preferences=dict(self.tasks[0].preferences))
        self.core.memory.save_task(self.session, copy)
        self.assertEqual(steps(self.core, "r"), refused)
        self.assertEqual(self.driven, [])

    def test_a_missing_slice_task_is_refused(self):
        with sqlite3.connect(self.db) as db:
            db.execute("DELETE FROM tasks WHERE id = ?", (self.tasks[1].id,))
        db.close()
        self.assertEqual(slice_steps(self.session)(self.core, "r"), jr.Refused("slice_tasks"))

    def test_other_capabilities_are_not_slices(self):
        self.core.memory.save_task(self.session, Task(
            objective="look", capability="other", scope=self.tasks[0].scope,
            preferences=dict(self.tasks[0].preferences)))
        self.assertEqual(len(slice_steps(self.session)(self.core, "r")), 2)

    def test_an_unreadable_store_or_bad_id_is_refused_not_raised(self):
        self.assertIsInstance(slice_steps(self.session)(None, "r"), jr.Refused)
        self.assertIsInstance(slice_steps([])(self.core, "r"), jr.Refused)
        self.assertIsInstance(slice_steps(self.session)(self.core, {}), jr.Refused)


if __name__ == "__main__":
    unittest.main()
