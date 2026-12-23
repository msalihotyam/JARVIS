"""AC7E2E1: one project from the idea to the delivery folder, with fake models only.

Everything lives under TEMP. The dialog, planner, approval, ledger, drive, ports, git stages, final
acceptance and delivery are the real ones. Faked: the models (questions, plan, worker, reviewer, root
cause) and the check process; the fake check judges the files of the exported commit.
"""

from datetime import timedelta
import json
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from jarvis import clarify, new_project, stage_git, work_deliver, work_finish, work_ports
from jarvis.contracts import RunStatus
from jarvis.core import AgentCore
from jarvis.memory import SQLiteMemoryStore
from jarvis.notify import NotificationCore
from jarvis.registry import ToolRegistry
from jarvis.work_checks import CheckResult
from jarvis.work_controls import Usage
from jarvis.work_ledger import RunSize, RunState, StepState, WorkLedgerError
from jarvis.work_plan import Plan, Refusal
from jarvis.work_regress import TestResult
from jarvis.workers.base import WorkerResult
from jarvis.write_stage import StageManager
from tests import test_contract_dialog as dialog
from tests.test_work_clarify_dialog import T0
from tests.test_work_ports import ACCEPTED, _commit, booted

UNIT = ("python", "-m", "unittest", "tests.test_unit")
ADD = ("python", "-m", "unittest", "tests.test_add")  # the check of the acceptance example "tarif ekle"
WRONG = "def add(recipes, name):\n    pass\n"
RIGHT = "def add(recipes, name):\n    recipes.append(name)\n"
CAUSE = "the function body was left as a stub"


class Models(dialog.Models):
    """The dialog's fake models, with a plan of one slice (a.py) or two (a.py, then b.py)."""

    slices = 1

    def plan(self, context):
        data = json.loads(super().plan(context))
        for check, argv in zip(data["checks"], (UNIT, ADD)):
            check["argv"] = list(argv)
        if self.slices == 2:
            data["targets"].append("b.py")
            data["slices"].append({"slice_id": "s2", "goal": "Clean up", "targets": ["b.py"],
                                   "check_ids": ["unit"]})
        return json.dumps(data)


class IdeaToDeliveryTests(dialog.Case):
    def setUp(self):
        super().setUp()
        self.dir = self.dir.resolve()
        self.repo = new_project.create(self.dir, "proj")
        self.assertIsInstance(self.repo, Path, self.repo)
        self.dest, self.scratch = self.dir / "teslim", self.dir / "scratch"
        self.scratch.mkdir()
        self.models = Models(self.repo)
        self.manager = StageManager(self.dir / "stages")
        self.ticks = 0
        self.writes = []  # what the fake worker commits, one (file, text) per attempt
        self.tasks, self.reviewed, self.checked, self.delivered_to = [], [], [], []
        self.die_after_delivery = False
        self.open_core("boot-1")
        real = work_ports.build_ports

        def with_root_cause(**given):  # the driver asks for this port; build_ports does not make it yet
            ports = real(**given)
            ports.root_cause = lambda step: f"ROOT CAUSE {step.key}:{step.attempt}: {CAUSE}"
            return ports

        for module, name, fake in ((work_ports, "build_ports", with_root_cause),
                                   (work_finish, "run_check", self.check)):
            patcher = mock.patch.object(module, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)

    def open_core(self, boot):
        """A program start: a new store object and a new Core on the same ledger file."""
        self.boot = boot
        self.memory = SQLiteMemoryStore(self.db)
        self.core = AgentCore(ToolRegistry(), self.memory)
        self.core.project_drive = self.provide

    def clock(self):
        self.ticks += 1
        return T0 + timedelta(seconds=self.ticks)

    def check(self, argv, *, stage, **_limits):
        """The fake check process: the exit code follows from the files in the exported folder."""
        argv, stage = tuple(argv), Path(stage)
        text = {name: (stage / name).read_text(encoding="utf-8") if (stage / name).exists() else ""
                for name in ("a.py", "b.py")}
        good = ("def add" in text["a.py"] if argv == UNIT
                else "recipes.append" in text["a.py"] and "del add" not in text["b.py"])
        self.checked.append((argv, good))
        name = argv[-1]
        out = ("Ran 1 test in 0.1s\n\nOK\n" if good else
               f"FAIL: test_it ({name}.T.test_it)\n\nRan 1 test in 0.1s\n\nFAILED (failures=1)\n")
        return CheckResult(argv, "unittest", 0 if good else 1, 0.1, out, "", False, False)

    def provide(self, run_id, step):
        plan = self.plan(run_id)
        commands = {check.check_id: check.argv for check in plan.checks}

        def start(task):
            stage, _findings = task
            self.tasks.append(task)
            _commit(self.manager, stage.path, *self.writes.pop(0))
            return "worker-1"

        def review(stage, diff):
            self.reviewed.append(diff)
            return ACCEPTED

        worker = SimpleNamespace(start=start, stop=lambda _id: None,
                                 collect=lambda _id: WorkerResult("completed", "done", (), ()))
        boot = booted(SimpleNamespace())
        return {
            **vars(boot), "boot_id": self.boot, "now": self.clock(), "lease": timedelta(minutes=10),
            "granted_targets": frozenset(plan.targets), "usage": Usage(), "large_budget": None,
            "manager": self.manager, "target": self.repo, "clock": self.clock,
            "checks": [commands[name] for name in plan.slices[step.ordinal - 1].check_ids],
            "base_result": TestResult(1, frozenset()), "locked_fixture_hash": "a" * 64,
            "fixture_hash": lambda _folder: "a" * 64, "review": review,
            "worker": lambda _name: worker, "route": lambda _step: "fake",
            "task": lambda _step, stage, findings: (stage, findings),
            "budget_exhausted": lambda: False, "needs_input": lambda _result: False,
            "verify_cwd": lambda _stage: None, "link_rescan": lambda _stage: (),
            "run_check": self.check,
        }

    def payloads(self, run_id):
        return [json.loads(event.payload_json) for event in self.memory.work_events(run_id)]

    def plan(self, run_id):
        return Plan.from_dict([p for p in self.payloads(run_id) if "plan" in p][-1]["plan"])

    def brief(self, run_id):
        """The confirmed brief, as the dialog left it in the ledger."""
        kept = [p for p in self.payloads(run_id) if "clarify" in p][-1]["clarify"]
        return clarify.state_from_dict(kept).brief

    def state(self, run_id):
        return self.memory.latest_work_run(run_id).state

    def only_run(self):
        run, = self.memory.work_runs_open()
        return run.run_id

    def branch(self, run_id):
        return stage_git.run(self.repo, "for-each-ref", "--format=%(objectname)",
                             f"refs/heads/jarvis/{run_id}/main").decode("ascii").strip()

    def build(self, run_id):
        """Drive every slice through core.resume, as the chain runner does."""
        session = self.core.start_session("project")
        tasks = self.core.create_project_slice_tasks(session.id, run_id, at=self.clock())
        return [self.core.resume(session.id, task.id) for task in tasks]

    def to_accepting(self):
        """The idea, the read-back, the yes and the build."""
        shown = self.to_readback()
        self.say("evet")
        run_id = self.only_run()
        self.assertIs(self.state(run_id), RunState.BUILDING)
        self.assertEqual(clarify.brief_hash(self.brief(run_id)), shown.brief_hash)
        for done in self.build(run_id):
            self.assertIs(done.status, RunStatus.COMPLETED, done)
        self.assertEqual({step.state for step in self.memory.work_steps(run_id)}, {StepState.ACCEPTED})
        self.assertIs(self.state(run_id), RunState.ACCEPTING)
        self.assertFalse(self.dest.exists())
        return run_id

    def finish(self, run_id):
        brief = self.brief(run_id)

        def deliver(_run_id, commit, root):
            self.delivered_to.append(self.dest)
            got = work_deliver.deliver(
                root, commit, self.dest, brief=brief, how_to_run=("python", "a.py"),
                checks=((ADD, self.check(ADD, stage=self.exported(root, commit))),))
            self.assertIsInstance(got, work_deliver.Delivered, got)
            if self.die_after_delivery:
                raise dialog.Died  # the program is gone before the ledger hears of the delivery
            return work_finish.Delivered(got.commit, str(got.folder))

        def delivered(_run_id, commit, _root):
            page = self.dest / work_deliver.PAGE
            if page.exists() and commit in page.read_text(encoding="utf-8").splitlines()[0]:
                return work_finish.Delivered(commit, str(self.dest))
            return None

        def notify(point, key, step_key, seq):
            free = self.memory.work_events(run_id)[-1].seq + 1
            return NotificationCore(self.memory.append_work_event, self.memory.work_events).notify(
                run_id, point, key, seq=free if seq is None else seq, at=self.clock(), step_key=step_key)

        return work_finish.finish_run(
            self.core, run_id, brief=brief, repo=self.repo, scratch=self.scratch, boot_id=self.boot,
            clock=self.clock, deliver=deliver, delivered=delivered, notify=notify,
            approval=lambda run_id, at: self.core.project_approval_refusal(run_id, at=at))

    def exported(self, root, commit):
        folder = self.scratch / f"page-{len(self.delivered_to)}"
        folder.mkdir()
        return stage_git.export_commit(root, commit, folder)

    def test_failed_final_example_is_not_delivered(self):
        self.models.slices = 2
        self.writes = [("a.py", RIGHT), ("b.py", "from a import add\ndel add\n")]
        run_id = self.to_accepting()  # the second slice passes its own check and breaks the first
        self.assertEqual(self.checked, [(UNIT, True), (ADD, True), (UNIT, True)])
        got = self.finish(run_id)
        self.assertIsInstance(got, work_finish.Finished, got)
        self.assertIs(got.state, RunState.NEEDS_INPUT)
        self.assertIn("tarif ekle", got.reason)
        self.assertIn("exit code 1", got.reason)
        self.assertEqual(self.checked[3:], [(ADD, False)])
        self.finish(run_id)  # asking again does not deliver it either
        self.assertIs(self.state(run_id), RunState.NEEDS_INPUT)
        self.assertEqual((self.delivered_to, self.dest.exists()), ([], False))

    def test_no_yes_means_no_build(self):
        self.writes = [("a.py", RIGHT)]
        self.to_readback()
        run_id = self.only_run()
        for text, turn in (("evet", self.number), ("güzel görünüyor", None)):  # same turn; not a yes
            self.say(text, turn=turn)
            self.assertIs(self.state(run_id), RunState.CLARIFYING)
        self.assertNotIn("plan", self.models.kinds)
        with self.assertRaises(WorkLedgerError):
            self.core.advance_project_run(run_id, RunState.BUILDING, boot_id=self.boot, at=self.clock())
        self.assertIsInstance(self.finish(run_id), Refusal)
        self.assertIs(self.state(run_id), RunState.CLARIFYING)
        # A run that has its plan, but no yes, stops at Core's approval gate.
        self.core.create_project_run(
            "planned", Plan.from_json(self.models.plan({})), project_root=str(self.repo), jarvis_repo=False,
            size=RunSize.SMALL, boot_id=self.boot, at=self.clock())
        with self.assertRaisesRegex(WorkLedgerError, "approval refused"):
            self.core.advance_project_run("planned", RunState.BUILDING, boot_id=self.boot, at=self.clock())
        for done in self.build("planned"):
            self.assertIsNot(done.status, RunStatus.COMPLETED, done)
        self.assertEqual((self.tasks, self.checked, self.delivered_to), ([], [], []))
        self.assertEqual((self.branch(run_id), self.branch("planned"), self.dest.exists()), ("", "", False))

    def test_restart_before_done_delivers_once(self):
        self.writes = [("a.py", RIGHT)]
        run_id = self.to_accepting()
        self.die_after_delivery = True
        with self.assertRaises(dialog.Died):
            self.finish(run_id)
        self.assertIs(self.state(run_id), RunState.INTEGRATING)
        page = (self.dest / work_deliver.PAGE).read_bytes()
        self.die_after_delivery = False
        self.open_core("boot-2")
        self.assertEqual(self.core.recover_project_runs("boot-2", now=self.clock()), [run_id])
        got = self.finish(run_id)
        self.assertIsInstance(got, work_finish.Finished, got)
        self.assertEqual((got.state, got.commit), (RunState.DONE, self.branch(run_id)))
        self.finish(run_id)  # a call after DONE changes nothing
        self.assertIs(self.state(run_id), RunState.DONE)
        self.assertEqual(self.delivered_to, [self.dest])
        self.assertEqual((self.dest / work_deliver.PAGE).read_bytes(), page)

    def test_idea_to_delivery_with_one_corrected_check(self):
        self.writes = [("a.py", WRONG), ("a.py", RIGHT)]
        run_id = self.to_accepting()
        self.assertEqual(self.checked, [(UNIT, True), (ADD, False), (UNIT, True), (ADD, True)])
        (_, first), (_, second) = self.tasks  # the correction happened inside the slice
        self.assertFalse(first)
        self.assertIn("tests.test_add.T.test_it", str(second))
        self.assertEqual(len(self.reviewed), 1)  # the failed attempt never reached the reviewer
        got = self.finish(run_id)
        self.assertIsInstance(got, work_finish.Finished, got)
        self.assertEqual((got.state, got.commit), (RunState.DONE, self.branch(run_id)))
        self.assertIs(self.state(run_id), RunState.DONE)
        self.assertEqual(self.delivered_to, [self.dest])
        self.assertEqual((self.dest / work_deliver.RESULT / "a.py").read_text(encoding="utf-8"), RIGHT)
        page = (self.dest / work_deliver.PAGE).read_text(encoding="utf-8")
        self.assertIn(got.commit, page.splitlines()[0])
        self.assertIn("tarif ekle", page)
        self.assertIn("GEÇTİ.", page)
