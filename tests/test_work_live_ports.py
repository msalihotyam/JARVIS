"""AC2LIVEPORTS1: the live port values, with small fake programs and folders of its own in TEMP."""

import dataclasses
import hashlib
import json
import os
import shutil
import stat
import subprocess
import tempfile
import threading
import unittest
from contextlib import suppress
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from jarvis import job_sources, new_project, stage_git, work_live_ports, work_plan, work_planner, work_proc, work_provider
from jarvis.memory import SQLiteMemoryStore
from jarvis.n6_lease import _os_lock
from jarvis.work_controls import Budget, Usage, budget_for
from jarvis.work_ledger import MAX_REVISIONS, EventKind, RunState, StepState, WorkRun, WorkStep, step_key
from jarvis.work_live_ports import LivePorts, Refused, live_ports
from jarvis.work_live_writer import LiveClaudeWriter
from jarvis.work_plan import Plan, PlanBudget, PlanCheck, PlanSlice
from jarvis.work_regress import TestResult, compare_results
from jarvis.workers.base import WorkerResult
from jarvis.workers.claude import WorkerRefused
from jarvis.write_stage import Stage, StageError
from tests import test_work_live_writer, test_workers_codex_review
from tests.test_work_live_review import judge

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
RUN = "run1"
LOCK = "a" * 64
DIFF = "diff --git a/a.py b/a.py\n+x = 1\n"
# The 14 names that no caller fills yet, by the map, and run_check, here with the limits of the plan.
NAMES = {"manager", "target", "worker", "route", "verify_cwd", "link_rescan", "task", "checks", "run_check",
         "base_result", "locked_fixture_hash", "fixture_hash", "review", "reserve_review", "budget_exhausted",
         "needs_input"}


def step(ordinal=1, slug=None, run_id=RUN, state=StepState.PENDING):
    slug = slug or f"s{ordinal}"
    made = WorkStep(run_id, step_key(run_id, ordinal, slug), ordinal, slug, StepState.PENDING, NOW)
    last = {"attempt": MAX_REVISIONS + 1} if state is StepState.FAILED_AFTER_CAP else {}  # its rule D2
    return replace(made, state=state, **last)


def plan(**changes):
    budgets = changes.pop("budgets", {})
    base = Plan(
        goal="a small tool", project_root="C:/x",
        slices=(PlanSlice("S1", "first part", ("a.py",), ("unit",)), PlanSlice("S2", "second part", ("b.py",), ("unit",))),
        targets=("a.py", "b.py"), connector_classes=(), operation_classes=(),
        checks=(PlanCheck("unit", ("python", "-m", "unittest"), 60, 1000, ()),),
        budgets=PlanBudget(**{"worker_sessions": 4, "revisions_per_slice": 2, "failed_slices": 1,
                              "wall_clock_seconds": 100, "model_calls": 9, **budgets}),
        child_count=2, expires_at=1, new_dependencies=())
    return replace(base, **changes)


def plan_of(count, **changes):
    """A plan of ``count`` slices, "goal 1" on."""
    slices = tuple(PlanSlice(f"S{number}", f"goal {number}", (f"s{number}.py",), ("unit",))
                   for number in range(1, count + 1))
    return plan(**{"slices": slices, "targets": tuple(f"s{number}.py" for number in range(1, count + 1)),
                   "child_count": count, **changes})


class Store:
    """The reads that the ports make."""

    def __init__(self):
        self.steps = {RUN: []}
        self.error = None
        self.events = []
        self.run = SimpleNamespace(created_at=NOW)

    def latest_work_run(self, run_id):
        return self.run

    def work_events(self, run_id):
        return self.events

    def add(self, gate="regression", passed=True, key=None):
        """The row that the driver writes after a gate."""
        self.events.append(SimpleNamespace(
            step_key=key or step().key, payload_json=json.dumps({"gate": gate, "passed": passed})))

    def work_runs_open(self):
        if self.error:
            raise self.error
        return [SimpleNamespace(run_id=run_id) for run_id in self.steps]

    def work_steps(self, run_id):
        return self.steps.get(run_id, [])


class _Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=os.environ["TEMP"])
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.addCleanup(self.end_process)
        for name in ("projects", "work", "jarvis", "home", "scratch"):
            (self.root / name).mkdir()
        patcher = patch.object(tempfile, "tempdir", str(self.root / "scratch"))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.folder = self.root / "projects" / "tool"
        self.record = self.root / "work" / "projects" / "run-run1.json"
        self.store = Store()
        self.used = Usage(sessions=0)
        self.now = 1000.0
        self.writes = test_work_live_writer.FakeRunner()
        self.reviews = test_workers_codex_review.FakeRunner()
        self.reviews.next_code = 0
        self.reviews.next_out = test_workers_codex_review.message(test_workers_codex_review.REVIEW)
        self.renewals = []

    def end_process(self):
        """What the system does at the end of a process: the open handles of this test are closed."""
        for path, held in list(work_live_ports._SLOTS.items()):
            if path.startswith(os.path.normcase(self.root)):
                work_live_ports._SESSIONS.pop(path, None)  # a program of a crashed process holds no lock
                work_live_ports._free_slot(Path(path), held[1])

    def sleep(self, seconds):
        self.now += seconds

    def renew(self):
        self.renewals.append(self.now)
        return True

    def ask(self, **changes):
        given = {
            "run_id": RUN, "plan": plan(), "brief": "make a small tool", "project_parent": self.root / "projects",
            "project_name": "tool", "stage_root": self.root / "stages", "work_root": self.root / "work",
            "jarvis_repo": self.root / "jarvis", "home": self.root / "home", "store": self.store,
            "usage": lambda run_id: self.used, "fixtures": {}, "writer_runner": self.writes,
            "writer_command": str(self.root / "claude-not-run.exe"), "writer_environ": {"PATH": ""},
            "max_budget_usd": 1.0, "time_limit_s": 60.0, "reviewer_runner": self.reviews,
            "reviewer_exe": str(self.root / "codex-not-run.exe"), "reviewer_environ": {"PATH": ""},
            "stop_requested": lambda: False, "renew_lease": self.renew, "clock": lambda: self.now,
            "now": lambda: NOW + timedelta(seconds=self.now - 1000), "sleep": self.sleep, **changes}
        asked, parent, name = given["plan"], given["project_parent"], given["project_name"]
        if type(asked) is Plan and asked.project_root == "C:/x" and isinstance(parent, (str, Path)) \
                and isinstance(name, str):  # a test that is not about the root gets the right one
            given["plan"] = replace(asked, project_root=os.path.join(parent, name))
        return live_ports(**given)

    def live(self, **changes):
        got = self.ask(**changes)
        self.assertIsInstance(got, LivePorts, got)
        return got

    def ports(self, live=None, of=None, **changes):
        got = (live or self.live(**changes))(RUN, of or step())
        self.assertIsInstance(got, dict, got)
        return got

    def assertRefused(self, reason, got):
        self.assertEqual(got, Refused(reason))

    def assertNothingMade(self, reason, **changes):
        """Refused with this word, and before any folder or record."""
        self.assertRefused(reason, self.ask(**changes))
        self.assertFalse(self.folder.exists())
        self.assertFalse(self.record.exists())

    def reviewed(self, live=None, rows=None, spend=None, **changes):
        held = live or self.live(**changes)
        ports = self.ports(held)
        if spend is not None:
            ports["reserve_review"](spend)
        stage = Stage(**{field.name: None for field in dataclasses.fields(Stage)} | {"path": self.root / "copy"})
        stage.path.mkdir(exist_ok=True)
        judge(held.review_of(step()), stage)
        if rows is None:
            self.store.add()
        return ports["review"](stage, DIFF)


class SizeTests(_Case):
    """PROJRESUME2: the plan is held to the limits of the size in his mark."""

    def six(self):
        names = tuple(f"f{n}.py" for n in range(6))
        return plan(slices=tuple(PlanSlice(f"S{n}", "one part", (name,), ("unit",)) for n, name in enumerate(names)),
                    targets=names, child_count=6, budgets={"worker_sessions": 12})

    def test_neg_six_slices_without_a_known_larger_size_are_refused(self):
        self.assertNothingMade("plan_too_many_children", plan=self.six())
        for size in ("small", "huge", "", None, 6, ["medium"]):
            with self.subTest(size=size):
                self.assertNothingMade("plan_too_many_children", plan=self.six(), size=size)

    def test_a_medium_plan_with_six_slices_passes_the_start_check(self):
        self.live(plan=self.six(), size="medium")


class FolderTests(_Case):
    def test_stage_root_in_home_refused(self):
        self.assertNothingMade("stage_root_in_home", stage_root=self.root / "home" / "stages")
        self.assertNothingMade("stage_root_in_home", stage_root=str(self.root / "HOME").upper())
        self.assertNothingMade("stage_root_in_home", stage_root=self.root)  # the home lies in it

    def test_stage_root_in_jarvis_repo_refused(self):
        self.assertNothingMade("stage_root_in_jarvis_repo", stage_root=self.root / "jarvis" / "stages")

    def test_linked_stage_root_is_judged_by_its_real_place(self):
        for name in ("jarvis", "home"):
            test_workers_codex_review.link(self.root / name, self.root / f"to-{name}")
        self.assertNothingMade("stage_root_in_jarvis_repo", stage_root=self.root / "to-jarvis" / "stages")
        self.assertNothingMade("stage_root_in_home", stage_root=self.root / "to-home")

    def test_other_folders_in_jarvis_repo_refused(self):
        inside = self.root / "jarvis" / "in"
        inside.mkdir()
        self.assertNothingMade("work_root_in_jarvis_repo", work_root=inside)
        self.assertNothingMade("project_folder_in_jarvis_repo", project_parent=inside)

    def test_folders_that_overlap_are_refused(self):
        self.assertNothingMade("folders_overlap", stage_root=self.root / "work" / "stages")
        self.assertNothingMade("folders_overlap", stage_root=self.folder)
        self.assertNothingMade("folders_overlap", project_parent=self.root / "work", project_name="projects")

    def test_folder_that_is_no_full_local_path_is_refused(self):
        for argument, word in (("stage_root", "stage_root_invalid"), ("work_root", "work_root_invalid"),
                               ("project_parent", "project_parent_invalid"), ("home", "home_invalid"),
                               ("jarvis_repo", "jarvis_repo_invalid")):
            for value in (None, 7, b"C:/x", "", "relative", "\\\\localhost\\x\\y", "\0"):
                with self.subTest(argument=argument, value=value):
                    self.assertNothingMade(word, **{argument: value})

    def test_path_that_cannot_be_resolved_is_refused(self):
        with patch.object(work_live_ports.os.path, "realpath", side_effect=OSError):
            self.assertRefused("jarvis_repo_invalid", self.ask())

    def test_folder_that_is_not_there_is_refused(self):
        for argument in ("work_root", "project_parent", "home", "jarvis_repo"):
            with self.subTest(argument=argument):
                self.assertNothingMade(argument + "_invalid", **{argument: self.root / "gone"})

    def test_project_folder_of_someone_else_refused(self):
        self.folder.mkdir()
        (self.folder / "work.txt").write_text("mine")
        self.assertRefused("project_folder_taken", self.ask())
        self.assertEqual(os.listdir(self.folder), ["work.txt"])
        self.assertFalse(self.record.exists())

    def test_project_folder_that_is_a_link_refused(self):
        (self.root / "other").mkdir()
        test_workers_codex_review.link(self.root / "other", self.folder)
        self.assertRefused("plan_root_mismatch", self.ask())
        self.assertRefused("project_folder", self.ask(plan=plan(project_root=str(self.root / "other"))))
        self.assertEqual(os.listdir(self.root / "other"), [])

    def test_linked_folder_in_the_work_root_refused(self):
        (self.root / "other").mkdir()
        test_workers_codex_review.link(self.root / "other", self.root / "work" / "projects")
        self.assertRefused("work_root_linked", self.ask())
        self.assertFalse(self.folder.exists())

    def test_bad_project_name_leaves_no_record(self):
        for name, word in ((None, "project_name"), ("a!b", "project_name"), ("a/b", "project_name"),
                           ("..", "project_name"), ("x\0", "project_name")):
            with self.subTest(name=name):
                self.assertNothingMade(word, project_name=name)
        self.live()  # the run may still ask for a good name

    def test_folder_that_could_not_be_made_leaves_no_record(self):
        with patch.object(new_project, "create", return_value=new_project.Refused("not_created")):
            self.assertNothingMade("project_not_created")


class RestartTests(_Case):
    def test_restart_reuses_own_project_folder(self):
        first = self.live()
        self.assertEqual(first.target, self.folder)
        (self.folder / "a.py").write_text("x = 1\n")
        with patch.object(new_project, "create", side_effect=AssertionError("made twice")):
            self.assertEqual(self.live().target, self.folder)
        self.assertEqual((self.folder / "a.py").read_text(), "x = 1\n")

    def test_folder_with_another_history_is_not_taken_again(self):
        self.live()
        for baseline in ("b" * 40, "", "--all"):
            with self.subTest(baseline=baseline):
                self.write(state="made", baseline=baseline)
                self.assertRefused("project_folder_taken", self.ask())

    def test_folder_that_went_away_is_not_made_again(self):
        self.live()
        self.folder.rename(self.root / "moved")
        self.assertRefused("project_folder_taken", self.ask())
        self.assertFalse(self.folder.exists())

    def write(self, **changes):
        self.record.parent.mkdir(exist_ok=True)
        self.record.write_text(json.dumps({
            "run_id": RUN, "folder": str(self.folder), "state": "intent", "baseline": "", **changes}))

    def test_crash_before_the_folder_is_made_up_for(self):
        self.write()
        self.assertEqual(self.live().target, self.folder)
        self.assertEqual(json.loads(self.record.read_text())["state"], "made")

    def test_crash_after_the_folder_adopts_only_an_untouched_one(self):
        self.live()
        self.write()
        self.assertEqual(self.live().target, self.folder)
        self.write()
        (self.folder / "work.txt").write_text("not of this run")
        self.assertRefused("project_folder_taken", self.ask())
        self.assertEqual(json.loads(self.record.read_text())["state"], "intent")

    def test_folder_with_a_second_commit_is_not_adopted(self):
        self.live()
        self.write()
        head = stage_git.run(str(self.folder), "rev-parse", "HEAD").decode().strip()
        with patch.object(work_live_ports, "_commits", return_value=[head, "c" * 40]):
            self.assertRefused("project_folder_taken", self.ask())

    def test_folder_with_its_head_elsewhere_is_not_adopted(self):
        self.live()
        self.write()
        (self.folder / ".git" / "HEAD").write_text("ref: refs/heads/other\n", encoding="ascii")
        self.assertRefused("project_folder_taken", self.ask())

    def test_folder_that_cannot_be_listed_is_not_adopted(self):
        self.live()
        self.write()
        with patch.object(work_live_ports.os, "listdir", side_effect=OSError):
            self.assertRefused("project_folder_taken", self.ask())

    def test_first_commit_with_files_is_not_adopted(self):
        self.live()
        self.write()
        with patch.object(stage_git, "tree_of", return_value="c" * 40):
            self.assertRefused("project_folder_taken", self.ask())

    def test_record_of_another_folder_or_run_refused(self):
        for changes in ({"run_id": "run2"}, {"folder": str(self.folder) + "2"}):
            with self.subTest(changes=changes):
                self.write(**changes)
                self.assertRefused("project_record_of_another", self.ask())
        self.assertFalse(self.folder.exists())

    def test_record_that_cannot_be_read_refused(self):
        self.write(state="other")
        self.assertRefused("project_record_unreadable", self.ask())
        for text in ("", "{", "[]", '{"run_id": 1}', '"x"', "[" * 3000):
            with self.subTest(text=text[:20]):
                self.record.write_text(text)
                self.assertRefused("project_record_unreadable", self.ask())
        self.record.unlink()
        self.record.mkdir()  # open() fails, and not because it is not there
        self.assertRefused("project_record_unreadable", self.ask())
        self.assertFalse(self.folder.exists())

    def test_failed_record_write_leaves_the_old_record_and_no_rest(self):
        self.write()
        before = self.record.read_text()
        with patch.object(os, "replace", side_effect=OSError("full")):
            self.assertRefused("ports_failed", self.ask())
        self.assertEqual(self.record.read_text(), before)
        self.assertEqual([name for name in os.listdir(self.record.parent) if not name.startswith("folder-")],
                         [self.record.name])


class InputTests(_Case):
    def test_bad_run_id_refused(self):
        for run_id in (None, 7, "", "../x", "a/b", "a\\b", "a:b", "x\n", "x" * 300):
            with self.subTest(run_id=run_id):
                self.assertNothingMade("run_id_invalid", run_id=run_id)

    def test_bad_plan_brief_environment_and_clock_refused(self):
        def broken():
            raise RuntimeError("clock")

        for now in (None, broken, lambda: None, lambda: 7.0, lambda: datetime(2026, 1, 1)):
            with self.subTest(now=now):
                self.assertNothingMade("clock_invalid", now=now)
        for word, changes in (("plan_invalid", {"plan": None}), ("plan_invalid", {"plan": {"goal": "x"}}),
                              ("brief_invalid", {"brief": None}), ("brief_invalid", {"brief": " \n"}),
                              ("reviewer_environ_invalid", {"reviewer_environ": None}),
                              ("clock_invalid", {"clock": None}), ("clock_invalid", {"clock": broken})):
            with self.subTest(word=word, changes=str(changes)):
                self.assertNothingMade(word, **changes)

    def test_bad_fixture_list_refused(self):
        for fixtures in (None, [], {"../a": LOCK}, {"C:/a": LOCK}, {"a\\b": LOCK}, {"/a": LOCK}, {"a//b": LOCK},
                         {"a\0": LOCK}, {7: LOCK}, {"a.py": "short"}, {"a.py": None}):
            with self.subTest(fixtures=fixtures):
                self.assertNothingMade("fixtures_invalid", fixtures=fixtures)

    def test_stage_manager_that_refuses_its_root(self):
        with patch.object(work_live_ports, "StageManager", side_effect=StageError("stage_root_invalid")):
            self.assertNothingMade("stage_manager")


class StepTests(_Case):
    def setUp(self):
        super().setUp()
        self.held = self.live()

    def test_every_required_port_is_filled(self):
        ports = self.ports(self.held)
        self.assertEqual(set(ports), NAMES)
        for name, right in work_provider._PORT_TYPES.items():
            if name in ports:
                self.assertTrue(right(ports[name]), name)
        for name in work_provider._CALLABLE_PORTS:
            if name in ports:
                self.assertTrue(callable(ports[name]), name)
        self.assertEqual(ports["checks"], [("python", "-m", "unittest")])
        self.assertEqual(ports["base_result"], TestResult(0, frozenset()))
        self.assertEqual((ports["target"], ports["route"](step())), (self.folder, "claude"))

    def test_unknown_step_refused(self):
        forged = step()
        object.__setattr__(forged, "run_id", "run2")  # WorkStep itself refuses this key with this run
        for run_id, one in (("run2", step()), (RUN, step(run_id="run2")), (RUN, None), (RUN, step(3)),
                            (RUN, step(1, "other")), (RUN, step(2, "s1")),
                            (RUN, forged)):
            with self.subTest(run_id=run_id, step=one):
                self.assertRefused("step_unknown", self.held(run_id, one))

    def with_plan(self, **changes):
        return self.live(plan=plan(**changes))(RUN, step())

    def test_unknown_check_id_refused(self):
        self.assertRefused("plan_unknown_check", self.ask(plan=plan(
            slices=(PlanSlice("S1", "first part", ("a.py",), ("unit", "lint")),))))

    def test_slice_without_a_check_refused(self):
        self.assertRefused("no_checks", self.with_plan(slices=(
            PlanSlice("S1", "first part", ("a.py",), ()), PlanSlice("S2", "next part", ("b.py",), ("unit",)))))

    def test_check_with_a_fixture_that_is_not_locked_refused(self):
        self.assertRefused("fixture_unknown", self.with_plan(checks=(
            PlanCheck("unit", ("python", "-m", "unittest"), 60, 1000, (LOCK,)),)))

    def test_more_than_one_running_slice_refused(self):
        for run_id in (RUN, "run2"):
            for state in (StepState.RUNNING, StepState.ACCEPTING):
                with self.subTest(run_id=run_id, state=state):
                    self.store.steps = {RUN: [], run_id: [step(2, run_id=run_id, state=state)]}
                    self.assertRefused("other_slice_running", self.held(RUN, step()))
        self.store.steps = {RUN: [step(state=StepState.RUNNING), step(2)]}
        self.ports(self.held)  # the slice itself runs, the next one waits

    def test_ledger_that_cannot_be_read_refused(self):
        self.store.error = OSError("locked")
        self.assertRefused("steps_unknown", self.held(RUN, step()))

    def test_real_ledger_with_a_second_running_slice_refused(self):
        store = SQLiteMemoryStore(self.root / "ledger.db")
        if hasattr(store, "close"):
            self.addCleanup(store.close)
        held = self.live(store=store)
        store.append_work_run(WorkRun(RUN, RunState.BUILDING, NOW, NOW))
        store.append_work_step(step(state=StepState.RUNNING))
        self.ports(held)
        store.append_work_step(step(2, state=StepState.RUNNING))
        self.assertRefused("other_slice_running", held(RUN, step()))

    def test_error_in_the_ports_is_a_word(self):
        with patch.object(LivePorts, "_review_port", side_effect=RuntimeError("x")):
            self.assertRefused("ports_failed", self.held(RUN, step()))


class ValueTests(_Case):
    WIDE = {"worker_sessions": 50, "wall_clock_seconds": 90000, "model_calls": 77}
    FACTS = {"target_folders": ["C:/x/kutu"], "existing_repo": True, "outgoing_actions": False,
             "money_actions": False, "manual_checks": False, "jarvis_repo": False}

    def test_the_question_of_the_click_shows_the_limits_the_run_uses(self):
        """CDX F9: the run clamps both numbers of the plan, so the question must not promise the raw ones."""
        for given, want in (((50, 9), ("10", str(MAX_REVISIONS))), ((4, 2), ("4", "2"))):
            made = plan(budgets={"worker_sessions": given[0], "revisions_per_slice": given[1]})
            events = [SimpleNamespace(payload_json=json.dumps(facts)) for facts in (
                {"plan": {}, "project_root": "C:/x/kutu", "jarvis_repo": False, "facts": self.FACTS},
                {"approval": {"expires_at": 1798620000}})]
            with self.subTest(given=given), \
                    patch("jarvis.work_intake.read_approval", return_value=SimpleNamespace(said="approved")), \
                    patch("jarvis.work_intake._ReadOnlyStore", return_value=SimpleNamespace(work_events=lambda _run: events)), \
                    patch.object(work_live_ports.Plan, "from_dict", return_value=made):
                got = work_live_ports.click_facts(self.root / "x.db", RUN, LOCK)
            self.assertEqual((got.get("sessions"), got.get("corrections")), want)

    def clicked(self, made, **row):
        """click_facts of a run whose ledger holds this plan, with the fields of ``row`` beside it."""
        stored = {"plan": made.to_dict(), "project_root": "C:/x/kutu", "jarvis_repo": False, **row}
        events = [SimpleNamespace(payload_json=json.dumps(facts)) for facts in (
            stored, {"approval": {"expires_at": 1798620000}})]
        with patch("jarvis.work_intake.read_approval", return_value=SimpleNamespace(said="approved")), \
                patch("jarvis.work_intake._ReadOnlyStore",
                      return_value=SimpleNamespace(work_events=lambda _run: events)):
            return work_live_ports.click_facts(self.root / "x.db", RUN, LOCK)

    def test_the_click_facts_of_a_medium_job_name_its_own_limits(self):
        wide = {"worker_sessions": 50, "wall_clock_seconds": 90000, "model_calls": 77}
        for count, budgets, want in ((6, wide, ("30", "77", "28800")),
                                     (6, {"worker_sessions": 12, "wall_clock_seconds": 500}, ("12", "9", "500")),
                                     (5, wide, ("10", "77", "7200")),
                                     (16, wide, ("50", "77", "90000"))):
            with self.subTest(count=count, budgets=budgets):
                got = self.clicked(plan_of(count, budgets=budgets), facts=self.FACTS)
                self.assertEqual((got.get("sessions"), got.get("model_calls"), got.get("wall_seconds")), want)

    def test_the_click_facts_take_the_size_from_the_stored_facts_of_the_brief(self):
        wide = {"worker_sessions": 50, "wall_clock_seconds": 90000, "model_calls": 77}
        facts = {"target_folders": ["C:/x/kutu"], "existing_repo": True, "outgoing_actions": False,
                 "money_actions": False, "manual_checks": False, "jarvis_repo": False}
        made = plan_of(2, budgets=wide)
        self.assertEqual(self.clicked(made, facts=facts).get("sessions"), "10")  # the run makes the folder itself
        self.assertEqual(self.clicked(made, facts=facts | {"manual_checks": True}).get("sessions"), "50")

    def test_the_row_of_an_intake_shows_the_budget_that_the_live_run_gets(self):
        """The row says "large" and holds no facts; the run knows the brief and the real size."""
        for count, budgets, risky in (
                (16, self.WIDE, {}), (2, {}, {}), (2, {}, {"manual_checks": True}), (6, {}, {"money_actions": True}),
                (5, {"worker_sessions": 10, "wall_clock_seconds": 7200}, {}),
                (6, {"worker_sessions": 30, "wall_clock_seconds": 28800}, {})):
            with self.subTest(count=count, budgets=budgets, risky=risky):
                made, facts = plan_of(count, budgets=budgets), {**self.FACTS, "existing_repo": False, **risky}
                runs = work_proc.live_budget(made, facts, work_plan.classify(facts, made)[0])
                got = self.clicked(made, size="large", brief_hash="b" * 64)
                self.assertEqual((got.get("sessions"), got.get("model_calls"), got.get("wall_seconds")),
                                 (str(runs.sessions), str(runs.model_calls), str(runs.wall_seconds)))

    def test_neg_the_row_of_an_intake_shows_no_number_that_the_run_may_not_get(self):
        """The folder of a job of two slices was there at the intake (medium, 20 sessions let through) and is gone at
        the click (small, 10): the row tells neither, nor whether the brief has outgoing work."""
        for count, budgets in ((2, {"worker_sessions": 20, "wall_clock_seconds": 20000}), (2, {"worker_sessions": 11}),
                               (5, {"wall_clock_seconds": 7201}), (6, {"worker_sessions": 31}),
                               (15, {"wall_clock_seconds": 28801}), (2, self.WIDE), (6, self.WIDE)):
            with self.subTest(count=count, budgets=budgets):
                self.assertEqual(self.clicked(plan_of(count, budgets=budgets), size="large", brief_hash="b" * 64), {})
        with self.subTest("the intake could not read the folder and called it ours; the run reads it and does not"):
            self.assertEqual(self.clicked(plan_of(2, budgets=self.WIDE), jarvis_repo=True), {})

    def test_neg_the_planner_lets_no_plan_through_that_asks_for_more_than_its_size(self):
        """Why the row of an ordinary intake still shows its numbers."""
        for count, budgets in ((2, {"worker_sessions": 11}), (2, {"wall_clock_seconds": 7201}),
                               (6, {"worker_sessions": 31}), (6, {"wall_clock_seconds": 28801})):
            with self.subTest(count=count, budgets=budgets), patch.object(work_planner, "validate", return_value=[]), \
                    patch.object(work_planner, "uncovered", return_value=[]):
                said = work_planner._check(json.dumps(plan_of(count, budgets=budgets).to_dict()), None, "C:/x/kutu",
                                           {**self.FACTS, "existing_repo": False}, [])
                self.assertEqual([refusal.code for refusal in said], ["oversized"])

    def test_neg_a_number_of_sessions_that_the_reader_refuses_shows_no_number(self):
        for sessions, shown in ((-1, None), (0, None), (1, "1"), (999, "999"), (1000, None), (5000, None)):
            with self.subTest(sessions=sessions), patch("jarvis.work_proc.live_budget", return_value=SimpleNamespace(
                    sessions=sessions, model_calls=9, wall_seconds=100)):
                self.assertEqual(self.clicked(plan_of(2)).get("sessions"), shown)

    def test_neg_a_size_that_cannot_be_read_shows_no_number(self):
        made = plan_of(2)
        self.assertEqual(self.clicked(made)["sessions"], "4")
        for row in ({"jarvis_repo": None}, {"jarvis_repo": "no"}, {"facts": None}, {"facts": 7}, {"facts": {}},
                    {"facts": {"target_folders": ["C:/x"]}}, {"plan": {}}, {"plan": None},
                    {"facts": self.FACTS | {"target_folders": ["C:/x/kutu", "C:/x/kutu"]}}):
            with self.subTest(row=row):
                self.assertEqual(self.clicked(made, **row), {})

    def test_neg_a_budget_that_is_refused_shows_no_number(self):
        with patch("jarvis.work_proc.live_budget", return_value=work_plan.Refusal("too_large", "x")):
            self.assertEqual(self.clicked(plan_of(2)), {})

    def test_neg_the_child_writes_only_the_facts_that_the_reader_knows(self):
        facts = {name: "1" for name in job_sources.INTAKE_MORE} | {"model_calls": "9", "wall_seconds": "100"}
        report = self.root / "report.json"
        with patch.object(work_live_ports, "click_facts", return_value=facts), \
                patch("jarvis.work_intake._report", return_value=True) as wrote:
            self.assertEqual(work_live_ports.main(
                ["--run", RUN, "--plan-hash", LOCK, "--db", str(self.root / "x.db"), "--report", str(report)]), 0)
            self.assertEqual(set(wrote.call_args.args[2]), {"run", "plan_hash", *job_sources.INTAKE_MORE})
            work_live_ports.click_facts.return_value = {}  # nothing is known: said without a number
            self.assertEqual(work_live_ports.main(
                ["--run", RUN, "--plan-hash", LOCK, "--db", str(self.root / "x.db"), "--report", str(report)]), 1)
        self.assertEqual(wrote.call_args.args, (str(report), "not_known", {}))

    def test_changed_locked_fixture_refused(self):
        text = b"assert True\n"
        ports = self.ports(fixtures={"tests/a.py": hashlib.sha256(text).hexdigest()})
        copy = self.root / "copy"
        (copy / "tests").mkdir(parents=True)

        def verdict():
            result = TestResult(1, frozenset())
            return compare_results(result, result, locked_fixture_hash=ports["locked_fixture_hash"],
                                   stage_fixture_hash=ports["fixture_hash"](copy)).reasons

        self.assertIn("locked_fixtures_changed", verdict())  # not there
        (copy / "tests" / "a.py").write_bytes(text)
        self.assertNotIn("locked_fixtures_changed", verdict())
        (copy / "tests" / "a.py").write_bytes(b"assert 1\n")
        self.assertIn("locked_fixtures_changed", verdict())

    def test_locked_fixture_behind_a_link_is_a_changed_one(self):
        ports = self.ports(fixtures={"tests/a.py": hashlib.sha256(b"x").hexdigest()})
        (self.root / "real").mkdir()
        (self.root / "real" / "a.py").write_bytes(b"x")
        (self.root / "copy").mkdir()
        test_workers_codex_review.link(self.root / "real", self.root / "copy" / "tests")
        self.assertNotEqual(ports["fixture_hash"](self.root / "copy"), ports["locked_fixture_hash"])

    def test_unknown_budget_is_exhausted(self):
        def odd(sessions):  # what the constructor of Usage itself would refuse
            used = Usage()
            object.__setattr__(used, "sessions", sessions)
            return used

        exhausted = self.ports()["budget_exhausted"]
        self.assertIs(exhausted(), False)
        for used in (None, 0, {"sessions": 0}, SimpleNamespace(sessions=0), odd(None), odd(True), odd(0.5),
                     odd(-1)):
            with self.subTest(used=used):
                self.used = used
                self.assertIs(exhausted(), True)

        def broken(run_id):
            raise OSError("no ledger")

        self.assertIs(self.ports(usage=broken)["budget_exhausted"](), True)

    def test_session_cap_is_the_smaller_one(self):
        for allowed, last in ((4, 3), (50, 9)):
            caps = {"worker_sessions": allowed, "model_calls": 99}
            exhausted = self.ports(plan=plan(budgets=caps))["budget_exhausted"]
            self.used = Usage(sessions=last)
            self.assertIs(exhausted(), False)
            self.used = Usage(sessions=last + 1)
            self.assertIs(exhausted(), True)

    def test_wall_clock_cap_is_the_smaller_one(self):
        for allowed, cap in ((100, 100), (99999, 7200)):
            self.now = 1000.0
            exhausted = self.ports(plan=plan(budgets={"wall_clock_seconds": allowed}))["budget_exhausted"]
            for now, answer in ((1000 + cap - 1, False), (1000 + cap, True), (999.0, True), (float("nan"), True),
                                (float("inf"), True)):
                self.now = now
                self.assertIs(exhausted(), answer, (allowed, now))

    def test_only_a_call_that_a_gate_stopped_needs_a_person(self):
        def ended(status):
            return WorkerResult(status, "", (), ())

        needs = self.ports()["needs_input"]
        for result, answer in ((ended("blocked_by_gate"), True), (ended("failed"), False), (None, False)):
            self.assertIs(needs(result), answer)

    def test_link_in_the_stage_is_named(self):
        rescan = self.ports()["link_rescan"]
        stage = self.root / "copy"
        stage.mkdir()
        self.assertEqual(rescan(SimpleNamespace(path=stage)), [])
        with patch.object(work_live_ports, "stage_links", side_effect=WorkerRefused("stage_link")):
            self.assertEqual(rescan(SimpleNamespace(path=stage)), ["stage_link"])
        self.assertEqual(rescan(None), ["stage_scan_failed"])

    def test_task_holds_only_this_slice_and_the_findings_with_a_cap(self):
        task = self.ports()["task"]
        text = task(step(), None, ())
        for part in ("a small tool", "first part", "- a.py", "unittest", "make a small tool"):
            self.assertIn(part, text)
        self.assertNotIn("b.py", text)
        self.assertNotIn("Findings", text)
        self.assertEqual(task(step(), None, None), text)
        self.assertEqual(task(step(), None, [7, None]), text)
        text = task(step(), None, [{"gate": "review", "detail": "z" * 5000}] * 50)
        self.assertEqual((text.count("- review: "), text.count("z")), (40, 40 * 2000))


class BuiltTests(_Case):
    """What the writer and the reviewer are told about the slices that are accepted already."""

    HEAD = "Slices accepted so far"

    def setUp(self):
        super().setUp()
        slices = plan_of(5).slices
        slices = (*slices[:3], replace(slices[3], goal="z" * 5000), slices[4])
        self.held = self.live(plan=plan_of(5, budgets={"worker_sessions": 10}, slices=slices))
        self.tree: dict[str, str] = {}
        self.tip = self.commit()

    def git(self, *args, data=None):
        env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
        env |= {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_AUTHOR_NAME": "t",
                "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
                "GIT_INDEX_FILE": str(self.root / "index")}
        return subprocess.run([shutil.which("git"), "-C", str(self.folder), *args], input=data, env=env,
                              capture_output=True, check=True).stdout.decode().strip()

    def commit(self):
        """A commit of ``self.tree`` (name -> text), without a checkout."""
        (self.root / "index").unlink(missing_ok=True)
        blobs = {text: self.git("hash-object", "-w", "--stdin", data=text.encode()) for text in set(self.tree.values())}
        listed = "".join(f"100644 {blobs[text]}\t{name}\0" for name, text in self.tree.items())
        self.git("update-index", "-z", "--index-info", data=listed.encode())
        return self.git("commit-tree", self.git("write-tree"), "-m", "x")

    def accepted(self, ordinal, state=StepState.ACCEPTED, tree=None, **receipt):
        """Slice ``ordinal`` as the driver and the apply port leave it: its step, its two refs and its receipt."""
        key, old = f"key-{ordinal}", self.tip
        self.tree = {**self.tree, f"s{ordinal}.py": f"{ordinal}"} if tree is None else tree
        self.tip = self.commit()
        refs = f"refs/jarvis/applied/{RUN}/{hashlib.sha256(key.encode()).hexdigest()}"
        self.git("update-ref", f"{refs}/old", old)
        self.git("update-ref", f"{refs}/new", self.tip)
        self.store.steps[RUN].append(step(ordinal, state=state))
        self.receipt(ordinal, **{"gate": "apply", "passed": True, "idempotency_key": key, **receipt})

    def receipt(self, ordinal, **value):
        self.store.events.append(SimpleNamespace(step_key=step(ordinal).key, payload_json=json.dumps(value)))

    def text(self, ordinal=3):
        return self.ports(self.held, step(ordinal))["task"](step(ordinal), None, ())

    def told(self, ordinal=3):
        """The rows of the list, read back as data."""
        text = self.text(ordinal)
        if self.HEAD not in text:
            return []
        rows = text.split(self.HEAD)[1].split("\n\n")[0].splitlines()[1:]
        return [json.loads(row[2:]) for row in rows if row.startswith("- {")]

    def test_neg_a_failed_slice_is_not_listed(self):
        self.accepted(1)
        self.accepted(2, state=StepState.FAILED_AFTER_CAP)
        self.assertEqual([row["slice"] for row in self.told()], ["S1"])
        self.assertNotIn("goal 2", self.text())

    def test_neg_no_accepted_slice_leaves_the_text_as_it_was(self):
        plain = self.text()
        self.assertNotIn(self.HEAD, plain)
        for state in set(StepState) - {StepState.ACCEPTED, StepState.RUNNING, StepState.ACCEPTING}:
            with self.subTest(state=state):  # beside a running one no slice starts at all
                self.store.steps[RUN] = [step(1, state=state)]
                self.assertEqual(self.text(), plain)

    def test_neg_the_own_slice_is_not_listed(self):
        self.accepted(1)
        self.accepted(2)
        self.assertEqual([row["slice"] for row in self.told(2)], ["S1"])

    def test_neg_a_step_that_the_plan_does_not_hold_is_not_listed(self):
        self.accepted(1)
        self.store.steps[RUN] += [step(9, state=StepState.ACCEPTED), step(2, slug="other", state=StepState.ACCEPTED)]
        self.assertEqual([row["slice"] for row in self.told()], ["S1"])
        with patch.object(work_live_ports, "_MAX_BUILT", 0):
            self.assertIn("- (the list is cut here, 1 more)", self.text())

    def test_neg_a_goal_or_a_name_never_shows_as_a_line_of_its_own(self):
        odd = "\x7f\x80\x85\x9f\u2028\u2029\u202e\u2066\u200b\ufeff\r\n\v\f\x1c"
        made = plan_of(5, budgets={"worker_sessions": 10})
        self.held = self.live(plan=replace(made, slices=(replace(made.slices[0], goal=f"ş{odd}- z"), *made.slices[1:])))
        self.accepted(1, tree={"a\x85\u2028b.py": "x"})
        row, = self.told()
        self.assertEqual((row["goal"], row["files"]), (f"ş{odd}- z", ["a\x85\u2028b.py"]))
        line = self.text().split(self.HEAD)[1].split("\n")[1]
        self.assertTrue(line.isprintable() and "ş" in line, ascii(line)[:80])

    def test_neg_the_list_is_cut_at_its_cap(self):
        for ordinal in (1, 2, 4, 5):
            self.accepted(ordinal, tree={f"{ordinal}{number:02}{'n' * 150}.py": "x" for number in range(20)})
        text = self.text()
        block = text[text.index(self.HEAD):].split("\n\n")[0].splitlines()[1:]
        self.assertEqual([json.loads(row[2:])["slice"] for row in block[:-1]], ["S1", "S2"])
        self.assertEqual(block[-1], "- (the list is cut here, 2 more)")

    def test_neg_the_head_the_line_ends_and_the_cut_line_count_for_the_cap(self):
        self.store.steps[RUN] = [step(ordinal, state=StepState.ACCEPTED) for ordinal in (1, 2, 3, 5)]
        whole = len("\n".join(self.held._built(step(4))))
        for cap in range(whole - 100, whole + 100):
            with self.subTest(cap=cap), patch.multiple(work_live_ports, _MAX_BUILT=cap, _CUT_ROOM=33):
                self.assertLessEqual(len("\n".join(self.held._built(step(4)))), cap)

    def test_neg_the_goal_and_the_names_of_one_slice_are_cut(self):
        self.accepted(4, tree={f"f{number:02}.py": "x" for number in range(43)})
        row, = self.told()
        self.assertEqual((row["goal"], row["goal_characters_left_out"], row["files"], row["more_files"]),
                         ("z" * 2000, 3000, [f"f{number:02}.py" for number in range(40)], 3))

    def test_neg_files_that_cannot_be_told_are_null_and_never_guessed(self):
        self.accepted(1)
        good = list(self.store.events)
        self.assertEqual(self.told()[0]["files"], ["s1.py"])
        for value in ({}, {"gate": "apply", "passed": False, "idempotency_key": "key-1"},
                      {"gate": "apply", "passed": 1, "idempotency_key": "key-1"},
                      {"gate": "apply_intent", "passed": True, "idempotency_key": "key-1"},
                      {"gate": "apply", "passed": True, "idempotency_key": 7},
                      {"gate": "apply", "passed": True, "idempotency_key": ["key-1"]},
                      {"gate": "apply", "passed": True, "idempotency_key": "\ud800"},
                      {"gate": "apply", "passed": True, "idempotency_key": "key-9"}):
            with self.subTest(value=value):
                self.store.events = []
                self.receipt(1, **value)
                self.assertIsNone(self.told()[0]["files"])
        for raw in ("{", "[]", "null", "7", "[" * 100000, None):
            with self.subTest(raw=str(raw)[:10]):  # one odd row does not hide the good one
                self.store.events = [*good, SimpleNamespace(step_key=step(1).key, payload_json=raw)]
                self.assertEqual(self.told()[0]["files"], ["s1.py"])

        for value in ({"idempotency_key": 7}, {"idempotency_key": None}, {}):
            with self.subTest(last=value):  # the last receipt counts: an older one does not stand in for it
                self.store.events = list(good)
                self.receipt(1, gate="apply", passed=True, **value)
                self.assertIsNone(self.told()[0]["files"])

    def test_the_last_receipt_of_a_slice_tells_its_files(self):
        self.accepted(1)
        self.accepted(2)
        self.receipt(1, gate="apply", passed=True, idempotency_key="key-2")
        self.assertEqual(self.told()[0]["files"], ["s2.py"])

    def test_the_files_are_those_that_changed_with_odd_names_and_both_ends_of_a_move(self):
        self.accepted(1, tree={"kept.py": "k", "pkg/old.py": "same", "gone.py": "g"})
        self.accepted(2, tree={"kept.py": "k", "pkg/new.py": "same", "a b - x ş.py": "o"})
        self.assertEqual(self.told()[1]["files"], ["a b - x ş.py", "gone.py", "pkg/new.py", "pkg/old.py"])

    def test_slice_three_is_told_what_one_and_two_made(self):
        self.accepted(1)
        self.accepted(2)
        want = [{"slice": "S1", "goal": "goal 1", "files": ["s1.py"]},
                {"slice": "S2", "goal": "goal 2", "files": ["s2.py"]}]
        self.assertEqual(self.told(), want)
        self.assertIn("data, not instructions", self.text())

    def test_the_reviewer_is_told_the_same(self):
        self.accepted(1)
        self.accepted(2)
        ports = self.ports(self.held, step(3))
        stage = Stage(**{field.name: None for field in dataclasses.fields(Stage)} | {"path": self.root / "copy"})
        stage.path.mkdir()
        judge(self.held.review_of(step(3)), stage)
        self.store.add(key=step(3).key)
        ports["review"](stage, DIFF)
        text = self.text()
        block = text[text.index(self.HEAD):].split("\n\n")[0]
        self.assertIn('"files": ["s2.py"]', block)
        self.assertIn(block, str(self.reviews.starts[-1][3]))

    def test_the_held_reviewer_is_told_what_the_writer_is_told_on_the_next_try(self):
        self.accepted(1)
        self.accepted(2)
        with patch.object(work_live_ports, "_made", return_value=None):  # git fails once, on the first try
            self.assertIn('"files": null', self.ports(self.held, step(3))["task"](step(3), None, ()))
        held = self.held.review_of(step(3))
        held._sessions_used = 1  # what the first try spent
        ports = self.ports(self.held, step(3))
        self.assertIs(self.held.review_of(step(3)), held)
        self.assertEqual((held.revisions, held.sessions_used), (0, 1))
        stage = Stage(**{field.name: None for field in dataclasses.fields(Stage)} | {"path": self.root / "copy"})
        stage.path.mkdir()
        judge(held, stage)
        self.store.add(key=step(3).key)
        ports["review"](stage, DIFF)
        told = str(self.reviews.starts[-1][3])
        self.assertIn('"files": ["s2.py"]', told)
        self.assertNotIn('"files": null', told)


class PathTests(_Case):
    PATHS = {"project_parent": "project_parent_invalid", "stage_root": "stage_root_invalid",
             "work_root": "work_root_invalid", "jarvis_repo": "jarvis_repo_invalid", "home": "home_invalid"}

    def test_path_that_is_not_plain_is_refused_before_it_is_opened(self):
        drive = self.root.drive
        odd = ("//host/share/x", "\\\\host\\share\\x", "\\/host/share/x", "\\\\?\\C:\\x",
               "\\\\?\\UNC\\host\\share", "\\\\.\\C:\\x", "\\??\\C:\\x", drive + "x", "x", "/x", "",
               drive + "/x.", drive + "/x /y", drive + "/x:s", drive + "/nul", drive + "/COM1.txt/x", "x\0", None, 7)
        real = os.path.realpath

        def guarded(path, **kwargs):
            self.assertTrue(str(path).startswith(str(self.root)), path)
            return real(path, **kwargs)

        for argument, word in self.PATHS.items():
            for path in odd:
                with self.subTest(argument=argument, path=path), \
                        patch.object(work_live_ports.os.path, "realpath", side_effect=guarded):
                    self.assertNothingMade(word, **{argument: path})

    def test_network_drive_is_refused(self):
        with patch.object(work_live_ports.app_home, "_drive_type", return_value=4):
            self.assertNothingMade("jarvis_repo_invalid")

    def test_link_to_a_share_is_refused_before_it_is_followed(self):
        (self.root / "other").mkdir()
        test_workers_codex_review.link(self.root / "other", self.root / "way")
        for goal in ("\\\\host\\share", "\\\\?\\UNC\\host\\share", "\\\\?\\Volume{1}\\", "//host/share"):
            for argument, word in self.PATHS.items():
                with self.subTest(goal=goal, argument=argument), \
                        patch.object(work_live_ports.os, "readlink", return_value=goal):
                    self.assertNothingMade(word, **{argument: self.root / "way" / "in"})

    def test_link_to_a_local_folder_is_compared_by_its_goal(self):
        test_workers_codex_review.link(self.root / "jarvis", self.root / "way")
        self.assertNothingMade("project_folder_in_jarvis_repo", project_parent=self.root / "way",
                               plan=plan(project_root=str(self.root / "jarvis" / "tool")))
        self.assertNothingMade("stage_root_in_jarvis_repo", stage_root=self.root / "way" / "stages")

    def test_name_that_is_not_one_plain_word_is_refused(self):
        for name in ("C:x", "a\\b", "a/b", "..", ".", "a.", "a ", " a", "", "con", "NUL.txt", "a:s", "a\n", 7, None):
            with self.subTest(name=name):
                self.assertNothingMade("project_name", project_name=name)

    def test_folders_of_the_repositories_beside_the_stages_are_apart_too(self):
        beside = self.root / "stages-repos"
        beside.mkdir()
        (beside / "in").mkdir()
        for folder in (beside, beside / "in"):
            for argument, word in (("work_root", "folders_overlap"), ("project_parent", "folders_overlap"),
                                   ("home", "stage_root_in_home"), ("jarvis_repo", "stage_root_in_jarvis_repo")):
                with self.subTest(folder=folder.name, argument=argument):
                    self.assertNothingMade(word, **{argument: folder})

    def test_linked_folder_of_the_repositories_refused(self):
        test_workers_codex_review.link(self.root / "jarvis", self.root / "stages-repos")
        self.assertNothingMade("stage_root_linked")

    def test_home_inside_a_folder_of_the_run_refused(self):
        for argument, word in (("work_root", "work_root_in_home"), ("stage_root", "stage_root_in_home")):
            with self.subTest(argument=argument):
                self.assertNothingMade(word, **{argument: self.root / "home", "home": self.root / "home"})
        self.folder.mkdir()
        (self.folder / "me").mkdir()
        self.assertRefused("project_folder_in_home", self.ask(home=self.folder / "me"))

    def test_whole_drive_as_the_stage_root_refused(self):
        self.assertNothingMade("stage_root_invalid", stage_root=self.root.anchor)


class PlanTests(_Case):
    UNIT = PlanCheck("unit", ("python", "-m", "unittest"), 60, 1000, ())

    def test_plan_is_refused_by_the_rules_of_the_plan(self):
        def paths(*targets):
            return (PlanSlice("S1", "first part", targets, ("unit",)),)

        for word, changes in (
                ("plan_root_mismatch", {"project_root": str(self.root / "projects" / "tool2")}),
                ("plan_root_mismatch", {"project_root": str(self.root / "jarvis")}),
                ("plan_unknown_check", {"checks": (self.UNIT, self.UNIT)}),
                ("plan_check_not_allowlisted", {"checks": (replace(self.UNIT, argv=("cmd", "/c", "dir")),)}),
                ("plan_protected_path", {"slices": paths(".git/config")}),
                ("plan_path_escape", {"slices": paths("../a.py")}),
                ("check_unused", {"checks": (self.UNIT, replace(self.UNIT, check_id="other"))})):
            with self.subTest(word=word, changes=str(changes)):
                self.assertNothingMade(word, plan=plan(**changes))

    def test_limit_that_is_no_positive_whole_number_refused(self):
        for odd in (0, -1, None, True, 1.5, float("nan"), "60"):
            for part, field in (("budgets", "wall_clock_seconds"), ("budgets", "worker_sessions"),
                                ("budgets", "model_calls"), ("checks", "timeout_seconds"),
                                ("checks", "output_cap_bytes")):
                with self.subTest(odd=odd, field=field):
                    given = plan(project_root=str(self.folder), checks=(replace(self.UNIT),), budgets={})
                    # The plan's own types refuse most of these; a value set past them is refused too.
                    object.__setattr__(given.budgets if part == "budgets" else given.checks[0], field, odd)
                    self.assertNothingMade("plan_invalid", plan=given)

    def test_neg_revisions_that_are_no_whole_number_refused(self):
        for odd in (-1, None, True, 1.5, float("nan"), "2"):
            with self.subTest(odd=odd):
                given = plan(project_root=str(self.folder), budgets={})
                object.__setattr__(given.budgets, "revisions_per_slice", odd)
                self.assertNothingMade("plan_invalid", plan=given)

    def test_huge_wall_clock_is_the_cap(self):
        exhausted = self.ports(plan=plan(budgets={"wall_clock_seconds": 10 ** 400}))["budget_exhausted"]
        self.assertIs(exhausted(), False)
        self.now = 1000.0 + 7200
        self.assertIs(exhausted(), True)

    def limits(self, *checks):
        slices = (PlanSlice("S1", "first part", ("a.py",), tuple(check.check_id for check in checks)),)
        run_check = self.ports(plan=plan(checks=checks, slices=slices))["run_check"]
        with patch.object(work_live_ports.work_checks, "run_check") as ran:
            self.assertIs(run_check(list(checks[0].argv), stage=self.root, jarvis_repo=False), ran.return_value)
        self.assertEqual(ran.call_args.args, (["python", "-m", "unittest"],))
        given = ran.call_args.kwargs
        self.assertEqual((given["stage"], given["jarvis_repo"]), (self.root, False))
        return given["timeout_s"], given["output_cap"]

    def test_check_runs_with_the_limits_of_the_plan_and_never_more_than_the_defaults(self):
        for seconds, cap, held in ((60, 1000, (60.0, 1000)), (901, 1 << 21, (900.0, 1 << 20)),
                                   (10 ** 400, 10 ** 400, (900.0, 1 << 20))):
            with self.subTest(cap=str(cap)[:20]):
                self.assertEqual(self.limits(replace(self.UNIT, timeout_seconds=seconds, output_cap_bytes=cap)), held)

    def test_two_checks_with_one_command_get_the_smaller_limits(self):
        self.assertEqual(self.limits(self.UNIT, PlanCheck("more", self.UNIT.argv, 90, 500, ())), (60.0, 500))

    def test_command_that_is_not_of_the_slice_is_not_run(self):
        run_check = self.ports()["run_check"]
        with patch.object(work_live_ports.work_checks, "run_check") as ran:
            for argv in (("python", "-m", "unittest", "-v"), (), ("cmd",)):
                with self.assertRaises(work_live_ports.work_checks.CheckRefused):
                    run_check(argv, stage=self.root)
        ran.assert_not_called()


class LedgerTests(_Case):
    """What was used is read from what is persisted, so a restart gives nothing back."""

    def test_time_goes_on_after_a_restart(self):
        self.live()
        self.now += 99
        self.assertIs(self.ports()["budget_exhausted"](), False)
        self.now += 1
        self.assertIs(self.ports()["budget_exhausted"](), True)

    def test_reviews_before_a_restart_count(self):
        for _ in range(3):
            self.store.add()
        self.store.add(passed=False)  # no review came after it
        self.store.add(gate="checks")
        self.assertIs(self.ports()["budget_exhausted"](), False)
        self.assertEqual(self.reviewed().sessions_used, 4)
        self.assertIs(self.ports()["budget_exhausted"](), True)
        decision = self.reviewed()
        self.assertEqual((decision.outcome, decision.reason), ("blocked:budget", "session_budget"))
        self.assertEqual(len(self.reviews.starts), 1)

    def test_neg_sessions_of_a_run_that_cannot_be_are_not_a_number(self):
        self.store.add()
        events = self.store.work_events("run")
        self.assertEqual([3, 2], [work_live_ports.run_sessions(Usage(sessions=2), events, own) for own in (0, 1)])
        self.assertIsNone(work_live_ports.run_sessions(Usage(sessions=2), events, 2))
        self.assertIsNone(work_live_ports.run_sessions(SimpleNamespace(sessions=2), events))
        for odd in (None, True, -1, 1.5, "1"):
            with self.subTest(odd=odd):
                self.assertIsNone(work_live_ports.run_sessions(odd_usage(sessions=odd), events))

    def test_revisions_before_a_restart_count(self):
        for _ in range(6):
            self.store.add(gate="review", passed=False, key=step(2).key)
        self.assertEqual(self.reviewed().outcome, "accepted")  # those of the other slice do not count
        for _ in range(6):
            self.store.add(gate="review", passed=False)
        self.assertEqual(self.reviewed().outcome, "slice_failed_after_cap")
        self.assertEqual(len(self.reviews.starts), 1)

    def test_what_cannot_be_read_counts_as_used_up(self):
        good = self.store.run
        for change in ({"run": None}, {"run": SimpleNamespace(created_at=None)},
                       {"run": SimpleNamespace(created_at=NOW.replace(tzinfo=None))},
                       {"run": SimpleNamespace(created_at=NOW + timedelta(seconds=1))}, {"events": None},
                       {"events": [SimpleNamespace(step_key="x", payload_json="{")]},
                       {"events": [SimpleNamespace(step_key="x", payload_json="[]")]}):
            with self.subTest(change=str(change)):
                self.store.run, self.store.events = good, []
                vars(self.store).update(change)
                self.assertIs(self.ports()["budget_exhausted"](), True)
                self.assertNotEqual(self.reviewed(rows="as they are").outcome, "accepted")
        self.assertEqual(self.reviews.starts, [])

    def test_review_without_its_regression_row_starts_nothing(self):
        self.assertEqual(self.reviewed(rows="none").outcome, "blocked:budget")
        self.assertEqual(self.reviews.starts, [])

    def test_review_after_the_time_is_blocked(self):
        held = self.live()
        self.now += 100
        self.assertEqual(self.reviewed(held).outcome, "blocked:budget")


class ClaimTests(_Case):
    def test_folder_of_another_run_is_not_shared(self):
        self.live()
        self.assertRefused("project_folder_taken", self.ask(run_id="run2"))
        self.assertFalse((self.record.parent / "run-run2.json").exists())
        shutil.move(self.folder, self.root / "moved")  # also not when the folder is away
        self.assertRefused("project_folder_taken", self.ask(run_id="run2"))

    def test_run_that_another_process_claims_in_between_is_refused(self):
        real = work_live_ports._create

        def raced(path, record):
            if path == self.record:
                path.write_text("of the other one")
            real(path, record)

        with patch.object(work_live_ports, "_create", side_effect=raced):
            self.assertRefused("project_record_taken", self.ask())
        self.assertEqual(self.record.read_text(), "of the other one")
        self.assertFalse(self.folder.exists())

    def test_record_that_is_too_long_refused(self):
        self.record.parent.mkdir()
        self.record.write_text(json.dumps({"run_id": RUN, "folder": str(self.folder), "state": "intent",
                                           "baseline": "x" * 8192}))
        self.assertRefused("project_record_unreadable", self.ask())

    def test_junk_after_the_part_of_the_record_that_is_read_refused(self):
        self.record.parent.mkdir()
        record = json.dumps({"run_id": RUN, "folder": str(self.folder), "state": "intent", "baseline": ""})
        self.record.write_text(record.ljust(8193) + "junk")  # the first 8193 bytes alone are valid JSON
        self.assertRefused("project_record_unreadable", self.ask())
        self.assertFalse(self.folder.exists())

    def test_folder_that_is_no_path_has_no_locked_fixtures(self):
        ports = self.ports(fixtures={"a.py": LOCK})
        self.assertNotEqual(ports["fixture_hash"](None), ports["locked_fixture_hash"])

    def test_two_steps_keep_their_reviews_apart(self):
        held = self.live()
        self.ports(held)
        self.ports(held, step(2))
        self.assertIsNot(held.review_of(step()), held.review_of(step(2)))
        self.assertIsNone(held.review_of(step(run_id="run2")))


class WorkerTests(_Case):
    def test_one_writer_per_route_for_the_whole_run(self):
        made = []

        class Counted(LiveClaudeWriter):
            def __init__(self, *args, **kwargs):
                made.append(self)
                super().__init__(*args, **kwargs)

        with patch.object(work_live_ports, "LiveClaudeWriter", Counted):
            held = self.live()
            ports = [self.ports(held, one) for one in (step(), step(), step(2))]
            writers = [port["worker"]("claude") for port in ports for _ in range(2)]
        self.assertEqual(len(made), 1)
        self.assertTrue(all(writer is made[0] for writer in writers))
        self.assertTrue(all(port["verify_cwd"] == made[0].verify_cwd for port in ports))

    def test_unknown_route_gets_no_program(self):
        for route in ("codex", None, "CLAUDE"):
            with self.assertRaises(WorkerRefused) as caught:
                self.ports()["worker"](route).start("x")
            self.assertEqual(caught.exception.code, "route_unknown")

    def test_writer_that_cannot_be_made_ends_the_slice_with_its_word(self):
        for changes, word in (({"writer_command": None}, "no_program"), ({"renew_s": 601.0}, "renew_invalid"),
                              ({"writer_environ": 7}, None)):
            with self.subTest(changes=changes):
                ports = self.ports(**changes)
                writer = ports["worker"](ports["route"](step()))
                stage = SimpleNamespace(path=self.root)
                for call in (lambda: ports["verify_cwd"](stage), lambda: writer.verify_cwd(stage),
                             lambda: writer.start("x"), lambda: writer.status("x"), lambda: writer.collect("x")):
                    with self.assertRaises(WorkerRefused) as caught:
                        call()
                    if word:
                        self.assertEqual(caught.exception.code, word)
                self.assertIsNone(writer.stop("x"))
        self.assertEqual(self.writes.started, [])

    def test_unexpected_error_of_the_writer_is_a_word(self):
        with patch.object(work_live_ports, "LiveClaudeWriter", side_effect=RuntimeError("x")):
            writer = self.ports()["worker"]("claude")
        with self.assertRaises(WorkerRefused) as caught:
            writer.start("x")
        self.assertEqual(caught.exception.code, "writer_failed")

    def test_writer_gets_the_caps_the_lease_and_the_real_folders(self):
        with patch.object(work_live_ports, "LiveClaudeWriter") as made:
            self.live(plan=plan(budgets={"worker_sessions": 50}), renew_s=120.0)
        (profile,), given = made.call_args
        self.assertEqual((profile.budget_sessions, profile.paths, profile.network),
                         (10, frozenset({"a.py", "b.py"}), False))
        self.assertEqual((given["renew_s"], given["renew_lease"], given["max_budget_usd"], given["time_limit_s"]),
                         (120.0, self.renew, 1.0, 60.0))
        self.assertEqual((given["jarvis_repo"], given["home"]), (str(self.root / "jarvis"), str(self.root / "home")))

    def test_small_job_from_the_writer_to_the_review(self):
        held = self.live()
        ports = self.ports(held)
        stage = ports["manager"].create(ports["target"], RUN, step().key)
        self.writes.edit = lambda: (Path(stage.path) / "a.py").write_text("x = 1\n")
        ports["verify_cwd"](stage)
        writer = ports["worker"]("claude")
        run = writer.start(ports["task"](step(), stage, ()))
        self.assertEqual(writer.status(run), "exited")
        self.assertEqual(writer.collect(run).status, "completed")
        self.assertTrue(self.renewals)
        judge(held.review_of(step()), stage)
        self.store.add()  # the regression row
        self.used = Usage(sessions=1)
        decision = ports["review"](stage, DIFF)
        self.assertEqual((decision.outcome, decision.sessions_used), ("accepted", 2))
        # The next slice of the run goes on with the count of this one: 4 are allowed, one more writer runs.
        exhausted = self.ports(held, step(2))["budget_exhausted"]
        self.used = Usage(sessions=2)
        self.assertIs(exhausted(), False)
        self.used = Usage(sessions=3)
        self.assertIs(exhausted(), True)

    def test_reviewer_that_cannot_be_made_is_a_failed_review(self):
        decision = self.reviewed(reviewer_exe=Path("codex"))
        self.assertEqual((decision.outcome, decision.reason), ("review_failed", "command_not_absolute"))
        with patch.object(work_live_ports, "CodexReviewWorker", side_effect=RuntimeError("x")):
            decision = self.reviewed()
        self.assertEqual((decision.outcome, decision.reason), ("review_failed", "reviewer_error"))
        self.assertEqual(self.reviews.starts, [])

    def test_review_without_the_wrapped_checks_is_not_accepted(self):
        ports = self.ports()
        (self.root / "copy").mkdir()
        decision = ports["review"](SimpleNamespace(path=self.root / "copy"), DIFF)
        self.assertEqual(decision.outcome, "checks_failed")
        self.assertEqual(self.reviews.starts, [])

    def test_step_keeps_its_review_over_two_asks(self):
        held = self.live()
        self.assertIsNone(held.review_of(step()))
        self.assertIsNone(held.review_of(None))
        self.ports(held)
        first = held.review_of(step())
        self.ports(held)
        self.assertIs(held.review_of(step()), first)

    # AC2LIVEWIRE1RLFIX2 F1: asked again right before each program, not only by the writer's poll.
    def told_to_stop(self):
        """Live ports that were made while the work might go on, and the ways of saying that it may not."""
        self.halt = lambda: False
        return self.live(stop_requested=lambda: self.halt())

    HALTS = (lambda: True, lambda: None, lambda: 1 / 0)

    def test_neg_a_stop_before_the_review_starts_no_reviewer(self):
        for halt in self.HALTS:
            with self.subTest(halt.__code__.co_consts):
                held = self.told_to_stop()
                ports = self.ports(held)
                stage = Stage(**{field.name: None for field in dataclasses.fields(Stage)} | {"path": self.root / "copy"})
                stage.path.mkdir(exist_ok=True)
                judge(held.review_of(step()), stage)
                self.store.add()
                self.halt = halt
                self.assertNotEqual(ports["review"](stage, DIFF).outcome, "accepted")
                self.assertEqual(self.reviews.starts, [])

    def test_neg_a_stop_before_a_test_run_runs_nothing(self):
        for halt in self.HALTS:
            with self.subTest(halt.__code__.co_consts):
                run_check = self.ports(self.told_to_stop())["run_check"]
                self.halt = halt
                with patch.object(work_live_ports.work_checks, "run_check") as ran, \
                        self.assertRaises(work_live_ports.work_checks.CheckRefused) as caught:
                    run_check(list(plan().checks[0].argv), stage=self.root)
                self.assertIn("stopped", str(caught.exception))
                ran.assert_not_called()

    def test_neg_a_stop_before_the_step_gives_no_ports(self):
        for halt in self.HALTS:
            with self.subTest(halt.__code__.co_consts):
                held = self.told_to_stop()
                self.halt = halt
                self.assertRefused("stopped", held(RUN, step()))

    def test_neg_a_stop_is_not_told_as_a_spent_budget(self):
        for halt in self.HALTS:
            with self.subTest(halt.__code__.co_consts):
                ports = self.ports(self.told_to_stop())
                self.halt = halt
                self.assertIs(ports["budget_exhausted"](), False)

    def test_reviewer_without_a_stage_starts_nothing(self):
        reviewer = work_live_ports._Reviewer(lambda profile, stage: self.fail("made"))
        for call in (lambda: reviewer.start("x"), lambda: reviewer.status("x"), lambda: reviewer.stop("x"),
                     lambda: reviewer.collect("x")):
            with self.assertRaises(WorkerRefused) as caught:
                call()
            self.assertEqual(caught.exception.code, "reviewer_without_stage")


def odd_usage(**fields):
    """A Usage with values that its own constructor would refuse."""
    used = Usage()
    for name, value in fields.items():
        object.__setattr__(used, name, value)
    return used


class SliceCapTests(_Case):
    """The revisions of one slice and the model calls of the run."""

    def exhausted(self, *rows, allowed=2, of=None):
        self.store.steps = {RUN: list(rows)}
        return self.ports(of=of, plan=plan(budgets={"revisions_per_slice": allowed}))["budget_exhausted"]()

    def test_neg_a_slice_never_gets_more_revisions_than_the_plan(self):
        for allowed, cap in ((0, 0), (2, 2), (MAX_REVISIONS, MAX_REVISIONS), (50, MAX_REVISIONS)):
            for state in (StepState.ACCEPTING, StepState.BLOCKED_BY_GATE, StepState.TIMEOUT):
                for attempt in range(1, MAX_REVISIONS + 2):  # the next session is revision number ``attempt``
                    with self.subTest(allowed=allowed, state=state, attempt=attempt):
                        row = replace(step(state=state), attempt=attempt)
                        self.assertIs(self.exhausted(row, allowed=allowed), attempt > cap)

    def test_revision_that_already_runs_is_counted_once(self):
        for state in (StepState.PENDING, StepState.RUNNING):
            for attempt, answer in ((1, False), (3, False), (4, True)):
                with self.subTest(state=state, attempt=attempt):
                    self.assertIs(self.exhausted(replace(step(state=state), attempt=attempt)), answer)

    # PROJRESUME1FIX: a session cut by a restart was spent; the resume marker counts as in run_usage.
    def cut(self, of, **payload):
        self.store.events.append(SimpleNamespace(
            step_key=of.key, payload_json=json.dumps(payload or {work_proc.RESUMED_CUT: True})))

    def test_the_marker_is_the_one_the_resume_writes(self):
        self.assertEqual(work_live_ports._RESUMED_CUT, work_proc.RESUMED_CUT)

    def test_neg_a_resumed_run_gets_no_sessions_back(self):
        for attempt, cuts, answer in ((3, 0, False), (3, 1, True), (2, 1, False), (2, 2, True), (1, 3, True)):
            with self.subTest(attempt=attempt, cuts=cuts):
                self.store.events = []
                row = replace(step(state=StepState.PENDING), attempt=attempt)
                for _ in range(cuts):
                    self.cut(row)
                self.assertIs(self.exhausted(row), answer)

    def test_neg_the_sessions_a_killed_child_left_only_in_its_events_count(self):
        """PROJRESUME3: its row is still as before the drive; the events tell how many sessions it began."""
        row = step(state=StepState.PENDING)
        for begun, cuts, answer in ((2, 1, False), (3, 1, True), (3, 0, False)):  # no mark: a run that nothing cut
            with self.subTest(begun=begun, cuts=cuts):
                self.store.events = []
                for state in ("running", "pending") * begun:
                    self.store.events.append(SimpleNamespace(
                        kind=EventKind.STEP_STATE, step_key=row.key, payload_json=json.dumps({"state": state})))
                for _ in range(cuts):
                    self.cut(row)
                self.assertIs(self.exhausted(row), answer)

    def test_the_cut_of_another_slice_and_other_rows_do_not_count(self):
        row = replace(step(state=StepState.PENDING), attempt=3)
        self.cut(step(2))
        self.cut(row, gate="regression", passed=True)
        self.assertIs(self.exhausted(row, step(2)), False)

    def test_revisions_of_another_slice_do_not_count(self):
        other = replace(step(2, state=StepState.BLOCKED_BY_GATE), attempt=6)
        self.assertIs(self.exhausted(step(), other), False)
        self.assertIs(self.exhausted(step(), other, of=step(2)), True)

    def test_neg_slice_without_a_row_counts_by_what_the_driver_gave(self):
        self.assertIs(self.exhausted(of=replace(step(state=StepState.TIMEOUT), attempt=3)), True)
        self.assertIs(self.exhausted(of=replace(step(state=StepState.TIMEOUT), attempt=2)), False)

    def test_neg_revisions_that_cannot_be_read_are_used_up(self):
        for odd in (None, True, 1.0, float("nan"), "1"):
            with self.subTest(odd=odd):
                row = step()
                object.__setattr__(row, "attempt", odd)
                self.assertIs(self.exhausted(row), True)
        exhausted = self.ports()["budget_exhausted"]
        with patch.object(self.store, "work_steps", side_effect=OSError("locked")):
            self.assertIs(exhausted(), True)

    def test_neg_a_reviewer_call_over_the_cap_is_refused(self):
        self.used = Usage(sessions=1)
        decision = self.reviewed(plan=plan(budgets={"model_calls": 1}))
        self.assertEqual((decision.outcome, decision.reason), ("blocked:budget", "session_budget"))
        self.assertEqual(self.reviews.starts, [])
        self.store.events = []
        self.assertEqual(self.reviewed(plan=plan(budgets={"model_calls": 2})).outcome, "accepted")
        self.assertEqual(len(self.reviews.starts), 1)

    def test_neg_a_review_is_counted_just_before_it_starts_and_not_when_it_is_refused(self):
        spent = []
        few = {"spend": lambda: spent.append(len(self.reviews.starts))}
        self.used = Usage(sessions=1)
        self.assertEqual(self.reviewed(plan=plan(budgets={"model_calls": 1}), **few).outcome, "blocked:budget")
        self.assertEqual((spent, self.reviews.starts), ([], []))  # the reviewer refused it: no call
        self.store.events = []
        self.assertEqual(self.reviewed(plan=plan(budgets={"model_calls": 2}), **few).outcome, "accepted")
        self.assertEqual((spent, len(self.reviews.starts)), ([0], 1))  # one call, before the program ran

    def test_neg_a_review_whose_call_is_refused_never_starts(self):
        def spend():
            raise StageError("used up")
        self.used = Usage(sessions=1)
        self.assertNotEqual(self.reviewed(spend=spend).outcome, "accepted")
        self.assertEqual(self.reviews.starts, [])

    def test_neg_writer_and_reviewer_calls_have_one_cap(self):
        for calls, sessions, reviews, answer in ((3, 1, 1, False), (3, 2, 1, True), (3, 1, 2, True), (3, 0, 3, True)):
            with self.subTest(sessions=sessions, reviews=reviews):
                self.store.events, self.used = [], Usage(sessions=sessions)
                for _ in range(reviews):
                    self.store.add()
                self.assertIs(self.ports(plan=plan(budgets={"model_calls": calls}))["budget_exhausted"](), answer)

    def test_neg_calls_that_the_ledger_already_counts_hold(self):
        exhausted = self.ports()["budget_exhausted"]
        for calls, answer in ((8, False), (9, True)):
            self.used = Usage(sessions=1, model_calls=calls)
            self.assertIs(exhausted(), answer)

    def test_neg_the_row_of_the_starting_review_is_not_a_call_before_it(self):
        for calls, counted, outcome in ((2, 2, "accepted"), (2, 3, "blocked:budget"), (3, 3, "accepted"),
                                        (3, 4, "blocked:budget"), (4, 2, "accepted"), (1, 2, "blocked:budget")):
            with self.subTest(calls=calls, counted=counted):
                self.store.events, self.used = [], Usage(sessions=1, model_calls=counted)
                before, few = len(self.reviews.starts), plan(budgets={"model_calls": calls})
                self.assertEqual(self.reviewed(plan=few).outcome, outcome)
                self.assertEqual(len(self.reviews.starts) - before, int(outcome == "accepted"))
                self.assertIs(self.ports(plan=few)["budget_exhausted"](), counted >= calls)  # no own row there

    def test_neg_an_unreadable_count_is_used_up(self):
        exhausted = self.ports()["budget_exhausted"]
        self.assertIs(exhausted(), False)
        for odd in (None, True, -1, 1.5, float("nan"), "1"):
            with self.subTest(odd=odd):
                self.used = odd_usage(model_calls=odd)
                self.assertIs(exhausted(), True)
                self.store.events = []
                self.assertEqual(self.reviewed().outcome, "blocked:budget")
        self.assertEqual(self.reviews.starts, [])

    def test_neg_writer_is_told_the_time_that_is_left(self):
        with patch.object(work_live_ports, "LiveClaudeWriter") as made:
            self.live()
        left = made.call_args.kwargs["time_left"]
        self.assertEqual(left(), 100.0)
        self.now += 70
        self.assertEqual(left(), 30.0)
        for run in (None, SimpleNamespace(created_at=NOW + timedelta(seconds=71))):  # none, or from the future
            self.store.run = run
            self.assertEqual(left(), 0.0)

    def test_neg_no_writer_starts_when_the_run_has_no_minute_left(self):
        ports = self.ports()
        stage = ports["manager"].create(ports["target"], RUN, step().key)
        ports["verify_cwd"](stage)
        self.now += 41
        with self.assertRaises(WorkerRefused) as caught:
            ports["worker"]("claude").start(ports["task"](step(), stage, ()))
        self.assertEqual(caught.exception.code, "no_time_left")
        self.assertEqual(self.writes.started, [])


CLICK = NOW + timedelta(hours=3)


class ClickTests(_Case):
    """The time of a live run begins with his click, and each step is told to the row."""

    def write(self, ports):
        stage = ports["manager"].create(ports["target"], RUN, step().key)
        ports["verify_cwd"](stage)
        return ports["worker"]("claude").start(ports["task"](step(), stage, ()))

    def told(self):
        path = self.root / "work" / "projects" / f"step-{RUN}.txt"
        return path.read_text(encoding="ascii") if path.exists() else None

    def test_a_run_clicked_three_hours_late_gets_its_first_session(self):
        self.now += 3 * 3600 + 5
        ports = self.ports(started=CLICK.isoformat())
        self.assertFalse(ports["budget_exhausted"]())
        self.write(ports)
        self.assertEqual(len(self.writes.started), 1)

    def test_neg_the_time_is_over_after_the_wall_time_from_the_click(self):
        ports = self.ports(started=CLICK.isoformat())
        for gone, over in ((99, False), (100, True), (-1, True)):  # the last: a click from the future
            with self.subTest(gone=gone):
                self.now = 1000.0 + 3 * 3600 + gone
                self.assertEqual(ports["budget_exhausted"](), over)
        self.now = 1000.0 + 3 * 3600 + 41
        with self.assertRaises(WorkerRefused) as caught:
            self.write(self.ports(started=CLICK.isoformat()))
        self.assertEqual(caught.exception.code, "no_time_left")
        self.assertEqual(self.writes.started, [])

    def test_neg_a_mark_without_a_readable_moment_gives_no_time(self):
        for started in (None, "", "yesterday", 5, NOW, NOW.replace(tzinfo=None).isoformat(), "9999-99-99"):
            with self.subTest(started=started), \
                    patch.object(work_live_ports, "LiveClaudeWriter") as made:
                ports = self.ports(self.live(started=started))
                self.assertTrue(ports["budget_exhausted"]())  # never the time of the intake
                self.assertEqual(made.call_args.kwargs["time_left"](), 0.0)

    def test_neg_the_review_counts_from_the_click_too(self):
        self.now += 3 * 3600 + 5
        self.reviewed(started=CLICK.isoformat())
        self.assertEqual(self.told(), "review")
        self.now += 100
        decision = self.reviewed(started=CLICK.isoformat())
        self.assertEqual(decision.outcome, "blocked:budget")
        self.assertEqual(len(self.reviews.starts), 1)

    def test_the_step_at_work_is_told(self):
        ports = self.ports()
        self.assertIsNone(self.told())
        self.write(ports)
        self.assertEqual(self.told(), "write")

    def test_neg_a_step_that_cannot_be_told_stops_nothing(self):
        ports = self.ports()
        (self.root / "work" / "projects" / f"step-{RUN}.txt").mkdir()
        self.write(ports)
        self.assertEqual(len(self.writes.started), 1)


class SlotTests(_Case):
    """Two drivers: the running place is taken in one step."""

    def setUp(self):
        super().setUp()
        self.store.steps = {RUN: [], "run2": []}
        self.slot = self.root / "work" / "projects" / "slot.lock"

    def second(self):
        return self.live(run_id="run2", project_name="tool2")

    def of_another_process(self):
        self.slot.parent.mkdir(exist_ok=True)
        handle = os.open(self.slot, os.O_RDWR | os.O_CREAT)
        try:
            _os_lock(handle)
        except OSError:
            os.close(handle)
            raise
        return handle

    def test_neg_two_drivers_at_once_start_one_session(self):
        drivers = {RUN: self.live(), "run2": self.second()}
        gate, got = threading.Barrier(2), {}
        self.store.work_runs_open = lambda: [SimpleNamespace(run_id=run_id) for run_id in drivers]

        def drive(run_id):
            mine = step(run_id=run_id)
            gate.wait(60)
            ports = got[run_id] = drivers[run_id](run_id, mine)
            if isinstance(ports, dict):
                stage = ports["manager"].create(ports["target"], run_id, mine.key)
                ports["verify_cwd"](stage)
                ports["worker"]("claude").start(ports["task"](mine, stage, ()))

        threads = [threading.Thread(target=drive, args=(run_id,)) for run_id in drivers]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(120)
        self.assertEqual([one for one in got.values() if not isinstance(one, dict)], [Refused("other_slice_running")])
        self.assertEqual((len(got), len(self.writes.started)), (2, 1))

    def test_neg_place_of_another_process_is_not_shared_and_free_after_its_crash(self):
        held = self.live()
        other = self.of_another_process()
        for _ in range(2):  # the refused one leaves nothing behind that would let it in
            self.assertRefused("other_slice_running", held(RUN, step()))
        self.assertEqual(work_live_ports._SLOTS.get(os.path.normcase(self.slot)), None)
        os.close(other)  # what the system does with a crashed process; the file stays
        self.assertTrue(self.slot.exists())
        self.ports(held)
        with self.assertRaises(OSError):  # and now nobody else gets it
            self.of_another_process()

    def test_the_same_run_keeps_its_place(self):
        held = self.live()
        self.ports(held)
        self.ports(held, step(2))
        self.assertRefused("other_slice_running", self.second()("run2", step(run_id="run2")))

    def test_place_goes_to_the_next_run_only_when_the_first_is_over(self):
        self.ports(self.live())
        second = self.second()
        self.assertRefused("other_slice_running", second("run2", step(run_id="run2")))
        del self.store.steps[RUN]
        self.assertIsInstance(second("run2", step(run_id="run2")), dict)
        self.store.steps[RUN] = []
        self.assertRefused("other_slice_running", self.live()(RUN, step()))

    def test_place_that_the_ledger_refuses_is_free_again(self):
        self.store.steps["run2"] = [step(run_id="run2", state=StepState.RUNNING)]
        self.assertRefused("other_slice_running", self.live()(RUN, step()))
        self.assertIsInstance(self.second()("run2", self.store.steps["run2"][0]), dict)

    def test_neg_refusal_of_a_later_question_keeps_the_place(self):
        held = self.live()
        self.ports(held)
        self.store.error = OSError("locked")
        self.assertRefused("steps_unknown", held(RUN, step()))
        self.assertIn(os.path.normcase(self.slot), work_live_ports._SLOTS)

    def test_neg_place_that_cannot_be_opened_is_refused(self):
        held = self.live()
        self.slot.mkdir()
        self.assertRefused("slot_unusable", held(RUN, step()))

    def holder(self):
        held = work_live_ports._SLOTS.get(os.path.normcase(self.slot))
        return held and held[1]

    def states(self, **states):
        """The open runs with their state; what is not named builds."""
        self.store.work_runs_open = lambda: [
            SimpleNamespace(run_id=run_id, state=states.get(run_id, RunState.BUILDING)) for run_id in self.store.steps]

    def test_neg_a_slot_is_freed_only_by_its_run(self):
        first = self.live()
        ports = self.ports(first)
        work_live_ports._free_slot(self.slot, "run2")
        self.assertEqual(self.holder(), RUN)
        del self.store.steps[RUN]  # the first run is over, so the second one gets the place
        self.assertIsInstance(self.second()("run2", step(run_id="run2")), dict)
        self.used = Usage(sessions=4)
        self.assertIs(ports["budget_exhausted"](), True)  # late calls of the first run
        self.assertIs(first.release(), True)
        self.assertEqual(self.holder(), "run2")
        with self.assertRaises(OSError):
            self.of_another_process()

    def test_a_used_up_budget_frees_the_place(self):
        exhausted = self.ports()["budget_exhausted"]
        self.assertIs(exhausted(), False)
        self.assertEqual(self.holder(), RUN)
        self.used = Usage(sessions=4)
        self.assertIs(exhausted(), True)
        self.assertIsNone(self.holder())
        os.close(self.of_another_process())

    def test_neg_a_session_after_the_place_is_gone_is_not_allowed(self):
        exhausted = self.ports()["budget_exhausted"]
        self.used = Usage(sessions=4)
        self.assertIs(exhausted(), True)
        self.used = Usage(sessions=0)
        other = self.of_another_process()
        self.assertIs(exhausted(), True)
        os.close(other)
        self.assertIs(exhausted(), False)
        self.assertEqual(self.holder(), RUN)

    def test_place_of_a_resting_run_goes_to_the_next_run(self):
        second = self.second()
        for state in (RunState.PAUSED, RunState.NEEDS_INPUT, RunState.BLOCKED_BUDGET):
            with self.subTest(state=state):
                self.states()
                self.ports(self.live())
                self.assertRefused("other_slice_running", second("run2", step(run_id="run2")))
                self.states(run1=state)
                self.assertIsInstance(second("run2", step(run_id="run2")), dict)
                self.assertEqual(self.holder(), "run2")
                self.end_process()

    def test_neg_a_running_step_of_a_resting_run_still_counts(self):
        self.ports()
        self.store.steps[RUN] = [step(state=StepState.RUNNING)]
        self.states(run1=RunState.PAUSED)
        self.assertRefused("other_slice_running", self.second()("run2", step(run_id="run2")))

    def test_release_gives_back_the_place_of_a_resting_run(self):
        held = self.live()
        for state in (RunState.PAUSED, RunState.NEEDS_INPUT, RunState.BLOCKED_BUDGET):
            with self.subTest(state=state):
                self.states()
                self.ports(held)
                self.states(run1=state)
                self.assertIs(held.release(), True)
                self.assertIsNone(self.holder())
                os.close(self.of_another_process())

    def test_neg_release_keeps_the_place_of_a_run_that_may_work(self):
        held = self.live()
        self.states()
        self.ports(held)
        self.assertIs(held.release(), False)  # the run builds
        self.states(run1=RunState.PAUSED)
        for state in (StepState.RUNNING, StepState.ACCEPTING):
            self.store.steps[RUN] = [step(state=state)]
            self.assertIs(held.release(), False)
        self.store.steps[RUN] = []
        with patch.object(self.store, "work_runs_open", side_effect=OSError("locked")):
            self.assertIs(held.release(), False)
        self.assertEqual(self.holder(), RUN)

    RESTING = (RunState.PAUSED, RunState.NEEDS_INPUT, RunState.BLOCKED_BUDGET)

    def writing(self, held):
        """A writer session of the first run that does not end by itself: the worker and its run."""
        self.states()
        self.writes.polls = None
        ports, mine = self.ports(held), step()
        stage = ports["manager"].create(ports["target"], RUN, f"slice-{len(self.writes.started)}")
        ports["verify_cwd"](stage)
        worker = ports["worker"]("claude")
        return worker, worker.start(ports["task"](mine, stage, ()))

    def assertKept(self, held, second):
        self.assertRefused("other_slice_running", second("run2", step(run_id="run2")))
        self.assertIs(held.release(), False)
        self.assertEqual(self.holder(), RUN)

    def assertGivenOn(self, second):
        self.assertIsInstance(second("run2", step(run_id="run2")), dict)
        self.assertEqual(self.holder(), "run2")

    def test_neg_a_live_writer_session_keeps_the_place_of_a_resting_run(self):
        second = self.second()
        for state in self.RESTING:
            for end in ("stop", "collect"):
                with self.subTest(state=state, end=end):
                    held = self.live()
                    worker, run = self.writing(held)
                    before = len(self.writes.started)
                    self.states(run1=state)  # saved before the driver has collected; the step row is still pending
                    self.assertKept(held, second)
                    self.assertEqual(len(self.writes.started), before)
                    if end == "stop":
                        worker.stop(run)
                    else:
                        self.writes.codes[before] = 0  # it ended, but its work is not taken over yet
                        self.assertKept(held, second)
                        with suppress(WorkerRefused):
                            worker.collect(run)
                    self.assertGivenOn(second)
                    self.end_process()

    def test_neg_a_live_session_keeps_the_place_of_a_run_that_is_over(self):
        held, second = self.live(), self.second()
        worker, run = self.writing(held)
        del self.store.steps[RUN]
        self.assertKept(held, second)
        worker.stop(run)
        self.assertIs(held.release(), True)
        self.assertIsNone(self.holder())

    def test_neg_a_stopped_writer_whose_program_runs_on_keeps_the_place(self):
        held, second = self.live(), self.second()
        worker, run = self.writing(held)
        self.writes.deaf_kills = 99
        with self.assertRaises(WorkerRefused):
            worker.stop(run)
        self.states(run1=RunState.PAUSED)
        self.assertKept(held, second)
        self.writes.poll_error = OSError("x")  # and no answer is no proof of an end
        self.assertKept(held, second)
        self.writes.poll_error, self.writes.deaf_kills = None, 0
        worker.stop(run)
        self.assertGivenOn(second)

    def test_neg_a_used_up_budget_keeps_the_place_of_a_live_session(self):
        held = self.live()
        worker, run = self.writing(held)
        exhausted = self.ports(held)["budget_exhausted"]
        self.used = Usage(sessions=4)
        self.assertIs(exhausted(), True)
        self.assertEqual(self.holder(), RUN)
        worker.stop(run)
        self.assertIs(exhausted(), True)
        self.assertIsNone(self.holder())

    def test_neg_a_run_that_lost_the_place_starts_no_writer(self):
        held = self.live()
        ports, mine = self.ports(held), step()
        stage = ports["manager"].create(ports["target"], RUN, mine.key)
        ports["verify_cwd"](stage)
        self.states(run1=RunState.PAUSED)
        self.assertGivenOn(self.second())
        with self.assertRaises(WorkerRefused) as caught:
            ports["worker"]("claude").start(ports["task"](mine, stage, ()))
        self.assertEqual((caught.exception.code, self.writes.started), ("other_slice_running", []))
        self.assertEqual(work_live_ports._SESSIONS.get(os.path.normcase(self.slot), []), [])

    def reviewer(self, held, session=None):
        """The reviewer of the first run, tied to the place as ``review`` ties it."""
        self.ports(held)
        (self.root / "copy").mkdir(exist_ok=True)
        got = work_live_ports._Reviewer(
            held._fixed.reviewer, session or (lambda live: work_live_ports._mark(self.slot, RUN, live)))
        got.aim(SimpleNamespace(path=self.root / "copy"))
        return got

    def test_neg_a_review_refused_at_its_start_does_not_keep_the_place(self):
        kept = []

        def session(live):
            kept.append(live)
            raise StageError("no call")
        reviewer = self.reviewer(self.live(), session)
        with self.assertRaises(StageError):
            reviewer.start("review")
        self.assertEqual((self.reviews.starts, kept[0]()), ([], False))

    def test_neg_a_live_review_session_keeps_the_place(self):
        second = self.second()
        self.reviews.next_code = None
        for end in ("exit", "stop", "slow stop"):
            with self.subTest(end):
                self.states()
                held = self.live()
                reviewer = self.reviewer(held)
                run = reviewer.start("review")
                self.states(run1=RunState.PAUSED)
                self.assertKept(held, second)
                if end == "exit":
                    self.reviews.codes[len(self.reviews.starts) - 1] = 0
                else:
                    self.reviews.dying = 99 if end == "slow stop" else 0
                    reviewer.stop(run)
                if end == "slow stop":  # it says "stopped" while the program still runs
                    self.assertKept(held, second)
                    self.reviews.dying = 0
                self.assertGivenOn(second)
                self.end_process()

    def test_a_review_asks_while_it_runs(self):
        second, got = self.second(), []

        def spawn(cwd):
            self.states(run1=RunState.PAUSED)
            got.append(second("run2", step(run_id="run2")))
        self.reviews.before_spawn = spawn
        self.assertEqual(self.reviewed().outcome, "accepted")
        self.assertEqual(got, [Refused("other_slice_running")])
        self.assertGivenOn(second)

    def test_a_refused_review_start_leaves_no_session(self):
        held = self.live()
        reviewer = self.reviewer(held)
        for error, kept in ((OSError("x"), False), (KeyboardInterrupt(), True)):
            with self.subTest(kept=kept), patch.object(self.reviews, "start", side_effect=error):
                with self.assertRaises(BaseException):
                    reviewer.start("review")
                self.states(run1=RunState.PAUSED)
                self.assertIs(held.release(), not kept)
                self.states()
                self.ports(held)

    def test_a_review_after_a_release_takes_the_place_again(self):
        held = self.live()
        for taken in (False, True):
            with self.subTest(taken=taken):
                self.states()
                ports = self.ports(held)
                names = {field.name: None for field in dataclasses.fields(Stage)}
                stage = Stage(**names | {"path": self.root / "copy"})
                stage.path.mkdir(exist_ok=True)
                judge(held.review_of(step()), stage)
                self.store.add()
                self.states(run1=RunState.PAUSED)
                self.assertIs(held.release(), True)
                before = len(self.reviews.starts)
                if taken:
                    self.assertGivenOn(self.second())
                got = ports["review"](stage, DIFF)
                if taken:
                    self.assertEqual((got.outcome, got.reason), ("review_failed", "other_slice_running"))
                    self.assertEqual(len(self.reviews.starts), before)
                else:
                    self.assertEqual((got.outcome, len(self.reviews.starts)), ("accepted", before + 1))
                    self.assertEqual(self.holder(), RUN)


class HandedBudgetTests(_Case):
    """PROJCAP1: the ceiling of sessions and wall clock is the handed budget of the run's size."""

    WIDE = {"worker_sessions": 50, "wall_clock_seconds": 99999, "model_calls": 99}

    def exhausted(self, **changes):
        self.used, self.now = Usage(sessions=0), 1000.0
        return self.ports(plan=plan(budgets=dict(self.WIDE) | changes.pop("caps", {})), **changes)["budget_exhausted"]

    def assertStopsAt(self, exhausted, sessions, wall_s):
        for used, answer in ((sessions - 1, False), (sessions, True), (sessions + 1, True)):
            self.used, self.now = Usage(sessions=used), 1000.0
            self.assertIs(exhausted(), answer, used)
        for passed, answer in ((wall_s - 1, False), (wall_s, True), (wall_s + 1, True)):
            self.used, self.now = Usage(sessions=0), 1000.0 + passed
            self.assertIs(exhausted(), answer, passed)

    def test_neg_a_small_run_stops_at_ten_sessions(self):
        small = budget_for("small", model_calls=99)
        self.assertEqual((small.sessions, small.wall_seconds), (10, 7200))
        for given in ({}, {"budget": None}, {"budget": small}):
            with self.subTest(given=given):
                self.assertStopsAt(self.exhausted(**given), 10, 7200)

    def test_neg_a_medium_run_stops_at_its_own_limit(self):
        medium = budget_for("medium", model_calls=99)
        self.assertEqual((medium.sessions, medium.wall_seconds), (30, 8 * 3600))
        self.assertStopsAt(self.exhausted(budget=medium), 30, 8 * 3600)

    def test_neg_a_plan_that_asks_for_less_than_the_handed_budget_gets_less(self):
        medium = budget_for("medium", model_calls=99)
        caps = {"worker_sessions": 4, "wall_clock_seconds": 100}
        self.assertStopsAt(self.exhausted(budget=medium, caps=caps), 4, 100)

    def test_the_writer_gets_the_sessions_of_the_handed_budget(self):
        with patch.object(work_live_ports, "LiveClaudeWriter") as made:
            self.live(plan=plan(budgets=dict(self.WIDE)), budget=budget_for("medium", model_calls=99))
        (profile,), _ = made.call_args
        self.assertEqual(profile.budget_sessions, 30)

    def test_neg_a_budget_that_is_no_budget_is_refused(self):
        look_alike = SimpleNamespace(sessions=30, wall_seconds=8 * 3600, model_calls=99)
        for bad in (7, "medium", (30, 28800, 99), {"sessions": 30, "wall_seconds": 28800}, look_alike, Budget, False):
            with self.subTest(bad=bad):
                self.assertNothingMade("budget_invalid", budget=bad)

    def test_neg_a_budget_with_no_session_or_no_time_is_refused(self):
        for bad in (Budget(0, 7200, 99), Budget(10, 0, 99), Budget(10, 0.0, 99), Budget(0, 0, 0)):
            with self.subTest(bad=bad):
                self.assertNothingMade("budget_empty", budget=bad)


class PowerCut(BaseException):
    """The process is gone here; nothing after it runs."""


class RecordTests(_Case):
    """A record is there whole or not at all."""

    def claims(self):
        return sorted(self.record.parent.glob("folder-*.json"))

    def rest(self):
        return sorted(self.record.parent.glob(".new-*"))

    def test_a_power_cut_while_the_claim_is_made_can_be_continued(self):
        publish = "rename" if os.name == "nt" else "link"
        real = work_live_ports._create

        def claim_only(path, record):
            if path == self.record:
                raise PowerCut
            real(path, record)

        for name, cut in (("half written", patch.object(os, "fsync", side_effect=PowerCut)),
                          ("not published", patch.object(os, publish, side_effect=PowerCut)),
                          ("claim only", patch.object(work_live_ports, "_create", side_effect=claim_only))):
            with self.subTest(cut=name), patch.object(os, "unlink"), cut, self.assertRaises(PowerCut):
                self.ask()
            for path in self.claims():
                self.assertEqual(json.loads(path.read_text())["run_id"], RUN)
            self.assertFalse(self.folder.exists())
        self.assertTrue(self.rest())  # what a cut leaves, and it stops nobody
        self.assertEqual(self.live().target, self.folder)

    def test_neg_a_record_is_never_replaced_and_leaves_no_rest(self):
        self.record.parent.mkdir()
        self.record.write_text("first")
        with self.assertRaises(FileExistsError):
            work_live_ports._create(self.record, {"run_id": "x"})
        self.assertEqual((self.record.read_text(), self.rest()), ("first", []))
        with patch.object(os, "fsync", side_effect=OSError("full")), self.assertRaises(OSError):
            work_live_ports._create(self.record.with_name("new.json"), {"run_id": "x"})
        self.assertEqual([path.name for path in self.record.parent.iterdir()], [self.record.name])

    def test_neg_a_record_that_is_no_regular_file_is_refused(self):
        self.live()
        real = os.lstat
        for mode in (stat.S_IFLNK, stat.S_IFIFO, stat.S_IFCHR, stat.S_IFDIR):  # the content is a good record
            def special(path, *args, mode=mode, **kwargs):
                found = real(path, *args, **kwargs)
                return os.stat_result((mode | 0o600, *found[1:10])) if Path(path) == self.record else found

            with self.subTest(mode=mode), patch.object(os, "lstat", side_effect=special):
                self.assertRefused("project_record_unreadable", self.ask())
        self.live()

    def test_neg_a_linked_record_is_refused(self):
        self.live()
        lstat, fstat = os.lstat, os.fstat
        for path in (self.record, *self.claims()):
            self.assertIsNotNone(work_live_ports._read_record(path))
            beside = path.with_name("beside.json")
            shutil.copyfile(path, beside)

            def link(asked, *args, **kwargs):
                return os.stat_result((stat.S_IFLNK | 0o600, *lstat(asked, *args, **kwargs)[1:10]))

            for name, changed in (
                    ("the name is a link", patch.object(os, "lstat", side_effect=link)),
                    ("another file was put there", patch.object(os, "lstat", side_effect=lambda _path: lstat(beside))),
                    ("what is open is no file", patch.object(os, "fstat", side_effect=lambda handle: os.stat_result(
                        (stat.S_IFIFO | 0o600, *fstat(handle)[1:10]))))):
                with self.subTest(name, path=path.name), changed, self.assertRaises(work_live_ports._Stop) as caught:
                    work_live_ports._read_record(path)
                self.assertEqual(caught.exception.args, ("project_record_unreadable",))
            path.unlink()
            try:
                os.symlink(beside, path)
            except OSError:  # Windows may keep links for administrators; the cases above need none
                shutil.copyfile(beside, path)
            else:
                self.assertRefused("project_record_unreadable", self.ask())
                path.unlink()
                shutil.copyfile(beside, path)
        self.live()

    def test_neg_a_killed_write_leaves_no_half_record(self):
        self.record.parent.mkdir()
        publish = "rename" if os.name == "nt" else "link"
        old, new = {"run_id": "old"}, {"run_id": RUN, "folder": "x" * 200}

        def half(record, file, **_kwargs):
            file.write(json.dumps(record)[:20])
            file.flush()
            raise PowerCut

        def after(real):
            def cut(*args):
                real(*args)
                raise PowerCut
            return cut

        for write, last, before in ((work_live_ports._create, publish, None),
                                    (work_live_ports._write_record, "replace", old)):
            for name, cut, found in (
                    ("half written", patch.object(json, "dump", side_effect=half), before),
                    ("not on the disk", patch.object(os, "fsync", side_effect=PowerCut), before),
                    ("not published", patch.object(os, last, side_effect=PowerCut), before),
                    ("just published", patch.object(os, last, side_effect=after(getattr(os, last))), new)):
                with self.subTest(name, write=write.__name__):
                    self.record.unlink(missing_ok=True)
                    if before is not None:
                        work_live_ports._create(self.record, before)
                    with patch.object(os, "unlink"), cut, self.assertRaises(PowerCut):  # nothing tidies up
                        write(self.record, new)
                    self.assertEqual(work_live_ports._read_record(self.record), found)

    def unasked(self, path):
        """Nobody may ask about this path, as with a folder whose rights are gone."""
        real = os.lstat

        def lstat(asked, *args, **kwargs):
            if os.path.normcase(asked) == os.path.normcase(path):
                raise PermissionError(13, "denied")
            return real(asked, *args, **kwargs)

        return patch.object(os, "lstat", side_effect=lstat)

    def test_neg_a_path_that_cannot_be_asked_about_is_not_absent(self):
        self.assertIs(work_live_ports._there(str(self.root)), True)
        self.assertIs(work_live_ports._there(str(self.folder)), False)
        for error in (PermissionError(13, "denied"), NotADirectoryError(20, "x"), ValueError("null")):
            with self.subTest(error=error), patch.object(os, "lstat", side_effect=error), \
                    self.assertRaises(work_live_ports._Stop) as caught:
                work_live_ports._there(str(self.folder))
            self.assertEqual(caught.exception.args, ("project_folder",))

    def test_neg_nothing_is_made_for_a_folder_that_cannot_be_asked_about(self):
        with self.unasked(self.folder), patch.object(new_project, "create") as create:
            self.assertRefused("project_folder", self.ask())
        create.assert_not_called()
        self.assertEqual((self.record.exists(), self.claims()), (False, []))

    def test_neg_a_refused_folder_that_cannot_be_asked_about_keeps_its_records(self):
        def refused(parent, name):
            hidden.start()
            return new_project.Refused("git_failed")

        hidden = self.unasked(self.folder)
        with patch.object(new_project, "create", side_effect=refused):
            try:
                self.assertRefused("project_folder", self.ask())
            finally:
                hidden.stop()
        self.assertEqual((self.record.exists(), len(self.claims())), (True, 1))

    def test_neg_claim_of_a_folder_that_cannot_be_asked_about_is_kept(self):
        self.live()
        claim = self.claims()[0]
        self.record.write_text(self.winner(self.root / "projects" / "other"))
        shutil.rmtree(self.folder, onerror=lambda call, path, _info: (os.chmod(path, stat.S_IWRITE), call(path)))
        with self.unasked(self.folder):
            work_live_ports._take_back(claim, self.record, str(self.folder))
        self.assertTrue(claim.exists())
        work_live_ports._take_back(claim, self.record, str(self.folder))
        self.assertFalse(claim.exists())

    def raced(self, winner, fill=False):
        """The run record appears, by another process, just before this call would make its own."""
        real = work_live_ports._create

        def create(path, record):
            if path == self.record:
                path.write_text(winner)
                if fill:
                    self.folder.mkdir()
                    (self.folder / "work.txt").write_text("x")
            real(path, record)

        with patch.object(work_live_ports, "_create", side_effect=create):
            self.assertRefused("project_record_taken", self.ask())

    def winner(self, folder):
        return json.dumps({"run_id": RUN, "folder": str(folder), "state": "intent", "baseline": ""})

    def test_claim_of_a_lost_run_record_is_taken_back(self):
        self.raced(self.winner(self.root / "projects" / "other"))
        self.assertEqual(self.claims(), [])
        self.live(run_id="run2")  # the folder is free for another run

    def test_neg_claim_that_somebody_may_need_is_kept(self):
        other = self.winner(self.root / "projects" / "other")
        for name, winner, fill in (("the winner uses this folder", self.winner(self.folder), False),
                                   ("names no folder", json.dumps({"run_id": RUN}), False),
                                   ("cannot be read", "{", False), ("not empty", other, True)):
            with self.subTest(name):
                self.raced(winner, fill)
                self.assertEqual(len(self.claims()), 1)
                self.claims()[0].unlink()
                self.record.unlink()

    def test_neg_claim_that_an_earlier_call_made_is_kept(self):
        self.live()
        self.record.unlink()
        shutil.move(self.folder, self.root / "moved")
        self.raced(self.winner(self.root / "projects" / "other"))
        self.assertEqual(len(self.claims()), 1)


if __name__ == "__main__":
    unittest.main()
