"""FUPLAN1B: whole plan journeys as the first real use makes them.

The real intake, plan model adapter, planner, ledger, approval, slice steps and project drive run in the
order of their caller. Only the child process of the model, the slice driver and the clock are faked."""

import json
import tempfile
import unittest
from dataclasses import replace
from functools import partial
from pathlib import Path
from unittest import mock

from jarvis import work_plan_model, work_planner, work_scout
from jarvis.core import AgentCore
from jarvis.memory import SQLiteMemoryStore
from jarvis.registry import ToolRegistry
from jarvis.work_controls import Budget, Usage
from jarvis.work_intake import _read_brief
from jarvis.work_ledger import RunState, StepState
from jarvis.work_provider import project_drive, slice_steps
from jarvis.work_regress import TestResult
from jarvis.write_stage import StageManager
from tests import test_work_intake as intake_tests
from tests import test_work_plan_model as model_tests
from tests import test_work_provider as provider_tests

RUN, BOOT, SLICE = intake_tests.RUN, intake_tests.BOOT, intake_tests.SLICE


class ScriptedRunner(model_tests.FakeRunner):
    """The model's child process: one written answer per ask."""

    def __init__(self, *answers):
        super().__init__()
        self.answers = list(answers)

    def start(self, argv, cwd, env, stdin, verify_cwd):
        self.text = model_tests.reply(self.answers.pop(0))
        return super().start(argv, cwd, env, stdin, verify_cwd)

    def contexts(self):
        return [json.loads(start["stdin"].rpartition("\n")[2])["context"] for start in self.starts]


class Journey(intake_tests.IntakeBase):
    def ask(self, *answers):
        """Intake with the real model adapter; ``self.contexts`` is what the model was shown per ask."""
        runner = ScriptedRunner(*answers)
        ticks = iter(range(10_000))
        model = partial(work_plan_model.plan_model, runner=runner, command=str(self.dir / "claude.exe"),
                        environ={}, timeout_s=5, clock=lambda: float(next(ticks)), sleep=lambda s: None,
                        now=lambda: intake_tests.START)
        report = self.run_main(self.argv("intake"), model)
        self.contexts = runner.contexts()
        return report

    def told(self):
        """The refusals the model was shown with its second ask."""
        return [(r["code"], r["detail"]) for r in self.contexts[1]["refusals"]]

    def pieces(self, count, **changes):
        names = [f"f{n}.py" for n in range(1, count + 1)]
        return self.plan(targets=names, child_count=count, slices=[
            {**SLICE, "slice_id": f"s{n}", "goal": f"part {n}", "targets": [name]}
            for n, name in enumerate(names, start=1)], **changes)

    def restart(self):
        """A new process: only the database is left."""
        self.memory = SQLiteMemoryStore(self.db)
        self.core = AgentCore(ToolRegistry(), self.memory)

    def build(self, session, granted):
        """Drive each slice task of the approved run; returns the slugs in the order they ran."""
        driven = []

        def drive(run, steps, ports, *, only):
            driven.append(next(step.slug for step in steps if step.key == only))
            return run, tuple(replace(step, state=StepState.ACCEPTED, updated_at=self.now)
                              if step.key == only else step for step in steps)

        deps = {name: mock.Mock(name=name) for name in provider_tests.DEPS} | {
            "manager": mock.Mock(spec=StageManager), "target": Path(self.root),
            "checks": (("python", "-m", "unittest"),), "base_result": TestResult(3, frozenset()),
            "locked_fixture_hash": "a" * 64}
        self.core.project_drive = project_drive(
            boot_id=BOOT, clock=lambda: self.now, lease=provider_tests.LEASE, granted_targets=granted,
            usage=lambda _run: Usage(), quota_available=lambda: True, deps=lambda _run, _step: deps,
            large_budget=Budget(10, 7200, 20))  # the caller repeats the plan's own model_calls
        steps = slice_steps(session)(self.core, RUN)
        self.assertIsInstance(steps, tuple, steps)
        with mock.patch("jarvis.work_driver.drive", side_effect=drive):
            for step in steps:
                step()
        return driven


class FirstUseTests(Journey):
    def test_a_good_plan_goes_from_the_brief_to_built_slices(self):
        report = self.ask(self.pieces(3))
        self.assertEqual("awaiting_approval", report["end"])
        self.assertEqual(1, len(self.contexts))
        self.assertNoTasks()
        built = self.approve(report["plan_hash"])
        self.assertEqual("building", built["end"])
        self.assertEqual(["s1", "s2", "s3"], self.build(built["session"], {"f1.py", "f2.py", "f3.py"}))
        self.assertEqual({StepState.ACCEPTED}, {step.state for step in self.memory.work_steps(RUN)})

    def test_a_plan_with_one_step_is_built(self):
        report = self.ask(self.plan())
        built = self.approve(report["plan_hash"])
        self.assertEqual(["s1"], self.build(built["session"], {"a.py"}))

    def test_a_plan_with_twelve_steps_is_asked_again_and_comes_back_smaller(self):
        report = self.ask(self.pieces(12), self.pieces(5))
        self.assertEqual([("too_few_sessions", "12 slices need at least 24 worker_sessions, 2 per slice; the plan has 10")],
                         self.told())
        self.assertEqual("awaiting_approval", report["end"])
        self.assertEqual({"end": "already_taken"}, self.ask())

    def test_a_plan_that_stays_at_twelve_steps_ends_and_can_be_tried_again(self):
        self.assertEqual({"end": "plan_failed", "refusals": ["too_few_sessions"]}, self.ask(*[self.pieces(12)] * 3))
        self.assertIsNone(self.memory.latest_work_run(RUN))
        self.assertEqual("awaiting_approval", self.ask(self.plan())["end"])

    def test_a_step_with_a_file_outside_the_project_never_reaches_the_card(self):
        for path in ("../other/a.py", str(self.dir / "other" / "a.py"), "C:/Windows/a.py"):
            with self.subTest(path=path):
                bad = self.plan(targets=[path], slices=[{**SLICE, "targets": [path]}])
                self.assertEqual({"end": "plan_failed", "refusals": ["path_escape"]}, self.ask(bad, bad, bad))
                self.assertIn(path, " ".join(detail for _code, detail in self.told()))
                self.assertIsNone(self.memory.latest_work_run(RUN))
        self.assertEqual("awaiting_approval", self.ask(bad, self.plan())["end"])

    def test_text_around_the_json_is_named_to_the_model_and_the_bare_plan_is_taken(self):
        for around in ("Here is the plan:\n%s", "```json\n%s\n```", "%s\nTell me if you want changes."):
            with self.subTest(around=around):
                self.assertEqual({"end": "plan_failed", "refusals": ["model_error"]},
                                 self.ask(*[around % self.plan()] * 3))
                self.assertEqual([("model_error", "non_json_answer")], self.told())
        self.assertEqual("awaiting_approval", self.ask(around % self.plan(), self.plan())["end"])

    def test_an_empty_answer_is_named_to_the_model_and_ends_after_three_asks(self):
        for empty in ("", "  \n", "null", "[]"):
            with self.subTest(empty=empty):
                self.assertEqual({"end": "plan_failed", "refusals": ["model_error"]}, self.ask(empty, empty, empty))
                self.assertEqual(3, len(self.contexts))
                self.assertEqual([("model_error", "non_json_answer")], self.told())
                self.assertIsNone(self.memory.latest_work_run(RUN))
        self.assertEqual("awaiting_approval", self.ask(empty, self.plan())["end"])

    def test_turkish_text_reaches_the_model_the_ledger_and_the_tasks_unchanged(self):
        goal, part = "İğne oyası için şık çözüm: ığüşöç ĞÜŞİÖÇ", "Tarifi göster, ardından sil"
        self.write_brief(goal=goal)
        report = self.ask(self.plan(goal=goal, targets=["öğe/ışık.py"], slices=[
            {**SLICE, "goal": part, "targets": ["öğe/ışık.py"]}]))
        self.assertEqual(goal, self.contexts[0]["brief"]["goal"])
        self.assertEqual("awaiting_approval", report["end"])
        self.restart()
        built = self.approve(report["plan_hash"])
        with self.memory._connection() as connection:
            (task_id,), = connection.execute("SELECT id FROM tasks").fetchall()
        self.assertEqual(part, self.memory.load_task(task_id).objective)
        self.assertEqual(["s1"], self.build(built["session"], {"öğe/ışık.py"}))

    def test_a_turkish_step_name_is_named_to_the_model_and_asked_again(self):
        for name in ("tarif-göster", "ışık", "tarif ekle", "tarif_ekle", "-tarif", "t" * 41):
            with self.subTest(name=name):
                bad = self.plan(slices=[{**SLICE, "slice_id": name}])
                self.assertEqual({"end": "plan_failed", "refusals": ["bad_slice_id"]}, self.ask(bad, bad, bad))
                (code, detail), = self.told()
                self.assertEqual("bad_slice_id", code)
                self.assertIn("slice 1", detail)
                self.assertIn("a-z", detail)
        self.assertEqual("awaiting_approval", self.ask(bad, self.plan())["end"])

    def test_a_plan_without_steps_is_named_to_the_model_and_asked_again(self):
        self.write_brief(acceptance_examples=[{"text": "tarif ekle", "manual": True}])
        empty = self.plan(slices=[], child_count=0)
        report = self.ask(empty, self.plan())
        self.assertIn("no_slices", [code for code, _detail in self.told()])
        self.assertEqual("awaiting_approval", report["end"])

    def test_a_restart_before_and_after_the_approval_loses_no_step(self):
        with mock.patch.object(AgentCore, "advance_project_run", side_effect=OSError("disk full")):
            self.assertNotEqual("awaiting_approval", self.ask(self.pieces(3))["end"])
        self.restart()
        report = self.ask()  # no answer is left: the stored plan is carried on
        self.assertEqual(("awaiting_approval", []), (report["end"], self.contexts))
        self.restart()
        built = self.approve(report["plan_hash"])
        self.restart()
        self.assertIs(RunState.BUILDING, self.state())
        self.assertEqual(["s1", "s2", "s3"], self.build(built["session"], {"f1.py", "f2.py", "f3.py"}))


class ScoutToPlannerTests(unittest.TestCase):
    def test_turkish_scout_notes_reach_the_planner_unchanged(self):
        case = Journey()
        case.setUp()
        self.addCleanup(case.doCleanups)
        root = Path(case.root)
        root.mkdir()
        (root / "main.py").write_text("print(1)\n", encoding="utf-8")
        home = Path(tempfile.mkdtemp(dir=case.dir))
        notes = "Giriş noktası main.py; ığüşöç İ"
        runner = model_tests.FakeRunner(model_tests.reply(notes))
        ticks = iter(range(100))
        found = work_scout.explore(partial(
            work_scout.run_scout, runner=runner, command=str(case.dir / "claude.exe"), home=home, environ={},
            clock=lambda: float(next(ticks)), sleep=lambda s: None), str(root))
        brief = _read_brief(str(case.brief_path))
        planner = intake_tests.FakePlanner(case.plan())
        target, facts = work_planner.brief_facts(brief, large_forced=False)
        planned = work_planner.plan_project(brief, target, facts, planner, scout=found)
        self.assertIsInstance(planned, work_planner.Planned, planned)
        self.assertEqual(notes, planner.calls[0]["scout_notes"]["text"])


if __name__ == "__main__":
    unittest.main()
