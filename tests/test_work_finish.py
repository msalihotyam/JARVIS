"""AC7FINAL1: the contract runs on the whole result, and only a pass reaches DONE.

The ledger, git and the notices are real and live under TEMP. The check process is
faked except in RealResultTests; the approval check there and here is Core's own.
"""

from dataclasses import replace
from datetime import datetime, timedelta, timezone, tzinfo
import inspect
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from jarvis import accept_card, work_finish
from jarvis.clarify import AcceptanceExample, ProjectBrief, brief_hash
from jarvis.core import AgentCore
from jarvis.memory import SQLiteMemoryStore
from jarvis.notify import NotificationCore
from jarvis.registry import ToolRegistry
from jarvis.work_checks import CheckRefused
from jarvis.work_deliver import DeliverRefused
from jarvis.work_finish import Answer, Delivered, Finished, finish_run
from jarvis.work_ledger import EventKind, RunSize, RunState, WorkEvent, WorkLedgerError, WorkRun
from jarvis.work_plan import Plan, PlanBudget, PlanCheck, PlanSlice, Refusal

NOW = datetime(2026, 12, 1, 9, tzinfo=timezone.utc)
HOUR = timedelta(hours=1)
ADD = AcceptanceExample("adding 5 TL shows 5 TL", check="unit test")
LOOK = AcceptanceExample("the window looks tidy", manual=True)
LIST = AcceptanceExample("the list shows every expense", check="list test")
BRIEF = ProjectBrief(goal="track expenses", acceptance_examples=(ADD, LIST))
MANUAL = ProjectBrief(goal="track expenses", acceptance_examples=(ADD, LOOK))
FILES = {
    "tests/__init__.py": "",
    "tests/test_good.py": "import os, unittest\n\n\nclass T(unittest.TestCase):\n    def test_it(self):\n"
                          "        self.assertFalse(os.path.exists('.git'))\n",
    "tests/test_bad.py": "import unittest\n\n\nclass T(unittest.TestCase):\n    def test_it(self):\n"
                         "        self.fail('no')\n",
}


class Autumn(tzinfo):
    """A zone in its repeated hour: two offsets for one wall time."""

    def utcoffset(self, when):
        return timedelta(hours=1 if when.fold else 2)

    def dst(self, when):
        return timedelta(0)


def ran(exit_code=0, timed_out=False, truncated=False):
    return SimpleNamespace(exit_code=exit_code, timed_out=timed_out, truncated=truncated)


def git(repo, *args):
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_AUTHOR_NAME="t",
               GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
    return subprocess.run([shutil.which("git"), "-C", str(repo), *args], env=env,
                          capture_output=True, check=True, text=True).stdout.strip()


class FinishCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.addClassCleanup(temp.cleanup)
        cls.repo = Path(temp.name).resolve() / "repo"
        cls.repo.mkdir()
        git(cls.repo, "init", "-q")
        for name, text in FILES.items():
            (cls.repo / name).parent.mkdir(exist_ok=True)
            (cls.repo / name).write_text(text, encoding="utf-8")
        git(cls.repo, "add", "-A")
        git(cls.repo, "commit", "-q", "-m", "one")
        cls.commit = git(cls.repo, "rev-parse", "HEAD")
        git(cls.repo, "update-ref", "refs/heads/jarvis/r/main", cls.commit)

    def setUp(self):
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        self.scratch = Path(temp.name).resolve()
        self.memory = SQLiteMemoryStore(self.scratch / "finish.sqlite")
        self.core = AgentCore(ToolRegistry(), self.memory)
        self.now = NOW + HOUR
        self.deliveries = []
        self.roots = []  # the folder that each delivery was told to use
        self.sent = {}
        self.outcome = None  # what the delivery returns or raises; None: it succeeds
        self.checks = self.fake_checks()

    def fake_checks(self):
        patcher = mock.patch.object(work_finish, "run_check", return_value=ran())
        self.addCleanup(patcher.stop)
        return patcher.start()

    def plan(self, checks=("contract-1", "contract-3", "contract-2"), names=("good",) * 3):
        return Plan(
            goal="repair source", project_root=str(self.repo),
            slices=(PlanSlice("s1", "repair a", ("src/a.py",), tuple(checks)),),
            targets=("src/a.py",), connector_classes=(), operation_classes=(),
            checks=tuple(PlanCheck(check, ("python", "-m", "unittest", f"tests.test_{name}"), 60, 4096, ())
                         for check, name in zip(checks, names)),
            budgets=PlanBudget(10, 5, 3, 7200, 50), child_count=1, expires_at=4102444800, new_dependencies=())

    def ready(self, brief=BRIEF, plan=None, to=RunState.ACCEPTING, run_id="r", **changes):
        """A run in the form the clarify step records, moved on by Core."""
        self.brief, self.bound = brief, plan or self.plan()
        planning = WorkRun(run_id=run_id, state=RunState.PLANNING, created_at=NOW, updated_at=NOW,
                           size=RunSize.SMALL)
        payload = {
            "plan": self.bound.to_dict(), "plan_hash": self.bound.plan_hash, "size": "small",
            "project_root": str(self.repo), "jarvis_repo": False, "brief_hash": brief_hash(brief),
            "approval": {"run_id": run_id, "plan_hash": self.bound.plan_hash, "approver": "readback",
                         "brief_hash": brief_hash(brief), "approved_at": int(NOW.timestamp()),
                         "expires_at": int((NOW + 24 * HOUR).timestamp())},
            "to": "planning", "boot_id": "old"}
        payload.update(changes)
        self.memory.append_work_run(planning, event_kind=EventKind.RUN_STATE, event_payload={
            key: value for key, value in payload.items() if value is not None}, prior=None)
        if "brief_hash" in changes:  # Core would not approve it; the ledger alone can hold it
            run = self.memory.latest_work_run(run_id)
            for state in (RunState.BUILDING, RunState.ACCEPTING):
                moved = replace(run, state=state)
                self.memory.append_work_run(moved, event_kind=EventKind.RUN_STATE, event_payload={}, prior=run)
                run = moved
            return
        extra = {RunState.INTEGRATING: {"result_commit": self.commit}}
        for state in (RunState.BUILDING, RunState.ACCEPTING, RunState.INTEGRATING):
            self.core.advance_project_run(run_id, state, boot_id="old", at=NOW, extra=extra.get(state))
            if state is to:
                return

    def interrupt(self):
        self.assertEqual(["r"], self.core.recover_project_runs("next", now=NOW + 2 * HOUR))

    def approval(self, run_id, now):
        return self.core._approval_gate(self.memory.latest_work_run(run_id), now)

    def deliver(self, run_id, commit, root):
        self.deliveries.append((run_id, commit))
        self.roots.append(root)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        if self.outcome is not None:
            return self.outcome
        self.sent[run_id, commit] = Delivered(commit, "the place")
        return self.sent[run_id, commit]

    def notify(self, point, key, step_key, seq):
        free = self.memory.work_events("r")[-1].seq + 1
        return NotificationCore(self.memory.append_work_event, self.memory.work_events).notify(
            "r", point, key, seq=free if seq is None else seq, at=self.now, step_key=step_key)

    def finish(self, run_id="r", **changes):
        given = {"brief": self.brief, "repo": self.repo, "scratch": self.scratch, "boot_id": "new",
                 "clock": lambda: self.now, "approval": self.approval, "deliver": self.deliver,
                 "delivered": lambda run_id, commit, root: self.sent.get((run_id, commit)),
                 "notify": self.notify}
        if changes.get("home"):  # only the live finish names its folder, and it builds the call itself
            return work_finish._ended(
                work_finish._Call(self.core, run_id, **{**given, "answer": None, **changes}))
        changes.pop("home", None)
        return finish_run(self.core, run_id, **{**given, **changes})

    def answer(self, **changes):
        return replace(Answer("r", self.bound.plan_hash, brief_hash(self.brief), self.commit), **changes)

    def payloads(self):
        return [json.loads(event.payload_json) for event in self.memory.work_events("r")]

    def points(self):
        return [payload["point"] for payload in self.payloads() if "point" in payload]

    def state(self, run_id="r"):
        return self.memory.latest_work_run(run_id).state

    def assert_refused(self, code, got, state=RunState.ACCEPTING):
        """A refusal that left the run where it was and delivered nothing."""
        self.assertIsInstance(got, Refusal, got)
        self.assertEqual(code, got.code, got)
        self.assertIs(state, self.state())
        self.assertEqual({}, self.sent)

    def assert_ended(self, reason, got, state=RunState.NEEDS_INPUT):
        """The run ended with a reason, one notice and no delivery."""
        self.assertIsInstance(got, Finished, got)
        self.assertIn(reason, got.reason)
        self.assertIs(state, got.state)
        self.assertIs(state, self.state())
        self.assertIn(got.reason, [payload.get("reason") for payload in self.payloads()])
        self.assertEqual("needs_input", self.points()[-1])
        self.assertEqual([], self.deliveries)
        self.assertNotIn("done", [payload.get("to") for payload in self.payloads()])
        self.assertEqual("wrong_state", self.finish().code)  # the end of this run
        self.assertEqual([], self.deliveries)


class RefusalTests(FinishCase):
    def test_failed_example_never_reaches_done(self):
        for result, why in ((ran(1), "exit code 1"), (ran(None), "exit code None"),
                            (ran(0, timed_out=True), "timed out"), (ran(0, truncated=True), "too much output")):
            with self.subTest(why=why):
                self.setUp()
                self.ready()
                self.checks.side_effect = [ran(), result]
                self.assert_ended(f"failed: example 2 'the list shows every expense' ({why})", self.finish())

    def test_rejected_example_never_reaches_done(self):
        self.ready(MANUAL)
        got = self.finish(answer=self.answer(accepted=(2,), rejected=(2,)))
        self.assert_ended("rejected: example 2 'the window looks tidy'", got)

    def test_late_accept_after_expiry_is_refused(self):
        self.ready(MANUAL)
        self.assertIs(RunState.ACCEPTING, self.finish().state)
        self.now = NOW + 25 * HOUR
        self.assert_ended("expired", self.finish(answer=self.answer(accepted=(2,))))

    def test_missing_contract_is_refused(self):
        self.ready(brief_hash=None)
        self.assert_ended("no recorded brief", self.finish(approval=lambda *_: None))

    def test_brief_without_example_is_refused(self):
        self.ready(ProjectBrief(goal="track expenses"))
        self.assert_ended("no acceptance example", self.finish())

    def test_example_without_check_is_refused(self):
        self.ready(plan=self.plan(("contract-1",)))
        self.assert_ended("no check in the plan for example 2 'the list shows every expense'", self.finish())
        self.checks.assert_not_called()

    def test_plan_with_one_check_id_twice_is_refused(self):
        self.ready(plan=self.plan(("contract-1", "contract-2", "contract-2")))
        self.assert_ended("a check id more than once", self.finish())

    def test_expired_approval_is_refused(self):
        self.ready()
        self.now = NOW + 25 * HOUR
        self.assert_ended("approval refused: the approval is expired", self.finish())
        self.checks.assert_not_called()

    def test_approval_that_expires_during_the_checks_is_refused(self):
        self.ready()

        def slow(*_, **__):
            self.now = NOW + 25 * HOUR
            return ran()
        self.checks.side_effect = slow
        self.assert_ended("expired", self.finish())

    def test_expired_approval_while_integrating_fails_the_run(self):
        self.ready(to=RunState.INTEGRATING)
        self.now = NOW + 25 * HOUR
        self.assert_ended("expired", self.finish(), RunState.FAILED)

    def test_interrupted_accepting_run_rechecks_approval(self):
        self.ready()
        self.interrupt()
        self.now = NOW + 25 * HOUR
        self.assert_ended("expired", self.finish())

    def end(self, ending):
        """Take a new run to NEEDS_INPUT in one of the ways a run can end there."""
        if ending == "no contract":
            self.ready(MANUAL, brief_hash=None)
            return self.finish(approval=lambda *_: None)
        self.ready(MANUAL)
        if ending == "failed check":
            self.checks.return_value = ran(1)
        elif ending == "expired":
            self.now = NOW + 25 * HOUR
        return self.finish(answer=self.answer(rejected=(2,)) if ending == "rejected" else None)

    def test_run_that_ended_stays_ended_after_a_restart(self):
        restart, resume = RunState.INTERRUPTED, RunState.ACCEPTING
        for ending in ("failed check", "rejected", "no contract", "expired"):
            for way in ((restart,), (RunState.PAUSED, restart), (restart, resume), (resume,), (resume, restart)):
                with self.subTest(ending=ending, way=way):
                    self.setUp()
                    self.assertIs(RunState.NEEDS_INPUT, self.end(ending).state)
                    for step in way:
                        self.now += HOUR
                        if step is restart:
                            self.assertEqual(["r"], self.core.recover_project_runs("next", now=self.now))
                        else:
                            self.core.advance_project_run("r", step, boot_id="new", at=self.now)
                    self.checks.return_value = ran()
                    for answer in (None, self.answer(accepted=(2,))):
                        got = self.finish(answer=answer, approval=lambda *_: None)
                        self.assert_refused("wrong_state", got, way[-1])
                    self.assertEqual([], self.deliveries)

    def during_approval(self, act, **changes):
        """The first caller; ``act`` is what others do while its approval is checked."""
        todo = [act]

        def approval(*_):
            if todo:
                todo.pop()()
            return None
        return self.finish(approval=approval, **changes)

    def second(self, ending):
        """Another caller ends the run that is there."""
        if ending == "failed check":
            self.checks.return_value = ran(1)
        got = self.finish(answer=self.answer(rejected=(2,)) if ending == "rejected" else None,
                          approval=lambda *_: "gone" if ending == "expired" else None)
        self.checks.return_value = ran()
        return got

    def test_interrupted_run_ended_by_a_second_caller_is_not_resumed(self):
        for ending in ("failed check", "rejected", "expired", "no contract"):
            for accepts in (False, True):
                with self.subTest(ending=ending, accepts=accepts):
                    self.setUp()
                    self.ready(MANUAL, **({"brief_hash": None} if ending == "no contract" else {}))
                    self.interrupt()
                    seen = []
                    got = self.during_approval(lambda: seen.append(self.second(ending).state),
                                               answer=self.answer(accepted=(2,)) if accepts else None)
                    self.assertEqual([RunState.NEEDS_INPUT], seen)
                    self.assert_refused("wrong_state", got, RunState.NEEDS_INPUT)
                    self.assertEqual([], self.deliveries)
                    self.assertEqual("needs_input", self.payloads()[-2]["to"])  # the notice is last

    def test_run_ended_and_interrupted_again_is_not_resumed(self):
        for later in (HOUR, 0 * HOUR):  # without time between them the two interrupted runs are equal
            with self.subTest(later=later):
                self.setUp()
                self.ready(MANUAL)
                self.interrupt()
                before = self.memory.latest_work_run("r")
                seen = []

                def act():
                    seen.append(self.second("rejected").state)
                    self.core.recover_project_runs("third", now=before.updated_at + later)
                    seen.append(before == self.memory.latest_work_run("r"))
                got = self.during_approval(act, answer=self.answer(accepted=(2,)))
                self.assertEqual([RunState.NEEDS_INPUT, not later], seen)
                self.assert_refused("wrong_state", got, RunState.INTERRUPTED)
                self.assertEqual([], self.deliveries)

    def test_run_ended_and_resumed_during_the_checks_is_not_delivered(self):
        for later in (HOUR, 0 * HOUR):
            with self.subTest(later=later):
                self.setUp()
                self.ready()
                before = self.memory.latest_work_run("r")
                self.now = before.updated_at
                seen = []

                def act(*_, **__):
                    self.checks.side_effect = None
                    seen.append(self.second("expired").state)
                    self.core.advance_project_run(
                        "r", RunState.ACCEPTING, boot_id="new", at=before.updated_at + later)
                    seen.append(before == self.memory.latest_work_run("r"))
                    return ran()
                self.checks.side_effect = act
                self.assert_refused("unavailable", self.finish())
                self.assertEqual([RunState.NEEDS_INPUT, not later], seen)
                self.assertEqual([], self.deliveries)

    def test_interrupted_run_moved_on_by_a_second_caller_is_not_resumed(self):
        for state, brief, end, sent in (
                (RunState.ACCEPTING, MANUAL, RunState.ACCEPTING, 0), (RunState.ACCEPTING, BRIEF, RunState.DONE, 1),
                (RunState.INTEGRATING, BRIEF, RunState.DONE, 1), (RunState.INTEGRATING, BRIEF, RunState.FAILED, 0)):
            with self.subTest(state=state, end=end):
                self.setUp()
                self.ready(brief, to=state)
                self.interrupt()
                seen = []
                got = self.during_approval(lambda: seen.append(
                    self.second("expired" if end is RunState.FAILED else "").state))
                self.assertEqual([end], seen)
                self.assertEqual("wrong_state", got.code)
                self.assertIs(end, self.state())
                self.assertEqual(sent, len(self.deliveries))

    def move(self, *states):
        """Another caller moves the run on without time between the moves."""
        for state in states:
            self.core.advance_project_run(
                "r", state, boot_id="new", at=self.memory.latest_work_run("r").updated_at)

    def test_run_rebuilt_during_the_checks_is_not_delivered(self):
        self.ready()
        before = self.memory.latest_work_run("r")
        self.now = before.updated_at
        seen = []

        def act(*_, **__):
            self.checks.side_effect = None
            self.move(RunState.BUILDING, RunState.ACCEPTING)
            seen.append(self.memory.latest_work_run("r"))
            return ran()
        self.checks.side_effect = act
        self.assert_refused("unavailable", self.finish())
        self.assertEqual([before], seen)
        self.assertEqual([], self.deliveries)

    def test_accepted_run_moved_by_another_caller_is_not_delivered(self):
        for state in (RunState.CANCELLED, RunState.FAILED, RunState.PAUSED):
            for when, code in (("approval", "wrong_state"), ("accepted", "wrong_state"), ("claim", "unavailable")):
                with self.subTest(state=state, when=when):
                    self.setUp()
                    self.ready(to=RunState.ACCEPTING if when == "accepted" else RunState.INTEGRATING)
                    if when == "approval":
                        got = self.during_approval(lambda: self.move(state))
                    elif when == "accepted":
                        real = self.memory.append_work_run_at

                        def append(run, **given):
                            seq = real(run, **given)
                            if run.state is RunState.INTEGRATING:
                                self.move(state)
                            return seq
                        with mock.patch.object(self.memory, "append_work_run_at", append):
                            got = self.finish()
                    else:
                        ticks = iter((lambda: None, lambda: self.move(state)))  # approval, then the claim

                        def clock():
                            next(ticks)()
                            return self.now
                        got = self.finish(clock=clock)
                    self.assert_refused(code, got, state)
                    self.assertEqual([], self.deliveries)

    def test_run_ended_during_the_checks_does_not_wait_for_a_human(self):
        self.ready(MANUAL)
        seen = []

        def act(*_, **__):
            self.checks.side_effect = None
            seen.append(self.second("rejected").state)
            return ran()
        self.checks.side_effect = act
        self.assert_refused("wrong_state", self.finish(), RunState.NEEDS_INPUT)
        self.assertEqual([RunState.NEEDS_INPUT], seen)
        self.assertEqual(["needs_input"], self.points())

    def ended_before_the_notice(self, end, **changes):
        """The first caller; ``end`` is what another caller does just before its notice is stored."""
        todo = [end]

        def notify(*args):
            if todo:
                todo.pop()()
            return self.notify(*args)
        return self.finish(notify=notify, **changes)

    def test_run_ended_before_the_notice_gets_no_waiting_notice(self):
        ways = {"done": (lambda: self.finish(answer=self.answer(accepted=(2,))), RunState.DONE, "done"),
                "rejected": (lambda: self.second("rejected"), RunState.NEEDS_INPUT, "needs_input"),
                "expired": (lambda: self.second("expired"), RunState.NEEDS_INPUT, "needs_input")}
        for name, (end, state, point) in ways.items():
            for told in (False, True):  # told: an earlier call has stored the waiting notice
                with self.subTest(name=name, told=told):
                    self.setUp()
                    self.ready(MANUAL)
                    if told:
                        self.assertIs(RunState.ACCEPTING, self.finish().state)
                    got = self.ended_before_the_notice(end)
                    self.assertIsInstance(got, Refusal, got)
                    self.assertEqual("wrong_state", got.code)
                    self.assertIs(state, self.state())
                    self.assertEqual(["awaiting_acceptance"] * told + [point], self.points())
                    self.assertEqual(int(state is RunState.DONE), len(self.deliveries))

    def test_run_ended_while_the_notice_is_lost_is_not_waiting(self):
        self.ready(MANUAL)

        def notify(*_):
            self.second("rejected")
            raise OSError
        self.assert_refused("wrong_state", self.finish(notify=notify), RunState.NEEDS_INPUT)

    def test_refusal_after_a_lost_notice_carries_the_count(self):
        def moved(*_):
            self.second("rejected")
            raise OSError

        def broken(*_):
            patch = mock.patch.object(self.memory, "work_events", side_effect=OSError)
            patch.start()
            self.addCleanup(patch.stop)
            raise OSError
        for notify, code in ((moved, "wrong_state"), (broken, "unavailable")):
            with self.subTest(code=code):
                self.setUp()
                self.ready(MANUAL)
                got = self.finish(notify=notify)
                self.assertIsInstance(got, work_finish.LostRefusal)
                self.assertEqual((code, 1), (got.code, got.lost))

    def test_refusal_without_a_lost_notice_is_a_plain_one(self):
        self.ready(MANUAL)
        self.assertIs(Refusal, type(self.finish(halt=lambda _s: "interrupted")))

    def before_the_first_move(self, act, **changes):
        """The first caller; ``act`` is what others do just before its first move is stored."""
        real, todo = self.memory.append_work_run_at, [act]

        def append(run, **given):
            if todo:
                todo.pop()()
            return real(run, **given)
        with mock.patch.object(self.memory, "append_work_run_at", append):
            got = self.finish(**changes)
        self.assertEqual([], todo)
        return got

    def test_run_ended_just_before_the_move_is_stored_stays_ended(self):
        for interrupted in (False, True):
            with self.subTest(interrupted=interrupted):
                self.setUp()
                self.ready(MANUAL)
                if interrupted:
                    self.interrupt()
                seen = []
                got = self.before_the_first_move(lambda: seen.append(self.second("rejected").state),
                                                 answer=self.answer(accepted=(2,)))
                self.assertEqual([RunState.NEEDS_INPUT], seen)
                self.assert_refused("wrong_state" if interrupted else "unavailable", got, RunState.NEEDS_INPUT)
                self.assertEqual([], self.deliveries)

    def test_run_rebuilt_just_before_the_move_is_stored_is_not_delivered(self):
        self.ready()
        before = self.memory.latest_work_run("r")
        self.now = before.updated_at
        got = self.before_the_first_move(lambda: self.move(RunState.BUILDING, RunState.ACCEPTING))
        self.assertEqual(before, self.memory.latest_work_run("r"))  # only the version tells them apart
        self.assert_refused("unavailable", got)
        self.assertEqual([], self.deliveries)

    def test_run_moved_between_the_first_reads_is_not_delivered(self):
        self.ready()
        todo = [lambda: self.move(RunState.PAUSED)]

        def then_move(real):
            def read(run_id):
                found = real(run_id)
                if todo:
                    todo.pop()()
                return found
            return read
        with (mock.patch.object(self.memory, "work_events", then_move(self.memory.work_events)),
              mock.patch.object(self.memory, "latest_work_run", then_move(self.memory.latest_work_run))):
            got = self.finish(approval=lambda *_: None)
        self.assert_refused("wrong_state", got, RunState.PAUSED)
        self.assertEqual([], self.deliveries)

    def test_store_appends_a_move_only_at_the_version_that_was_read(self):
        self.ready()
        run, events = self.memory.latest_work_run("r"), self.memory.work_events("r")
        moved, version = replace(run, state=RunState.BUILDING), events[-1].seq
        good = {"run": moved, "version": version, "event_kind": EventKind.RUN_STATE, "event_payload": {}}
        for bad in ({"version": version - 1}, {"version": version + 1}, {"version": 0}, {"version": -1},
                    {"version": None}, {"version": str(version)}, {"version": float(version)},
                    {"version": True}, {"run": None}, {"event_kind": "run_state"}):
            with self.subTest(bad=bad):
                given = {**good, **bad}
                with self.assertRaises(WorkLedgerError):
                    self.memory.append_work_run_at(given.pop("run"), **given)
                self.assertEqual((run, events), (self.memory.latest_work_run("r"), self.memory.work_events("r")))
        given = dict(good)
        self.assertEqual(version + 1, self.memory.append_work_run_at(given.pop("run"), **given))
        self.assertEqual(moved, self.memory.latest_work_run("r"))
        self.assertEqual(version + 1, self.memory.work_events("r")[-1].seq)

    def test_run_held_before_a_restart_is_not_resumed(self):
        for hold in (RunState.PAUSED, RunState.BLOCKED_BUDGET):
            for state in (RunState.ACCEPTING, RunState.INTEGRATING):
                with self.subTest(hold=hold, state=state):
                    self.setUp()
                    self.ready(to=state)
                    self.move(hold)
                    self.interrupt()
                    got = self.finish()
                    self.assert_refused("wrong_state", got, RunState.INTERRUPTED)
                    self.assertIn(hold.value, got.detail)
                    self.assertEqual([], self.deliveries)
                    self.move(state)  # a resume lets it go on
                    self.assertIs(RunState.DONE, self.finish().state)

    def test_result_of_an_earlier_acceptance_is_not_delivered(self):
        self.ready(to=RunState.INTEGRATING)
        self.move(RunState.BUILDING, RunState.ACCEPTING, RunState.INTEGRATING)
        self.assert_refused("no_result", self.finish(), RunState.INTEGRATING)
        self.move(RunState.PAUSED, RunState.INTEGRATING)
        self.assert_refused("no_result", self.finish(), RunState.INTEGRATING)
        self.assertEqual([], self.deliveries)

    def test_folder_is_compared_by_identity(self):
        self.ready()
        twin = str(self.repo).swapcase()  # another folder where names are case-sensitive
        with mock.patch("os.path.samefile", return_value=False):
            self.assert_refused("repo", self.finish(repo=twin))
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.repo)  # an empty path must not mean the current folder
        for bad in (None, "", b"", "a\0b", self.scratch / "missing"):
            with self.subTest(bad=bad):
                self.assert_refused("repo", self.finish(repo=bad))
        self.assertIs(RunState.DONE, self.finish(repo=self.repo / ".." / "repo").state)

    def behind_a_junction(self):
        """The repository through a link on its parent folder, and a call that retargets the link.

        The other target holds a copy with another commit on the same run branch.
        """
        import _winapi
        link, other = self.scratch / "link", self.scratch / "other"
        shutil.copytree(self.repo, other / "repo")
        git(other / "repo", "commit", "-q", "--allow-empty", "-m", "two")
        git(other / "repo", "update-ref", "refs/heads/jarvis/r/main", "HEAD")
        self.assertNotEqual(self.commit, git(other / "repo", "rev-parse", "HEAD"))
        _winapi.CreateJunction(str(self.repo.parent), str(link))
        self.addCleanup(lambda: os.path.lexists(link) and os.rmdir(link))  # the link only, not its target

        def retarget():
            os.rmdir(link)
            _winapi.CreateJunction(str(other), str(link))
        return link / "repo", retarget

    @unittest.skipUnless(os.name == "nt", "junctions")
    def test_parent_link_retargeted_during_the_call_delivers_nothing_of_the_copy(self):
        def approval(call):
            """Retarget the link in this approval check."""
            calls = []

            def check(*_):
                calls.append(1)
                if len(calls) == call:
                    self.retarget()
            return {"approval": check}

        def deliver(*args):
            self.retarget()
            return self.deliver(*args)
        ways = {"first approval": lambda: approval(1), "second approval": lambda: approval(2),
                "delivery": lambda: {"deliver": deliver}}
        for name, way in ways.items():
            with self.subTest(name=name):
                self.setUp()
                self.ready()
                repo, self.retarget = self.behind_a_junction()
                self.assertEqual(Finished(RunState.DONE, commit=self.commit), self.finish(repo=repo, **way()))
                self.assertEqual([("r", self.commit)], self.deliveries)
                self.assertEqual([str(self.repo)], self.roots)
                self.assertNotEqual(self.commit, git(repo, "rev-parse", "HEAD"))  # the link did move

    @unittest.skipUnless(os.name == "nt", "junctions")
    def test_lookup_of_an_earlier_delivery_gets_the_resolved_folder(self):
        self.ready()
        self.outcome = OSError("gone")
        self.assert_refused("delivery_unknown", self.finish(), RunState.INTEGRATING)
        self.interrupt()  # the clock is read for the move back, between the check of the folder and the lookup
        repo, retarget = self.behind_a_junction()
        seen, todo = [], [retarget]

        def clock():
            if todo:
                todo.pop()()
            return self.now

        def delivered(run_id, commit, root):
            seen.append((run_id, commit, root))
            return Delivered(commit, "the place")
        got = self.finish(repo=repo, clock=clock, delivered=delivered)
        self.assertEqual([], todo)
        self.assertIs(RunState.DONE, got.state)
        self.assertEqual([("r", self.commit, str(self.repo))], seen)

    @unittest.skipUnless(os.name == "nt", "junctions")
    def test_parent_link_to_a_copy_is_refused(self):
        self.ready()
        repo, retarget = self.behind_a_junction()
        retarget()
        self.assert_refused("repo", self.finish(repo=repo))
        # Retargeted to the project right after it was resolved: the resolved folder counts.
        places = [self.scratch / "other" / "repo"]

        class Moving(os.PathLike):
            def __fspath__(_):
                return str(places.pop() if places else self.repo)
        self.assert_refused("repo", self.finish(repo=Moving()))
        self.assertEqual([], self.deliveries)

    def test_relative_folder_is_read_once(self):
        self.ready()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.repo.parent)
        got = self.finish(repo="repo", approval=lambda *_: os.chdir(self.repo / "tests"))
        self.assertIs(RunState.DONE, got.state)

    def test_clock_in_a_repeated_hour_finishes_in_one_call(self):
        for fold in (0, 1):
            with self.subTest(fold=fold):
                self.setUp()
                self.ready()
                self.now = datetime(2026, 12, 1, 14, 30, tzinfo=Autumn(), fold=fold)
                self.assertIs(RunState.DONE, self.finish().state)
                self.assertEqual(1, len(self.deliveries))

    def test_approval_check_without_a_verdict_moves_nothing(self):
        self.ready()
        for verdict in (True, False, 0, {}):
            with self.subTest(verdict=verdict):
                self.assert_refused("unavailable", self.finish(approval=lambda *_: verdict))
        self.assert_ended("approval refused: ", self.finish(approval=lambda *_: ""))

    def test_bad_run_id_is_refused(self):
        self.ready()
        for run_id in (None, 7, "", "../r", "r/x", "a" * 65, "r\n"):
            with self.subTest(run_id=run_id):
                self.assertEqual(Refusal("input", "invalid run id"), self.finish(run_id))

    def test_malformed_answer_is_refused(self):
        self.ready(MANUAL)
        good = self.answer()
        for bad in ("yes", {"accepted": (2,)}, replace(good, accepted=[2]), replace(good, accepted=(True,)),
                    replace(good, rejected=("2",)), replace(good, rejected=None)):
            with self.subTest(bad=bad):
                self.assertEqual("malformed answer", self.finish(answer=bad).detail)
        self.assertIs(RunState.ACCEPTING, self.state())

    def test_answer_for_another_result_is_refused(self):
        self.ready(MANUAL)
        for field in ("run_id", "plan_hash", "brief_hash", "commit"):
            with self.subTest(field=field):
                told = self.answer(accepted=(2,), **{field: "0" * 40})
                self.assert_refused("stale_answer", self.finish(answer=told))

    def test_answer_about_a_checked_example_is_refused(self):
        self.ready(MANUAL)
        for told in (self.answer(accepted=(1, 2)), self.answer(rejected=(3,))):
            with self.subTest(told=told):
                self.assert_refused("input", self.finish(answer=told))

    def test_frozen_execution_is_refused(self):
        self.ready()
        with mock.patch.object(self.core, "execution_gate", return_value=False):
            self.assert_refused("policy", self.finish())

    def test_unknown_run_is_refused(self):
        self.ready()
        self.assertEqual("unknown_run", self.finish("other").code)

    def test_other_states_are_refused(self):
        self.ready(to=RunState.BUILDING)
        self.assert_refused("wrong_state", self.finish(), RunState.BUILDING)
        self.interrupt()
        self.assert_refused("wrong_state", self.finish(), RunState.INTERRUPTED)

    def test_plan_that_does_not_match_its_hash_is_refused(self):
        self.ready()
        run = self.memory.latest_work_run("r")
        other = self.plan(("contract-1",)).to_dict()
        self.memory.append_work_run(
            replace(run, state=RunState.BUILDING), event_kind=EventKind.RUN_STATE, prior=run,
            event_payload={"plan": other, "plan_hash": self.bound.plan_hash, "project_root": str(self.repo),
                           "brief_hash": brief_hash(BRIEF)})
        self.core.recover_project_runs("new", now=NOW)
        run = self.memory.latest_work_run("r")
        self.memory.append_work_run(replace(run, resume_state=RunState.ACCEPTING), prior=run,
                                    event_kind=EventKind.RUN_STATE, event_payload={})
        self.assert_refused("plan", self.finish(approval=lambda *_: None), RunState.INTERRUPTED)

    def test_other_repository_is_refused(self):
        self.ready()
        self.assert_refused("repo", self.finish(repo=self.scratch))

    def test_other_brief_is_refused(self):
        self.ready()
        for other in (MANUAL, ProjectBrief(goal="track expenses")):
            with self.subTest(other=other):
                self.assert_refused("brief", self.finish(brief=other))
        self.assert_refused("input", self.finish(brief=None))

    def test_missing_branch_is_refused(self):
        self.ready(run_id="nobranch")
        self.ready()
        self.assertEqual("no_result", self.finish("nobranch").code)
        self.assertIs(RunState.ACCEPTING, self.state("nobranch"))

    def test_longer_branch_name_is_not_the_run_branch(self):
        self.ready(run_id="longer")
        git(self.repo, "update-ref", "refs/heads/jarvis/longer/main/x", self.commit)
        self.assertEqual("no_result", self.finish("longer").code)

    def test_branch_that_points_to_another_branch_is_refused(self):
        self.ready(run_id="linked")
        git(self.repo, "symbolic-ref", "refs/heads/jarvis/linked/main", "refs/heads/jarvis/r/main")
        self.assertEqual("no_result", self.finish("linked").code)

    def test_integrating_run_without_a_result_is_refused(self):
        for value in (None, 7, "main", "a" * 39):
            with self.subTest(value=value):
                self.setUp()
                self.ready()
                self.core.advance_project_run("r", RunState.INTEGRATING, boot_id="old", at=NOW,
                                              extra={"result_commit": value})
                self.assert_refused("no_result", self.finish(), RunState.INTEGRATING)

    def test_check_that_did_not_run_decides_nothing(self):
        self.ready()
        self.checks.side_effect = CheckRefused("tool_missing")
        got = self.finish()
        self.assert_refused("check_not_run", got)
        self.assertIn("tool_missing", got.detail)

    def test_injected_parts_that_raise_do_not_escape(self):
        self.ready()
        broken = mock.Mock(side_effect=OSError("secret"))
        for part in ("clock", "approval"):
            with self.subTest(part=part):
                got = self.finish(**{part: broken})
                self.assert_refused("unavailable", got)
                self.assertNotIn("secret", got.detail)
        self.assert_refused("unavailable", self.finish(scratch=self.scratch / "missing"))


class DeliveryTests(FinishCase):
    def deliver_without_done(self):
        """The delivery succeeds and the DONE write fails, so its claim stays open."""
        real = self.memory.append_work_run_at

        def crash(run, **given):
            if run.state is RunState.DONE:
                raise OSError("disk")
            return real(run, **given)
        with mock.patch.object(self.memory, "append_work_run_at", side_effect=crash):
            self.assertEqual("unavailable", self.finish().code)
        self.assertIs(RunState.INTEGRATING, self.state())
        self.assertEqual([("r", self.commit)], self.deliveries)

    def mark(self, mark):
        """What another caller of the finish step records about its delivery."""
        payload = json.dumps({"delivery": mark, "commit": self.commit, "attempt": 0},
                             sort_keys=True, separators=(",", ":"))
        self.memory.append_work_event(
            WorkEvent("r", self.memory.work_events("r")[-1].seq + 1, EventKind.PROGRESS, self.now, None, payload),
            idempotency_key=f"finish:r:0:{mark}")

    def expire(self):
        self.now = NOW + 49 * HOUR
        self.assertIn("expired", self.approval("r", self.now))

    def test_crash_after_delivery_delivers_once(self):
        self.ready()
        self.deliver_without_done()
        self.interrupt()
        self.assertIs(RunState.DONE, self.finish().state)
        self.assertEqual([("r", self.commit)], self.deliveries)

    def test_delivered_result_is_done_after_the_approval_expired(self):
        for restarted in (False, True):
            with self.subTest(restarted=restarted):
                self.setUp()
                self.ready()
                self.deliver_without_done()
                if restarted:
                    self.interrupt()
                self.expire()
                self.assertEqual(Finished(RunState.DONE, commit=self.commit), self.finish())
                self.assertEqual([("r", self.commit)], self.deliveries)
                self.assertEqual("the place", self.payloads()[-2]["delivered_to"])
                self.assertEqual("done", self.points()[-1])
                self.assertNotIn("failed", self.points())

    def test_open_claim_without_a_receipt_stays_open_after_the_approval_expired(self):
        lost = mock.Mock(side_effect=OSError("gone"))
        for restarted in (False, True):
            for delivered, code in ((lambda *_: None, "delivery_unknown"), (lost, "unavailable"),
                                    (lambda *_: Delivered("0" * 40, "x"), "delivery_unknown")):
                with self.subTest(restarted=restarted, code=code):
                    self.setUp()
                    self.ready()
                    self.outcome = OSError("gone")
                    self.assert_refused("delivery_unknown", self.finish(), RunState.INTEGRATING)
                    self.outcome = None
                    if restarted:
                        self.interrupt()
                    self.expire()
                    for _ in range(2):
                        self.assert_refused(code, self.finish(delivered=delivered), RunState.INTEGRATING)
                    self.assertEqual(1, len(self.deliveries))
                    self.assertEqual(["interrupted"] if restarted else [], self.points())
                    found = Delivered(self.commit, "the place")
                    self.assertIs(RunState.DONE, self.finish(delivered=lambda *_: found).state)

    def lose_the_delivery(self, **given):
        """The delivery raises, so its claim stays open and nobody knows what stands at the place."""
        self.outcome = OSError("gone")
        self.assert_refused("delivery_unknown", self.finish(**given), RunState.INTEGRATING)
        self.outcome = None

    def test_public_form_takes_no_folder_of_the_deliveries(self):
        self.assertEqual(
            ["core", "run_id", "brief", "repo", "scratch", "boot_id", "clock", "approval", "deliver",
             "delivered", "notify", "answer", "halt"], list(inspect.signature(finish_run).parameters))

    def test_absent_delivery_gives_the_claim_back_and_the_next_call_delivers(self):
        for restarted in (False, True):
            with self.subTest(restarted=restarted):
                self.setUp()
                self.ready()
                self.lose_the_delivery(home="here")
                if restarted:
                    self.interrupt()
                given = {"home": "here", "delivered": lambda *_: "absent"}
                self.assert_refused("not_delivered", self.finish(**given), RunState.INTEGRATING)
                self.assertEqual(1, len(self.deliveries))
                self.assertIs(RunState.DONE, self.finish(**given).state)
                self.assertEqual(2, len(self.deliveries))

    def test_absent_delivery_asks_the_approval_before_the_next_one(self):
        self.ready()
        self.lose_the_delivery(home="here")
        self.expire()
        given = {"home": "here", "delivered": lambda *_: "absent"}
        self.assert_refused("not_delivered", self.finish(**given), RunState.INTEGRATING)
        self.assertIs(RunState.FAILED, self.finish(**given).state)
        self.assertEqual(1, len(self.deliveries))
        self.assertEqual({}, self.sent)

    def test_every_other_answer_of_the_lookup_keeps_the_claim(self):
        class Word(str):
            pass

        for stored, home, found in (
                ("here", "there", "absent"), ("here", "", "absent"), ("", "here", "absent"), ("", "", "absent"),
                ("here", "here", None), ("here", "here", ""), ("here", "here", "ABSENT"), ("here", "here", False),
                ("here", "here", ("absent",)), ("here", "here", Word("absent")),
                ("here", "here", Refusal("absent", "absent"))):
            with self.subTest(stored=stored, home=home, found=found):
                self.setUp()
                self.ready()
                self.lose_the_delivery(home=stored)
                for _ in range(2):
                    got = self.finish(home=home, delivered=lambda *_, found=found: found)
                    self.assert_refused("delivery_unknown", got, RunState.INTEGRATING)
                self.assertEqual(1, len(self.deliveries))

    def test_folder_of_the_newest_claim_counts(self):
        self.ready()
        absent = {"delivered": lambda *_: "absent"}
        self.lose_the_delivery(home="here")
        self.assert_refused("not_delivered", self.finish(home="here", **absent), RunState.INTEGRATING)
        self.lose_the_delivery(home="there")
        self.assert_refused("delivery_unknown", self.finish(home="here", **absent), RunState.INTEGRATING)
        self.assert_refused("not_delivered", self.finish(home="there", **absent), RunState.INTEGRATING)

    def test_open_claim_is_settled_before_a_missing_contract_ends_the_run(self):
        self.ready(ProjectBrief(goal="track expenses"), to=RunState.INTEGRATING)
        self.mark("claimed")
        asked = mock.Mock(return_value="")
        self.assert_refused("delivery_unknown", self.finish(approval=asked), RunState.INTEGRATING)
        found = Delivered(self.commit, "the place")
        self.assertIs(RunState.DONE, self.finish(approval=asked, delivered=lambda *_: found).state)
        asked.assert_not_called()
        self.assertEqual([], self.deliveries)

    def test_claim_that_was_given_back_does_not_pass_an_expired_approval(self):
        self.ready()
        self.outcome = Refusal("full", "no space")
        self.assert_refused("not_delivered", self.finish(), RunState.INTEGRATING)
        self.outcome = None
        self.expire()
        got = self.finish()
        self.assertIs(RunState.FAILED, got.state)
        self.assertIn("expired", got.reason)
        self.assertEqual(1, len(self.deliveries))

    def test_claim_given_back_during_the_call_starts_no_delivery(self):
        self.ready()
        self.outcome = OSError("gone")
        self.assert_refused("delivery_unknown", self.finish(), RunState.INTEGRATING)
        self.outcome = None
        self.expire()
        real, waiting = self.memory.latest_work_run, [True]

        def latest(run_id):
            if waiting:  # the first caller learns now that nothing was delivered
                waiting.pop()
                self.mark("not_delivered")
            return real(run_id)
        with mock.patch.object(self.memory, "latest_work_run", side_effect=latest):
            self.assert_refused("wrong_state", self.finish(), RunState.INTEGRATING)
        self.assertEqual(1, len(self.deliveries))
        self.assertIs(RunState.FAILED, self.finish().state)
        self.assertEqual(1, len(self.deliveries))

    def test_failed_delivery_is_not_done(self):
        self.ready()
        self.outcome = Refusal("full", "no space")
        self.assert_refused("not_delivered", self.finish(), RunState.INTEGRATING)
        self.assert_refused("not_delivered", self.finish(), RunState.INTEGRATING)
        self.assertNotIn("done", self.points())
        self.outcome = None  # it said that nothing happened, so it may be tried again
        self.assertIs(RunState.DONE, self.finish().state)
        self.assertEqual(3, len(self.deliveries))

    def test_refusal_of_the_delivery_module_gives_the_claim_back_and_keeps_its_code(self):
        self.ready()
        # It is an exception class, but the delivery returns it and does not raise it.
        refused = mock.Mock(return_value=DeliverRefused("destination_exists", "the folder is taken"))
        got = self.finish(deliver=refused)
        self.assert_refused("not_delivered", got, RunState.INTEGRATING)
        self.assertIn("destination_exists", got.detail)
        self.assertIn("the folder is taken", got.detail)
        self.assertNotIn("done", self.points())
        refused.assert_called_once()
        self.assertIs(RunState.DONE, self.finish().state)
        self.assertEqual(1, len(self.deliveries))

    def test_refusal_after_rename_keeps_the_claim(self):
        for refusal in (DeliverRefused("delivery_failed", "OSError: the drive is gone"), Refusal("full", "x")):
            with self.subTest(refusal=type(refusal).__name__):
                self.setUp()
                self.ready()

                def late(run_id, commit, root):
                    self.deliver(run_id, commit, root)  # the rename took effect
                    return refusal
                got = self.finish(deliver=late)
                self.assertEqual("delivery_unknown", got.code)
                self.assertIs(RunState.INTEGRATING, self.state())
                self.assertEqual(["claimed"], [each["delivery"] for each in self.payloads() if "delivery" in each])
                again = mock.Mock()
                self.assertIs(RunState.DONE, self.finish(deliver=again).state)
                again.assert_not_called()  # so there is no second copy

    def test_refusal_with_a_lookup_that_stops_keeps_the_claim(self):
        self.ready()
        self.outcome = Refusal("full", "no space")
        got = self.finish(delivered=mock.Mock(side_effect=OSError("gone")))
        self.assert_refused("delivery_unknown", got, RunState.INTEGRATING)
        self.assertEqual(["claimed"], [each["delivery"] for each in self.payloads() if "delivery" in each])

    def test_refusal_with_a_place_that_cannot_be_read_keeps_the_claim(self):
        self.ready()
        self.outcome = Refusal("full", "no space")
        got = self.finish(delivered=mock.Mock(return_value=work_finish.UNREADABLE))
        self.assert_refused("delivery_unknown", got, RunState.INTEGRATING)
        self.assertIn("no space", got.detail)
        got = self.finish(delivered=mock.Mock(return_value=work_finish.UNREADABLE))  # now an open claim
        self.assert_refused("delivery_unknown", got, RunState.INTEGRATING)
        self.assertEqual(["claimed"], [each["delivery"] for each in self.payloads() if "delivery" in each])

    def test_unknown_lookup_answer_keeps_the_claim(self):
        class Text(str):
            pass
        for answer in ("", "ABSENT ", Text(work_finish.ABSENT), False, 0, (), object(), Refusal("absent", "x"),
                       Delivered(None, "x"), Delivered(Text("0" * 40), "x")):
            with self.subTest(answer=repr(answer)[:40]):
                self.setUp()
                self.ready()
                self.outcome = Refusal("full", "no space")
                got = self.finish(delivered=mock.Mock(return_value=answer))
                self.assert_refused("delivery_unknown", got, RunState.INTEGRATING)
                self.assertIn("no space", got.detail)
                self.assertEqual(["claimed"], [each["delivery"] for each in self.payloads() if "delivery" in each])

    def test_refusal_with_a_receipt_of_another_commit_gives_the_claim_back(self):
        self.ready()
        self.outcome = Refusal("full", "no space")
        for other in (Delivered("0" * 40, "x"), work_finish.ABSENT, None):
            with self.subTest(other=other):
                got = self.finish(delivered=mock.Mock(return_value=other))
                self.assert_refused("not_delivered", got, RunState.INTEGRATING)

    def test_answer_of_the_accept_card_is_the_answer_taken_here(self):
        self.assertIs(accept_card.Answer, Answer)

    def test_answer_while_integrating_is_refused(self):
        for restarted in (False, True):
            with self.subTest(restarted=restarted):
                self.setUp()
                self.ready(MANUAL)
                self.outcome = Refusal("full", "no space")
                accept = self.answer(accepted=(2,))
                self.assert_refused("not_delivered", self.finish(answer=accept), RunState.INTEGRATING)
                if restarted:
                    self.interrupt()
                self.outcome = None
                state = self.state()
                for told in (self.answer(rejected=(2,)), self.answer(commit="0" * 40), self.answer(), accept):
                    self.assert_refused("already_accepted", self.finish(answer=told), state)
                self.assertEqual(1, len(self.deliveries))
                self.assertIs(RunState.DONE, self.finish().state)
                self.assertEqual(2, len(self.deliveries))

    def test_event_before_the_not_delivered_mark_does_not_keep_the_claim(self):
        for taken in (1, 5, 20):
            with self.subTest(taken=taken):
                self.setUp()
                self.ready(to=RunState.INTEGRATING)
                self.outcome = Refusal("full", "no space")
                real = self.memory.append_work_event
                left = [None] * taken

                def append(event, **given):
                    if left and "not_delivered" in event.payload_json:
                        left.pop()
                        real(WorkEvent("r", event.seq, EventKind.PROGRESS, event.at, None, "{}"))
                    return real(event, **given)
                with mock.patch.object(self.memory, "append_work_event", side_effect=append):
                    self.assert_refused("not_delivered", self.finish(), RunState.INTEGRATING)
                self.assertEqual([], left)
                self.outcome = None
                self.assertIs(RunState.DONE, self.finish().state)

    def test_store_that_refuses_the_not_delivered_mark_ends_the_call(self):
        self.ready(to=RunState.INTEGRATING)
        self.outcome = Refusal("full", "no space")
        real, tries = self.memory.append_work_event, []

        def append(event, **given):
            if "not_delivered" not in event.payload_json:
                return real(event, **given)
            tries.append(event.seq)
            raise (WorkLedgerError if len(tries) < 9 else OSError)("broken")  # OSError: no endless test
        with mock.patch.object(self.memory, "append_work_event", side_effect=append):
            self.assert_refused("unavailable", self.finish(), RunState.INTEGRATING)
        self.assertEqual(1, len(tries))
        self.outcome = None  # the claim stays, so nothing is delivered a second time
        self.assert_refused("delivery_unknown", self.finish(), RunState.INTEGRATING)
        self.assertEqual(1, len(self.deliveries))

    def test_part_that_is_not_callable_is_refused_before_the_claim(self):
        for part in ("clock", "approval", "deliver", "delivered", "notify"):
            with self.subTest(part=part):
                self.setUp()
                self.ready(to=RunState.INTEGRATING)
                before = self.payloads()
                self.assert_refused("input", self.finish(**{part: None}), RunState.INTEGRATING)
                self.assertEqual(before, self.payloads())
                self.assertIs(RunState.DONE, self.finish().state)
                self.assertEqual(1, len(self.deliveries))

    def test_result_of_this_acceptance_is_delivered(self):
        for held in (False, True):
            with self.subTest(held=held):
                self.setUp()
                self.ready(to=RunState.INTEGRATING)
                for state in (RunState.BUILDING, RunState.ACCEPTING):
                    self.core.advance_project_run("r", state, boot_id="new", at=NOW)
                self.core.advance_project_run("r", RunState.INTEGRATING, boot_id="new", at=NOW,
                                              extra={"result_commit": "b" * 40})
                if held:
                    for state in (RunState.PAUSED, RunState.INTEGRATING):
                        self.core.advance_project_run("r", state, boot_id="new", at=NOW)
                self.assertIs(RunState.DONE, self.finish().state)
                self.assertEqual([("r", "b" * 40)], self.deliveries)

    def test_delivery_that_raises_is_never_repeated(self):
        self.ready()
        self.outcome = OSError("gone")
        self.assert_refused("delivery_unknown", self.finish(), RunState.INTEGRATING)
        self.outcome = None
        self.assert_refused("delivery_unknown", self.finish(), RunState.INTEGRATING)
        self.assertEqual(1, len(self.deliveries))

    def test_delivery_without_a_receipt_for_the_result_is_not_done(self):
        for receipt in (True, Delivered("0" * 40, "x"), Delivered(self.commit, None)):
            with self.subTest(receipt=receipt):
                self.setUp()
                self.ready()
                self.outcome = receipt
                self.assert_refused("delivery_unknown", self.finish(), RunState.INTEGRATING)
                self.assert_refused("delivery_unknown", self.finish(delivered=lambda *_: receipt),
                                    RunState.INTEGRATING)
                self.assertEqual(1, len(self.deliveries))

    def before_the_claim(self, act):
        """Run act once between the read of the marks and the claim."""
        real = self.memory.append_work_event
        waiting = [act]

        def append(event, **given):
            if waiting and "claimed" in event.payload_json:
                waiting.pop()(event, given)
            return real(event, **given)
        return mock.patch.object(self.memory, "append_work_event", side_effect=append)

    def test_second_caller_before_the_claim_delivers_once(self):
        self.ready(to=RunState.INTEGRATING)
        inner = []
        with self.before_the_claim(lambda *_: inner.append(self.finish())):
            outer = self.finish()
        self.assertIs(RunState.DONE, inner[0].state)
        self.assertIsInstance(outer, Refusal)
        self.assertEqual(1, len(self.deliveries))

    def test_equal_claim_of_a_second_caller_is_refused(self):
        self.ready(to=RunState.INTEGRATING)
        real = self.memory.append_work_event
        with self.before_the_claim(lambda event, given: real(event, **given)):
            self.assert_refused("busy", self.finish(), RunState.INTEGRATING)
        self.assertEqual([], self.deliveries)

    def test_second_caller_during_the_delivery_delivers_once(self):
        self.ready()
        inner = []

        def deliver(run_id, commit, root):
            inner.append(self.finish())
            return self.deliver(run_id, commit, root)
        self.assertIs(RunState.DONE, self.finish(deliver=deliver).state)
        self.assertEqual("delivery_unknown", inner[0].code)
        self.assertEqual(1, len(self.deliveries))


class ProgressTests(FinishCase):
    def test_manual_example_waits_for_salih(self):
        self.ready(MANUAL)
        for _ in range(2):
            got = self.finish()
            self.assertIs(RunState.ACCEPTING, got.state)
            self.assertEqual([2], [item.number for item in got.waiting])
            self.assertEqual(self.commit, got.commit)
        self.assertEqual(["awaiting_acceptance"], self.points())
        self.assertEqual([], self.deliveries)
        self.assertIs(RunState.DONE, self.finish(answer=self.answer(accepted=(2,))).state)
        self.assertEqual(["awaiting_acceptance", "done"], self.points())

    def test_accepting_one_of_two_manual_examples_still_waits(self):
        self.ready(ProjectBrief(goal="g", acceptance_examples=(LOOK, LOOK)))
        got = self.finish(answer=self.answer(accepted=(2,)))
        self.assertEqual([1], [item.number for item in got.waiting])
        self.assertIs(RunState.ACCEPTING, self.state())

    def test_accepted_numbers_are_one_cumulative_answer(self):
        self.ready(ProjectBrief(goal="g", acceptance_examples=(LOOK, LOOK, LOOK)))
        for accepted, missing in (((2,), [1, 3]), ((3,), [1, 2]), ((), [1, 2, 3]), ((2, 3), [1])):
            with self.subTest(accepted=accepted):
                got = self.finish(answer=self.answer(accepted=accepted))
                self.assertIs(RunState.ACCEPTING, got.state)
                self.assertEqual(missing, [item.number for item in got.waiting])
        self.assertEqual([], self.deliveries)
        self.assertIs(RunState.DONE, self.finish(answer=self.answer(accepted=(1, 2, 3))).state)

    def test_accept_does_not_replace_a_failed_check(self):
        self.ready(MANUAL)
        self.checks.return_value = ran(1)
        self.assert_ended("failed: example 1", self.finish(answer=self.answer(accepted=(2,))))

    def test_all_passed_reaches_done(self):
        self.ready()
        self.assertEqual(Finished(RunState.DONE, commit=self.commit), self.finish())
        self.assertEqual(["accepting", "integrating", "done"],
                         [payload["to"] for payload in self.payloads() if "to" in payload][-3:])
        self.assertEqual([("r", self.commit)], self.deliveries)
        self.assertEqual(["done"], self.points())
        self.assertEqual(2, self.checks.call_count)
        for call in self.checks.call_args_list:
            self.assertEqual((60, 4096, False), (call.kwargs["timeout_s"], call.kwargs["output_cap"],
                                                 call.kwargs["jarvis_repo"]))
        self.assertEqual([], list(self.scratch.glob("jarvis-finish-*")))

    def test_interrupted_run_goes_on_where_it_was(self):
        for state, checks in ((RunState.ACCEPTING, 2), (RunState.INTEGRATING, 0)):
            with self.subTest(state=state):
                self.setUp()
                self.ready(to=state)
                self.interrupt()
                self.assertIs(RunState.DONE, self.finish().state)
                self.assertEqual(checks, self.checks.call_count)

    def test_lost_notice_does_not_hide_the_state(self):
        self.ready()
        got = self.finish(notify=mock.Mock(side_effect=OSError))
        self.assertIs(RunState.DONE, got.state)
        self.assertGreater(got.lost, 0)
        self.setUp()
        self.ready()
        self.assertEqual(0, self.finish().lost)


class HaltTests(FinishCase):
    """AC7CHILD1FIX: the caller can stop the step before the acceptance and before the delivery claim."""

    def claimed(self):
        return any("claim" in json.dumps(payload) for payload in self.payloads())

    def test_halt_is_told_how_long_each_check_can_take(self):
        self.ready()
        halt = mock.Mock(return_value=None)
        self.assertIs(RunState.DONE, self.finish(halt=halt).state)
        asked = [call.args[0] for call in halt.call_args_list]
        self.assertEqual([60, 0.0] * self.checks.call_count, asked[:2 * self.checks.call_count])
        self.assertEqual([0.0, 0.0], asked[2 * self.checks.call_count:])  # the acceptance and the claim

    def test_stop_during_a_check_records_nothing(self):
        for result in (ran(), ran(1)):  # a check that failed because of the stop is no verdict
            with self.subTest(result=result):
                self.setUp()
                self.ready()
                stop = []
                self.checks.side_effect = lambda *_a, **_k: stop.append(1) or result
                before = self.payloads()
                self.assert_refused("stopped", self.finish(halt=lambda _s: stop or None))
                self.assertEqual(before, self.payloads())
                self.assertEqual(1, self.checks.call_count)
                self.assertEqual([], self.deliveries)

    def test_stop_at_every_question_never_delivers(self):
        self.ready()
        halt = mock.Mock(return_value=None)
        self.finish(halt=halt)
        for last in range(halt.call_count):
            with self.subTest(question=last):
                self.setUp()
                self.ready()
                got = self.finish(halt=mock.Mock(side_effect=[None] * last + ["interrupted"]))
                state = RunState.INTEGRATING if last == halt.call_count - 1 else RunState.ACCEPTING
                self.assert_refused("stopped", got, state)
                self.assertEqual([], self.deliveries)
                self.assertFalse(self.claimed())
                self.assertIs(RunState.DONE, self.finish(halt=lambda _s: None).state)  # the next child goes on
                self.assertEqual(1, len(self.deliveries))

    def test_stop_after_the_claim_does_not_stop_the_delivery(self):
        self.ready(to=RunState.INTEGRATING)
        stop = []

        def deliver(*args):
            stop.append(1)
            return self.deliver(*args)
        halt = mock.Mock(side_effect=lambda _s: stop or None)
        self.assertIs(RunState.DONE, self.finish(halt=halt, deliver=deliver).state)
        self.assertEqual(1, halt.call_count)

    def test_stop_before_the_waiting_notice_stores_nothing(self):
        self.ready(MANUAL)
        before = self.payloads()
        halt = mock.Mock(side_effect=[None, None, "interrupted"])
        self.assert_refused("stopped", self.finish(halt=halt))
        self.assertEqual(before, self.payloads())
        self.assertIs(RunState.ACCEPTING, self.finish().state)  # the next child tells it
        self.assertEqual(["awaiting_acceptance"], self.points())

    def test_stop_before_a_failed_run_record_stores_nothing(self):
        late = {"approval": lambda *_: "expired"}
        ways = {  # the questions before the last one; what makes the run end
            "rejected": (MANUAL, RunState.ACCEPTING, 0, lambda: {"answer": self.answer(rejected=(2,))}),
            "approval": (BRIEF, RunState.ACCEPTING, 0, lambda: late),
            "approval of an accepted result": (BRIEF, RunState.INTEGRATING, 0, lambda: late),
            "approval after the checks": (BRIEF, RunState.ACCEPTING, 4, lambda: {
                "approval": mock.Mock(side_effect=[None, "expired"])}),
            "failed check": (BRIEF, RunState.ACCEPTING, 2, lambda: {}),
        }
        for name, (brief, state, asked, changes) in ways.items():
            with self.subTest(name=name):
                self.setUp()
                self.ready(brief, to=state)
                if name == "failed check":
                    self.checks.return_value = ran(1)
                before = self.payloads()
                halt = mock.Mock(side_effect=[None] * asked + ["interrupted"])
                self.assert_refused("stopped", self.finish(halt=halt, **changes()), state)
                self.assertEqual(before, self.payloads())

    def test_stop_during_a_check_that_could_not_run_is_a_stop(self):
        self.ready()
        stop = []

        def refuse(*_a, **_k):
            stop.append(1)
            raise work_finish.CheckRefused("no_sandbox", "x")
        self.checks.side_effect = refuse
        self.assert_refused("stopped", self.finish(halt=lambda _s: stop or None))
        self.assert_refused("check_not_run", self.finish(halt=lambda _s: None))

    def test_halt_that_is_not_callable_is_refused(self):
        self.ready()
        for bad in (False, 0, "", "halt", (), {}):
            with self.subTest(bad=bad):
                self.assert_refused("input", self.finish(halt=bad))
        self.checks.assert_not_called()

    def test_clock_behind_the_ledger_does_not_stop_the_run(self):
        self.ready()
        self.now = NOW - HOUR
        self.assertIs(RunState.DONE, self.finish().state)


class RealResultTests(FinishCase):
    """The real check runs on the real export of the run branch."""

    def fake_checks(self):
        return None

    def test_result_that_passes_without_git_reaches_done(self):
        self.ready()
        self.assertEqual(Finished(RunState.DONE, commit=self.commit), self.finish())

    def test_result_that_fails_is_stopped(self):
        self.ready(plan=self.plan(("contract-1", "contract-2"), ("good", "bad")))
        self.assert_ended("failed: example 2 'the list shows every expense' (exit code 1)", self.finish())


del FinishCase  # a base only: the loader must not collect it


if __name__ == "__main__":
    unittest.main()
