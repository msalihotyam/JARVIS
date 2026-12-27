"""AC2LIVEE2E1: an approved plan to a delivered folder, through the real adapters, offline.

Two small Python programs stand where ``claude`` and ``codex`` will stand. They are really started,
read their task from stdin and answer on stdout. All else is the product: the live ports, the
Claude writer, the Codex review, the project driver, the checks and the live finish step.

The boot ports, the budget of the run and the brief hash in its first ledger row are the product's too
(AC2LIVEGIVE1). No caller gives the wraps of ``LivePorts.review_of`` yet, so ``Chain`` does.
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from jarvis import work_brief_store, work_deliver, work_live_boot, work_live_finish, work_planner, work_ports
from jarvis import work_provider
from jarvis.clarify import AcceptanceExample, ProjectBrief, brief_hash
from jarvis.core import AgentCore
from jarvis.memory import SQLiteMemoryStore
from jarvis.notify import NotificationCore
from jarvis.registry import ToolRegistry
from jarvis.work_controls import Usage
from jarvis.work_finish import Finished
from jarvis.work_intake import _Runner
from jarvis.work_ledger import RunSize, RunState, StepState
from jarvis.work_live_ports import LivePorts, Refused, live_ports
from jarvis.work_plan import Plan, PlanBudget, PlanCheck, PlanSlice, Refusal

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
ITEM = "0123456789abcdef"
RUN = f"item-{ITEM}"
TARGETS = ("adder.py", "tests/test_adder.py")
GOOD = "def add(a, b):\n    return a + b\n"
WRONG = "def add(a, b):\n    return a - b\n"
TEST = ("import unittest\nfrom adder import add\n\n\nclass T(unittest.TestCase):\n"
        "    def test_five(self):\n        self.assertEqual(5, add(2, 3))\n")
PASS = {"verdict": "PASS", "findings": []}
BLOCKER = {"verdict": "CHANGES_REQUIRED", "findings": [
    {"severity": "BLOCKER", "file": "adder.py", "line": 1, "text": "it loses the sum"}]}

HELD = ("root_cause", False)  # a failed slice waits for a cause, nobody tries again by itself

# The programs get a scrubbed environment, so what they do stands in a file beside them.
# With "hang" the writer waits for the end of its own process; the bound only cleans up after a bug.
FAKE_CLAUDE = """import json, pathlib, sys, time
here = pathlib.Path(__file__).parent
task = sys.stdin.read()
todo = json.loads((here / "scenario.json").read_text("utf-8"))
for name, text in todo["files"].items():
    path = pathlib.Path.cwd() / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, "utf-8", newline="")
with open(here / "claude.log", "a", encoding="utf-8") as log:
    log.write(json.dumps(task) + "\\n")
for _ in range(1200 if todo["hang"] else 0):
    time.sleep(0.1)
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "done"}))
"""
FAKE_CODEX = """import json, pathlib, sys
here = pathlib.Path(__file__).parent
prompt = sys.stdin.read()
with open(here / "codex.log", "a", encoding="utf-8") as log:
    log.write(json.dumps(prompt) + "\\n")
text = json.dumps(json.loads((here / "scenario.json").read_text("utf-8"))["review"])
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": text}}))
"""


class Died(BaseException):
    """The process ended here: nothing in the product may catch it."""


class Programs(_Runner):
    """The real process runner, with one of the fake programs in the place of the named one."""

    def __init__(self, script):
        super().__init__(1 << 20)
        self.script, self.started = script, []

    def start(self, argv, cwd, env, stdin, verify_cwd):
        handle = super().start([sys.executable, "-I", str(self.script), *argv[1:]], cwd, env, stdin, verify_cwd)
        self.started.append(handle[0])
        return handle


class Chain(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=os.environ["TEMP"], ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        for name in ("projects", "work", "jarvis", "home", "scratch", "briefs", "deliveries", "fakes"):
            (self.root / name).mkdir()
        patcher = patch.object(tempfile, "tempdir", str(self.root / "scratch"))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.fakes, self.out = self.root / "fakes", self.root / "deliveries"
        self.folder = self.root / "projects" / "adder"
        (self.fakes / "claude.py").write_text(FAKE_CLAUDE, "utf-8")
        (self.fakes / "codex.py").write_text(FAKE_CODEX, "utf-8")
        self.scenario()
        self.claude, self.codex = Programs(self.fakes / "claude.py"), Programs(self.fakes / "codex.py")
        self.addCleanup(self.end_programs)
        self.seconds, self.stop, self.on_sleep = 1000.0, lambda: False, lambda: None
        self.brief = ProjectBrief(
            goal="add two numbers", users="me", platform="Windows", target_location=str(self.folder),
            definition_of_done="the sum is right",
            acceptance_examples=(AcceptanceExample("2 and 3 give 5", check="unit test"),),
            constraints="none", out_of_scope="a window", data_sensitivity="private", outgoing_or_money=False)
        self.plan = Plan(
            goal="add two numbers", project_root=str(self.folder),
            slices=(PlanSlice("S1", "the sum", TARGETS, ("contract-1",)),), targets=TARGETS,
            connector_classes=(), operation_classes=(),
            checks=(PlanCheck("contract-1", ("python", "-m", "unittest", "tests.test_adder"), 60, 4096, ()),),
            budgets=PlanBudget(worker_sessions=4, revisions_per_slice=2, failed_slices=1,
                               wall_clock_seconds=7200, model_calls=9),
            child_count=1, expires_at=4102444800, new_dependencies=())
        self.facts = work_planner.brief_facts(self.brief, large_forced=False)[1]  # no folder yet, as at the intake
        self.open("boot-1")

    def end_programs(self):
        for proc in self.claude.started + self.codex.started:
            if proc.poll() is None:
                proc.kill()
            proc.wait()

    def scenario(self, files=None, review=PASS, hang=False):
        files = {"adder.py": GOOD, "tests/test_adder.py": TEST} if files is None else files
        (self.fakes / "scenario.json").write_text(
            json.dumps({"files": files, "review": review, "hang": hang}), "utf-8")

    def starts(self, program):
        """What the program was asked, once per start that got as far as its work."""
        log = self.fakes / f"{program}.log"
        text = log.read_text("utf-8") if log.exists() else ""
        return [json.loads(line) for line in text.split("\n")[:-1]]  # a half written line is no line yet

    def open(self, boot):
        """The store and the Core of a new process."""
        self.boot, self.memory = boot, SQLiteMemoryStore(self.root / "ledger.db")
        self.core = AgentCore(ToolRegistry(), self.memory)

    def die(self):
        """A dead process writes no last rows either."""
        self.on_sleep = lambda: None
        self.memory._connection = Mock(side_effect=Died)
        raise Died

    def approve(self):
        """The rows of the clarify step, the yes of the operator, and the tasks of the slices."""
        self.core.create_project_run(
            RUN, self.plan, project_root=str(self.folder), jarvis_repo=False, size=RunSize.LARGE,
            boot_id=self.boot, at=NOW, brief_hash=brief_hash(self.brief))
        self.core.advance_project_run(RUN, RunState.AWAITING_APPROVAL, boot_id=self.boot, at=NOW)
        work_brief_store.write_brief(self.root / "briefs", ITEM, self.brief, brief_hash(self.brief))
        self.core.approve_project_plan(RUN, self.plan.plan_hash, approver="operator", boot_id=self.boot, at=NOW,
                                       expires_at=NOW + timedelta(days=1))
        self.core.create_project_slice_tasks(self.core.start_session(self.plan.goal).id, RUN, at=NOW)

    def sleep(self, _seconds):
        """No time limit runs out while a slow machine still starts a program."""
        self.seconds += 0.001
        self.on_sleep()
        for proc in self.claude.started + self.codex.started:
            if proc.poll() is None:
                try:
                    proc.wait(0.02)
                except subprocess.TimeoutExpired:
                    pass

    def live(self, **changes):
        return live_ports(**{
            "run_id": RUN, "plan": self.plan, "brief": "add two numbers",
            "project_parent": self.root / "projects", "project_name": "adder",
            "stage_root": self.root / "stages", "work_root": self.root / "work",
            "jarvis_repo": self.root / "jarvis", "home": self.root / "home", "store": self.memory,
            "usage": lambda _run: Usage(sessions=0), "fixtures": {}, "writer_runner": self.claude,
            "writer_command": str(self.root / "claude-not-run.exe"), "writer_environ": {"PATH": ""},
            "max_budget_usd": 1.0, "time_limit_s": 60.0, "reviewer_runner": self.codex,
            "reviewer_exe": str(self.root / "codex-not-run.exe"), "reviewer_environ": {"PATH": ""},
            "stop_requested": lambda: self.stop(), "renew_lease": lambda: True,
            "clock": lambda: self.seconds, "now": lambda: NOW, "sleep": self.sleep, **changes})

    def drive(self, wraps=True):
        """Drive each slice once, as a caller of ``project_drive`` has to; the refusal of a slice or None."""
        live, driven = self.live(), []
        self.assertIsInstance(live, LivePorts, live)

        def deps(run_id, step):
            driven.append(step)
            given = live(run_id, step)
            return given if isinstance(given, Refused) else {**given, **work_live_boot.boot_ports(
                self.memory, run_id, boot_id=self.boot, lease_path=self.root / "n6.lease", clock=lambda: NOW)}

        real = work_ports.build_ports

        def build(**given):
            ports, review = real(**given), live.review_of(driven[-1])
            if wraps:
                ports.run_checks = review.wrap_checks(ports.run_checks)
                ports.regress = review.wrap_regress(ports.regress)
            return ports

        self.core.project_drive = work_provider.project_drive(
            boot_id=self.boot, clock=lambda: NOW, lease=timedelta(minutes=10), granted_targets=TARGETS,
            usage=lambda _run: Usage(sessions=0), quota_available=lambda: True, deps=deps,
            large_budget=work_live_boot.small_job_budget(self.plan, self.facts))
        with patch.object(work_ports, "build_ports", build):
            try:
                for one in work_provider.slice_steps()(self.core, RUN):
                    one()
            except work_provider.SliceNotAccepted as refused:
                return str(refused)
        return None

    def notify(self, point, key, step_key, seq):
        free = self.memory.work_events(RUN)[-1].seq + 1
        return NotificationCore(self.memory.append_work_event, self.memory.work_events).notify(
            RUN, point, key, seq=free if seq is None else seq, at=NOW, step_key=step_key)

    def finish(self):
        return work_live_finish.finish(
            self.core, RUN, briefs=self.root / "briefs", deliveries=self.out, scratch=self.root / "scratch",
            boot_id=self.boot, clock=lambda: NOW, notify=self.notify, how_to_run=("python adder.py",))

    def gates(self):
        """(gate, passed) of each gate row, in order."""
        rows = [json.loads(event.payload_json) for event in self.memory.work_events(RUN)]
        return [(row["gate"], row["passed"]) for row in rows if "gate" in row and "passed" in row]

    def rows(self):
        return "\n".join(event.payload_json for event in self.memory.work_events(RUN))

    def assert_delivered(self, got=None):
        """One folder of this run with the accepted files, and the run done."""
        if got is not None:
            self.assertIsInstance(got, Finished, got)
            self.assertIs(RunState.DONE, got.state)
        self.assertIs(RunState.DONE, self.memory.latest_work_run(RUN).state)
        self.assertEqual([f"adder-teslim-{RUN}"], [path.name for path in self.out.iterdir()])
        result = self.out / f"adder-teslim-{RUN}" / "sonuc"
        self.assertEqual(GOOD, (result / "adder.py").read_text("utf-8"))
        self.assertEqual(TEST, (result / "tests" / "test_adder.py").read_text("utf-8"))

    def assert_nothing_delivered(self):
        got = self.finish()
        self.assertIsInstance(got, Refusal, got)
        self.assertEqual("wrong_state", got.code)
        self.assertEqual([], list(self.out.iterdir()))
        self.assertNotIn("apply", [gate for gate, _ in self.gates()])
        self.assertNotIn(StepState.ACCEPTED, [step.state for step in self.memory.work_steps(RUN)])


class LiveChainTests(Chain):
    def test_worker_writes_outside_targets_nothing_delivered(self):
        self.approve()
        self.scenario({"adder.py": GOOD, "tests/test_adder.py": TEST, "other.py": "x = 1\n"})
        self.assertIsNotNone(self.drive())
        self.assertEqual([("scope", False), HELD], self.gates())
        self.assertEqual((1, 0), (len(self.claude.started), len(self.codex.started)))
        self.assert_nothing_delivered()

    def test_failed_check_nothing_delivered(self):
        self.approve()
        self.scenario({"adder.py": WRONG, "tests/test_adder.py": TEST})
        self.assertIsNotNone(self.drive())
        # "checks" asks if each check ran at all; "regression" judges what the tests said.
        self.assertEqual([("scope", True), ("checks", True), ("regression", False), HELD], self.gates())
        self.assertIn("test_five", self.rows())
        self.assertEqual([], self.codex.started)
        self.assert_nothing_delivered()

    def test_review_blocker_nothing_delivered(self):
        self.approve()
        self.scenario(review=BLOCKER)
        self.assertIsNotNone(self.drive())
        self.assertEqual([("scope", True), ("checks", True), ("regression", True), ("review", False), HELD],
                         self.gates())
        self.assertEqual(1, len(self.starts("codex")))
        self.assertIn("it loses the sum", self.rows())
        self.assert_nothing_delivered()

    def test_stop_during_worker_nothing_delivered(self):
        self.approve()
        self.scenario(hang=True)
        self.stop = lambda: bool(self.starts("claude"))
        self.assertIsNotNone(self.drive())
        self.assertEqual(1, len(self.claude.started))
        self.assertIsNotNone(self.claude.started[0].poll(), "the writer still runs")
        self.assertNotEqual(0, self.claude.started[0].returncode)  # killed, not come to its own end
        self.assertEqual([], self.codex.started)
        self.assertEqual([("worker", False), ("non_retriable", False)], self.gates())
        self.assertIn('"stopped"', self.rows())
        self.assert_nothing_delivered()

    def test_review_without_the_wraps_nothing_delivered(self):
        self.approve()
        self.assertIsNotNone(self.drive(wraps=False))
        self.assertEqual([("checks", True), ("regression", True), ("review", False), HELD], self.gates()[1:])
        self.assertIn("checks_failed", self.rows())
        self.assertEqual([], self.codex.started)
        self.assert_nothing_delivered()

    def test_plan_of_another_folder_starts_no_writer(self):
        got = self.live(plan=replace(self.plan, project_root=str(self.root / "projects" / "other")))
        self.assertEqual(Refused("plan_root_mismatch"), got)
        self.assertEqual([], list((self.root / "projects").iterdir()))
        self.assertEqual([], self.claude.started + self.codex.started)

    def test_crash_and_restart_delivers_once(self):
        self.approve()
        self.scenario(hang=True)
        self.on_sleep = lambda: self.die() if self.starts("claude") else None
        with self.assertRaises(Died):
            self.drive()
        self.end_programs()
        self.assertEqual([], list(self.out.iterdir()))

        self.scenario()
        self.open("boot-2")
        self.core.recover_project_runs("boot-2", now=NOW)
        self.assertIsNone(self.drive())
        self.assertEqual(1, self.rows().count('"outcome":"unknown"'))  # the cut session, by the real boot ports
        real = work_deliver.publish

        def publish(*args, **kw):
            real(*args, **kw)
            self.die()

        with patch.object(work_deliver, "publish", publish), self.assertRaises(Died):
            self.finish()
        self.assertEqual(1, len(list(self.out.iterdir())))

        self.open("boot-3")
        self.core.recover_project_runs("boot-3", now=NOW)
        self.assert_delivered(self.finish())
        self.finish()
        self.assert_delivered()
        self.assertEqual((2, 1), (len(self.starts("claude")), len(self.starts("codex"))))

    def test_one_small_job_lies_in_new_folder(self):
        self.approve()
        self.assertIsNone(self.drive())
        self.assertEqual([], list(self.out.iterdir()))  # accepted is not delivered yet
        self.assert_delivered(self.finish())
        (task,), (prompt,) = self.starts("claude"), self.starts("codex")
        for target in TARGETS:
            self.assertIn(target, task)
        self.assertIn("return a + b", prompt)  # the reviewer read what the writer wrote


if __name__ == "__main__":
    unittest.main()
