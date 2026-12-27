"""PM12: the approval gate between a validated plan and building."""

import dataclasses
import json
import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from jarvis.contracts import WorkApproval
from jarvis.core import _BINDING_KEYS, AgentCore, ResumeRefused
from jarvis.memory import SQLiteMemoryStore
from jarvis.registry import ToolRegistry
from jarvis.work_controls import Budget, Usage
from jarvis.work_ledger import EventKind, RunSize, RunState, WorkLedgerError, WorkRun, advance_run
from jarvis.work_plan import Plan, PlanSlice
from tests import test_work_planner as planner_tests
from tests.test_work_resume import GRANTED, LEASE, T0, WorkResumeTests

DAY = timedelta(days=1)


class ApprovalGateTests(unittest.TestCase):
    setUp = WorkResumeTests.setUp

    def awaiting(self, run_id="r1", boot_id="old"):
        self.core.create_project_run(
            run_id, self.plan, project_root=self.root, jarvis_repo=False,
            size=RunSize.LARGE, boot_id=boot_id, at=T0,
        )
        return self.core.advance_project_run(run_id, RunState.AWAITING_APPROVAL, boot_id=boot_id, at=T0)

    def approve(self, run_id="r1", plan_hash=None, **overrides):
        kwargs = dict(approver="operator", boot_id="old", at=T0 + timedelta(minutes=1), expires_at=T0 + DAY)
        kwargs.update(overrides)
        return self.core.approve_project_plan(run_id, plan_hash or self.plan.plan_hash, **kwargs)

    def resume(self, core=None, **overrides):
        kwargs = dict(boot_id="new", now=T0 + timedelta(minutes=5), granted_targets=GRANTED,
                      lease=LEASE, usage=Usage(), large_budget=Budget(10, 7200, 50))
        kwargs.update(overrides)
        return (core or self.core).resume_project_run("r1", **kwargs)

    def other_plan(self):
        return dataclasses.replace(
            self.plan, goal="fix a differently",
            slices=(PlanSlice("s1", "fix a differently", ("src/a.py",), ("c1",)),),
        )

    def payloads(self, run_id="r1"):
        return [json.loads(e.payload_json) for e in self.memory.work_events(run_id)]

    def rebind(self, to, plan, plan_hash=None, at=T0):
        """A store-level binding row, as only the planner writes one."""
        run = self.memory.latest_work_run("r1")
        kind = EventKind.INTERRUPTED if to is RunState.INTERRUPTED else EventKind.RUN_STATE
        self.memory.append_work_run(advance_run(run, to, at=at), event_kind=kind, event_payload={
            "from": run.state.value, "to": to.value, "boot_id": "old", "plan": plan.to_dict(),
            "plan_hash": plan_hash or plan.plan_hash, "project_root": self.root, "jarvis_repo": False,
        }, prior=run)

    def test_large_needs_an_operator_approval(self):
        self.awaiting()
        with self.assertRaisesRegex(WorkLedgerError, "approval refused: no approval"):
            self.core.advance_project_run("r1", RunState.BUILDING, boot_id="old", at=T0)
        self.assertIs(self.memory.latest_work_run("r1").state, RunState.AWAITING_APPROVAL)
        self.assertIs(self.approve().state, RunState.BUILDING)
        record = self.payloads()[-1]["approval"]
        self.assertEqual(record, {
            "run_id": "r1", "plan_hash": self.plan.plan_hash, "approver": "operator",
            "approved_at": int((T0 + timedelta(minutes=1)).timestamp()), "expires_at": int((T0 + DAY).timestamp()),
        })

    def test_neg_a_bad_brief_hash_makes_no_run(self):
        class Text(str):
            pass
        good = "a1" * 32
        for bad in ("", good[:-1], good + "0", good + "\n", good.upper(), "g" * 64, "\u0661" * 64,
                    Text(good), good.encode(), 1, True, [good]):
            with self.subTest(bad=repr(bad)[:80]):
                with self.assertRaisesRegex(WorkLedgerError, "brief_hash"):
                    self.core.create_project_run(
                        "r1", self.plan, project_root=self.root, jarvis_repo=False,
                        size=RunSize.LARGE, boot_id="old", at=T0, brief_hash=bad)
                self.assertIsNone(self.memory.latest_work_run("r1"))
                self.assertEqual([], list(self.memory.work_events("r1")))

    def test_the_brief_hash_is_the_only_new_field_of_the_event(self):
        text = {}
        for run_id, extra in (("r1", {}), ("r2", {"brief_hash": None}), ("r3", {"brief_hash": "a1" * 32})):
            self.core.create_project_run(run_id, self.plan, project_root=self.root, jarvis_repo=False,
                                         size=RunSize.LARGE, boot_id="old", at=T0, **extra)
            (event,) = self.memory.work_events(run_id)
            text[run_id] = event.payload_json
        old = {"to": "planning", "boot_id": "old", "plan": self.plan.to_dict(), "plan_hash": self.plan.plan_hash,
               "project_root": self.root, "jarvis_repo": False, "size": "large"}
        self.assertEqual(old, json.loads(text["r1"]))
        self.assertEqual(text["r1"], text["r2"])
        self.assertEqual({**old, "brief_hash": "a1" * 32}, json.loads(text["r3"]))

    def test_small_without_a_readback_cannot_build(self):
        self.core.create_project_run(
            "r1", self.plan, project_root=self.root, jarvis_repo=False,
            size=RunSize.SMALL, boot_id="old", at=T0,
        )
        with self.assertRaisesRegex(WorkLedgerError, "no approval"):
            self.core.advance_project_run("r1", RunState.BUILDING, boot_id="old", at=T0)
        with self.assertRaisesRegex(WorkLedgerError, "awaiting approval"):
            self.approve()
        self.assertIs(self.memory.latest_work_run("r1").state, RunState.PLANNING)

    def test_hash_mismatch_is_refused_and_stays_awaiting(self):
        self.awaiting()
        events = self.memory.work_events("r1")
        for wrong in ("0" * 64, self.other_plan().plan_hash):
            with self.assertRaisesRegex(WorkLedgerError, "another run or plan"):
                self.approve(plan_hash=wrong)
        self.assertIs(self.memory.latest_work_run("r1").state, RunState.AWAITING_APPROVAL)
        self.assertEqual(self.memory.work_events("r1"), events)

    def test_replanned_run_needs_an_approval_of_the_new_plan(self):
        self.awaiting()
        other = self.other_plan()
        # The planner rebinds a replan by appending the bound plan itself.
        self.rebind(RunState.PLANNING, other)
        self.core.advance_project_run("r1", RunState.AWAITING_APPROVAL, boot_id="old", at=T0)
        with self.assertRaisesRegex(WorkLedgerError, "another run or plan"):
            self.approve()
        self.assertIs(self.approve(plan_hash=other.plan_hash).state, RunState.BUILDING)
        # Resume revalidates and leases the plan that was approved, not the first one.
        self.assertEqual(self.core._project_run_payloads("r1")[0]["plan_hash"], other.plan_hash)

    def test_model_or_unknown_approver_is_refused(self):
        self.awaiting()
        for approver in ("model", "assistant", "readback", "", "Operator"):
            with self.subTest(approver=approver):
                with self.assertRaisesRegex(WorkLedgerError, "approver not allowed"):
                    self.approve(approver=approver)
                with self.assertRaisesRegex(WorkLedgerError, "approver not allowed"):
                    self.core.reject_project_plan("r1", approver=approver, boot_id="old", at=T0)
        forged = {"run_id": "r1", "plan_hash": self.plan.plan_hash, "approver": "operator",
                  "approved_at": 0, "expires_at": 4102444800}
        with self.assertRaisesRegex(WorkLedgerError, "recorded only by the planner or approve_project_plan"):
            self.core.advance_project_run("r1", RunState.PAUSED, boot_id="old", at=T0, extra={"approval": forged})
        self.assertIs(self.memory.latest_work_run("r1").state, RunState.AWAITING_APPROVAL)

    def test_an_approval_of_another_run_does_not_unlock(self):
        self.awaiting("r1")
        self.awaiting("r2")
        self.approve("r2")
        with self.assertRaisesRegex(WorkLedgerError, "no approval"):
            self.core.advance_project_run("r1", RunState.BUILDING, boot_id="old", at=T0 + timedelta(minutes=2))

    def test_forged_records_in_the_log_are_refused(self):
        hash_ = self.plan.plan_hash
        good = {"run_id": "r1", "plan_hash": hash_, "approver": "operator",
                "approved_at": int(T0.timestamp()), "expires_at": int((T0 + DAY).timestamp())}
        cases = {
            "another run or plan": [{**good, "run_id": "r2"}, {**good, "plan_hash": "0" * 64}],
            "approver not allowed": [{**good, "approver": "model"}],
            "read-back does not bind": [{**good, "approver": "readback", "brief_hash": "b"}],
            "malformed approval": [{**good, "approved_at": True}, {**good, "expires_at": good["approved_at"]}],
            "expired or not yet valid": [{**good, "approved_at": int((T0 + DAY).timestamp()),
                                          "expires_at": int((T0 + 2 * DAY).timestamp())}],
        }
        n = 0
        for reason, records in cases.items():
            for record in records:
                n += 1
                run_id = f"f{n}"
                with self.subTest(reason=reason, record=record):
                    run = self.awaiting(run_id)
                    down = advance_run(run, RunState.INTERRUPTED, at=T0)
                    self.memory.append_work_run(down, event_kind=EventKind.RUN_STATE, event_payload={
                        "from": "awaiting_approval", "to": "interrupted", "approval": {**record, "run_id": (
                            record["run_id"] if record["run_id"] != "r1" else run_id)},
                    }, prior=run)
                    self.core.advance_project_run(run_id, RunState.AWAITING_APPROVAL, boot_id="new", at=T0)
                    with self.assertRaisesRegex(WorkLedgerError, reason):
                        self.core.advance_project_run(run_id, RunState.BUILDING, boot_id="new", at=T0)

    def test_expiry_is_honoured(self):
        self.awaiting()
        with self.assertRaisesRegex(WorkLedgerError, "malformed approval"):
            self.approve(expires_at=T0)
        self.assertIs(self.approve(expires_at=T0 + timedelta(minutes=3)).state, RunState.BUILDING)
        self.assertEqual(self.core.recover_project_runs("new", now=T0 + timedelta(minutes=4)), ["r1"])
        refused = self.resume()
        self.assertIsInstance(refused, ResumeRefused)
        self.assertEqual((refused.code, refused.detail), ("approval", "the approval is expired or not yet valid"))
        self.assertIs(self.memory.latest_work_run("r1").state, RunState.INTERRUPTED)

    def test_plan_change_after_approval_is_refused(self):
        # A valid Q with its matching hash passes revalidation and reaches the
        # gate, which holds P's approval; a mismatched hash stops earlier.
        for matching, refusal in ((True, ("approval", "the approval is for another run or plan")),
                                  (False, ("plan", "the plan no longer matches its bound hash"))):
            with self.subTest(refusal=refusal):
                self.setUp()
                self.awaiting()
                self.approve()
                other = self.other_plan()
                plan_hash = other.plan_hash if matching else self.plan.plan_hash
                self.rebind(RunState.INTERRUPTED, other, plan_hash, at=T0 + timedelta(minutes=2))
                refused = self.resume()
                self.assertIsInstance(refused, ResumeRefused)
                self.assertEqual((refused.code, refused.detail), refusal)
                self.assertIs(self.memory.latest_work_run("r1").state, RunState.INTERRUPTED)

    def test_extra_cannot_rebind_a_building_transition(self):
        # CDXINT113 F1: a valid Q + matching hash after P was approved.
        self.awaiting()
        self.approve()
        self.core.advance_project_run("r1", RunState.ACCEPTING, boot_id="old", at=T0 + timedelta(minutes=2))
        other = self.other_plan()
        events = self.memory.work_events("r1")
        with self.assertRaisesRegex(WorkLedgerError, "recorded only by the planner or approve_project_plan"):
            self.core.advance_project_run("r1", RunState.BUILDING, boot_id="old", at=T0 + timedelta(minutes=3),
                                          extra={"plan": other.to_dict(), "plan_hash": other.plan_hash})
        self.assertIs(self.memory.latest_work_run("r1").state, RunState.ACCEPTING)
        self.assertEqual(self.memory.work_events("r1"), events)
        self.assertIs(self.core.advance_project_run(
            "r1", RunState.BUILDING, boot_id="old", at=T0 + timedelta(minutes=3), extra={"resumed": False},
        ).state, RunState.BUILDING)

    def test_no_transition_takes_a_binding_key_in_extra(self):
        class Key(str):
            pass

        other = self.other_plan()
        values = {"plan": other.to_dict(), "plan_hash": other.plan_hash, "brief_hash": "b",
                  "approval": {"approver": "operator"}, "project_root": self.root, "jarvis_repo": True,
                  "size": "small", "size_reasons": [], "facts": {}}
        self.assertEqual(set(values), _BINDING_KEYS)
        keys = [*values, Key("plan"), Key("resumed"), 1, ("plan",)]
        self.awaiting()
        events = self.memory.work_events("r1")
        for to in (RunState.BUILDING, RunState.PLANNING, RunState.PAUSED, RunState.INTERRUPTED, RunState.CANCELLED):
            for key in keys:
                with self.subTest(to=to, key=key):
                    with self.assertRaisesRegex(WorkLedgerError, "recorded only by the planner"):
                        self.core.advance_project_run("r1", to, boot_id="old", at=T0,
                                                      extra={key: values.get(key, other.plan_hash)})
                    self.assertEqual(self.memory.work_events("r1"), events)
        self.assertIs(self.memory.latest_work_run("r1").state, RunState.AWAITING_APPROVAL)

    def test_gate_judges_the_binding_the_event_will_record(self):
        self.awaiting()
        self.approve()
        run = self.memory.latest_work_run("r1")
        at = T0 + timedelta(minutes=2)
        other = self.other_plan()
        self.assertIsNone(self.core._approval_gate(run, at))
        self.assertIsNone(self.core._approval_gate(run, at, pending={"resumed": True}))
        self.assertEqual(self.core._approval_gate(run, at, pending={"plan": other.to_dict(), "plan_hash": other.plan_hash}),
                         "the approval is for another run or plan")

    def test_reject_ends_cancelled(self):
        self.awaiting()
        run = self.core.reject_project_plan("r1", approver="operator", boot_id="old", at=T0, reason="no")
        self.assertIs(run.state, RunState.CANCELLED)
        payload = self.payloads()[-1]
        self.assertEqual((payload["rejected"], payload["approver"], payload["reason"]), (True, "operator", "no"))
        with self.assertRaisesRegex(WorkLedgerError, "awaiting approval"):
            self.approve()
        with self.assertRaisesRegex(WorkLedgerError, "awaiting approval"):
            self.core.reject_project_plan("r1", approver="operator", boot_id="old", at=T0)
        with self.assertRaises(WorkLedgerError):
            self.core.advance_project_run("r1", RunState.BUILDING, boot_id="old", at=T0)

    def test_restart_keeps_approvals_and_interrupted_rules(self):
        self.awaiting()
        self.approve()
        core = AgentCore(ToolRegistry(), SQLiteMemoryStore(Path(self.root) / "x.db"))
        self.assertEqual(core.recover_project_runs("new", now=T0 + timedelta(minutes=2)), ["r1"])
        self.assertIs(self.memory.latest_work_run("r1").state, RunState.INTERRUPTED)
        self.assertIs(self.resume(core).state, RunState.BUILDING)

    def test_restart_while_awaiting_resumes_to_awaiting(self):
        self.awaiting()
        self.assertEqual(self.core.recover_project_runs("new", now=T0 + timedelta(minutes=2)), ["r1"])
        with self.assertRaisesRegex(WorkLedgerError, "awaiting approval"):
            self.approve(boot_id="new", at=T0 + timedelta(minutes=3))
        self.assertIs(self.resume().state, RunState.AWAITING_APPROVAL)
        self.assertIs(self.approve(boot_id="new", at=T0 + timedelta(minutes=6)).state, RunState.BUILDING)


class WorkApprovalRecordTests(unittest.TestCase):
    def setUp(self):
        WorkResumeTests.setUp(self)
        self.envelope = self.plan.grant_envelope()

    def make(self, **changes):
        fields = dict(plan_hash=self.plan.plan_hash, envelope=self.envelope, approver="operator",
                      approved_at=100, expires_at=200)
        fields.update(changes)
        return WorkApproval(**fields)

    def test_record_binds_exactly_its_plan(self):
        approval = self.make()
        self.assertIs(approval.envelope.plan, self.plan)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            approval.plan_hash = "x"
        other = dataclasses.replace(self.plan, goal="other")
        for changes in ({"plan_hash": other.plan_hash}, {"plan_hash": None},
                        {"envelope": other.grant_envelope()}, {"envelope": self.envelope.to_dict()},
                        {"approver": ""}, {"approver": None}, {"approved_at": True},
                        {"expires_at": 200.0}, {"expires_at": 100}, {"expires_at": 99}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.make(**changes)

    def test_valid_window_and_plan_expiry(self):
        approval = self.make()
        self.assertEqual([approval.valid_at(t) for t in (99, 100, 199, 200)], [False, True, True, False])
        capped = self.make(expires_at=self.plan.expires_at + 10)
        self.assertTrue(capped.valid_at(self.plan.expires_at - 1))
        self.assertFalse(capped.valid_at(self.plan.expires_at))


class ChatApprovalTests(unittest.TestCase):
    setUp = planner_tests.PlannerTests.setUp
    plan = planner_tests.PlannerTests.plan
    say = planner_tests.PlannerTests.say
    confirm = planner_tests.PlannerTests.confirm
    last_payload = planner_tests.PlannerTests.last_payload

    def test_small_is_bound_to_the_confirmed_readback(self):
        run_id, _ = self.confirm(planner_tests.FakePlanner(self.plan()))
        self.assertIs(self.memory.latest_work_run(run_id).state, RunState.BUILDING)
        payload = self.last_payload(run_id)
        approval = payload["approval"]
        self.assertEqual((approval["run_id"], approval["plan_hash"], approval["approver"], approval["brief_hash"]),
                         (run_id, Plan.from_json(self.plan()).plan_hash, "readback", payload["brief_hash"]))
        self.assertEqual(approval["expires_at"], min(Plan.from_json(self.plan()).expires_at,
                                                     approval["approved_at"] + 86_400))

    def test_readback_expiry_is_core_capped_and_an_expired_plan_waits(self):
        far = json.dumps({**json.loads(self.plan()), "expires_at": 4102444800})
        run_id, _ = self.confirm(planner_tests.FakePlanner(far))
        approval = self.last_payload(run_id)["approval"]
        self.assertEqual(approval["expires_at"], approval["approved_at"] + 86_400)
        self.setUp()
        stale = json.dumps({**json.loads(self.plan()), "expires_at": 1})
        run_id, _ = self.confirm(planner_tests.FakePlanner(stale))
        self.assertIs(self.memory.latest_work_run(run_id).state, RunState.NEEDS_INPUT)
        payload = self.last_payload(run_id)
        self.assertNotIn("approval", payload)
        # expires_at before approved_at fails the record's own validation.
        self.assertEqual(payload["refusals"], [{"code": "approval", "detail": "malformed approval"}])

    def test_large_waits_for_approval_and_notifies(self):
        large = json.dumps({**json.loads(self.plan()), "connector_classes": ["local"]})
        run_id, reply = self.confirm(planner_tests.FakePlanner(large))
        self.assertEqual(reply, "Plan hazır (büyük); onayınız bekleniyor.")
        self.assertNotIn("approval", self.last_payload(run_id))
        points = [json.loads(e.payload_json).get("point") for e in self.memory.work_events(run_id)]
        self.assertIn("plan_ready", points)
        self.assertIn("approval_required", points)
        with self.assertRaisesRegex(WorkLedgerError, "no approval"):
            self.core.advance_project_run(run_id, RunState.BUILDING, boot_id="boot-1", at=T0 + timedelta(hours=1))
        run = self.core.approve_project_plan(
            run_id, Plan.from_json(large).plan_hash, approver="operator", boot_id="boot-1",
            at=T0 + timedelta(hours=1), expires_at=T0 + timedelta(hours=2),
        )
        self.assertIs(run.state, RunState.BUILDING)


class LargeApprovalBriefTests(unittest.TestCase):
    """AC7CORE1: a large approval binds the brief the planner recorded."""

    setUp = planner_tests.PlannerTests.setUp
    plan = planner_tests.PlannerTests.plan
    say = planner_tests.PlannerTests.say
    confirm = planner_tests.PlannerTests.confirm
    last_payload = planner_tests.PlannerTests.last_payload
    START, END = T0 + timedelta(hours=1), T0 + timedelta(hours=2)
    NO_BRIEF = "the approval does not bind this brief"

    def large(self):
        """A run the real planner path left waiting; returns its binding too."""
        text = json.dumps({**json.loads(self.plan()), "connector_classes": ["local"]})
        run_id, _ = self.confirm(planner_tests.FakePlanner(text))
        self.assertIs(self.memory.latest_work_run(run_id).state, RunState.AWAITING_APPROVAL)
        bound = self.last_payload(run_id)
        self.assertTrue(bound["brief_hash"])
        return run_id, bound

    def approve(self, run_id, bound):
        return self.core.approve_project_plan(
            run_id, bound["plan_hash"], approver="operator", boot_id="boot-1", at=self.START, expires_at=self.END)

    def record(self, run_id, bound, **changes):
        """An operator record as it was written before this slice."""
        return {"run_id": run_id, "plan_hash": bound["plan_hash"], "approver": "operator",
                "approved_at": int(self.START.timestamp()), "expires_at": int(self.END.timestamp()), **changes}

    def log(self, run_id, **payload):
        """Store-level rows, past the public API; the run waits again after them."""
        run = self.memory.latest_work_run(run_id)
        down = advance_run(run, RunState.INTERRUPTED, at=self.START)
        self.memory.append_work_run(down, event_kind=EventKind.INTERRUPTED, event_payload=payload, prior=run)
        self.core.advance_project_run(run_id, RunState.AWAITING_APPROVAL, boot_id="boot-1", at=self.START)

    def assertRefused(self, run_id, reason):
        self.assertEqual(self.core.project_approval_refusal(run_id, at=self.START), reason)
        with self.assertRaisesRegex(WorkLedgerError, f"approval refused: {reason}"):
            self.core.advance_project_run(run_id, RunState.BUILDING, boot_id="boot-1", at=self.START)
        self.assertIs(self.memory.latest_work_run(run_id).state, RunState.AWAITING_APPROVAL)

    def test_large_approval_without_brief_hash_is_refused(self):
        run_id, bound = self.large()
        self.log(run_id, approval=self.record(run_id, bound))
        self.assertRefused(run_id, self.NO_BRIEF)
        # The operator gives it again.
        self.assertIs(self.approve(run_id, bound).state, RunState.BUILDING)
        self.assertIsNone(self.core.project_approval_refusal(run_id, at=self.START))

    def test_large_approval_for_another_brief_is_refused(self):
        run_id, bound = self.large()
        self.log(run_id, approval=self.record(run_id, bound, brief_hash="0" * 64))
        self.assertRefused(run_id, self.NO_BRIEF)

    def test_same_plan_bound_to_a_new_brief_needs_a_new_approval(self):
        run_id, bound = self.large()
        self.approve(run_id, bound)
        run = self.memory.latest_work_run(run_id)
        self.memory.append_work_run(
            advance_run(run, RunState.INTERRUPTED, at=self.START), event_kind=EventKind.INTERRUPTED,
            event_payload={**{key: bound[key] for key in ("plan", "plan_hash")}, "brief_hash": "0" * 64}, prior=run)
        self.assertEqual(self.core.project_approval_refusal(run_id, at=self.START), self.NO_BRIEF)

    def test_an_unusable_brief_never_matches_itself(self):
        run_id, bound = self.large()
        plan = {key: bound[key] for key in ("plan", "plan_hash")}
        for brief in ("", None, 5, True, ["a"]):
            with self.subTest(brief=brief):
                self.log(run_id, **plan, brief_hash=brief, approval=self.record(run_id, bound, brief_hash=brief))
                self.assertRefused(run_id, self.NO_BRIEF)
                with self.assertRaisesRegex(WorkLedgerError, self.NO_BRIEF):
                    self.approve(run_id, bound)

    def test_a_brief_in_the_record_only_is_refused(self):
        run_id, bound = self.large()
        plan = {key: bound[key] for key in ("plan", "plan_hash")}
        for brief in (bound["brief_hash"], None):
            with self.subTest(brief=brief):
                self.log(run_id, **plan, approval=self.record(run_id, bound, brief_hash=brief))
                self.assertRefused(run_id, self.NO_BRIEF)

    def test_an_approver_that_is_not_text_is_refused(self):
        run_id, bound = self.large()
        for approver in (["operator"], {"operator": 1}, None):
            with self.subTest(approver=approver):
                self.log(run_id, approval=self.record(
                    run_id, bound, approver=approver, brief_hash=bound["brief_hash"]))
                self.assertRefused(run_id, "approver not allowed")

    READBACK = "the read-back does not bind this plan"

    def test_a_readback_record_cannot_approve_a_large_run(self):
        run_id, bound = self.large()
        self.log(run_id, approval=self.record(run_id, bound, approver="readback", brief_hash=bound["brief_hash"]))
        self.assertRefused(run_id, self.READBACK)

    def test_a_readback_record_for_another_brief_is_refused(self):
        small, _ = self.confirm(planner_tests.FakePlanner(self.plan()))
        record = self.last_payload(small)["approval"]
        at = datetime.fromtimestamp(record["approved_at"], timezone.utc)
        self.assertIsNone(self.core.project_approval_refusal(small, at=at))
        run = self.memory.latest_work_run(small)
        self.memory.append_work_run(
            advance_run(run, RunState.INTERRUPTED, at=at), event_kind=EventKind.INTERRUPTED,
            event_payload={"approval": {**record, "brief_hash": "0" * 64}}, prior=run)
        self.assertEqual(self.core.project_approval_refusal(small, at=at), self.READBACK)

    def test_a_run_without_a_plan_binding_is_refused(self):
        run = WorkRun(run_id="bare", state=RunState.AWAITING_APPROVAL, created_at=T0, updated_at=T0, size=RunSize.LARGE)
        self.memory.append_work_run(run, event_kind=EventKind.RUN_STATE, event_payload={"boot_id": "boot-1"}, prior=None)
        with self.assertRaisesRegex(WorkLedgerError, "approval refused: no plan"):
            self.approve("bare", {"plan_hash": "0" * 64})
        self.assertEqual(self.core.project_approval_refusal("bare", at=self.START), "no plan")

    def test_public_check_reports_expiry(self):
        run_id, bound = self.large()
        self.assertEqual(self.core.project_approval_refusal(run_id, at=self.START), "no approval")
        self.approve(run_id, bound)
        lapsed = "the approval is expired or not yet valid"
        second = timedelta(seconds=1)
        for at, reason in ((self.START - second, lapsed), (self.START, None),
                           (self.END - second, None), (self.END, lapsed)):
            with self.subTest(at=at):
                self.assertEqual(self.core.project_approval_refusal(run_id, at=at), reason)

    def test_public_check_refuses_bad_input(self):
        run_id, bound = self.large()
        self.approve(run_id, bound)
        for bad in (["r"], None, 5, b"r", "", "missing"):
            with self.subTest(run_id=bad):
                self.assertEqual(self.core.project_approval_refusal(bad, at=self.START), "unknown project run")
        for bad in (None, 5, "2026-01-01", self.START.replace(tzinfo=None)):
            with self.subTest(at=bad):
                self.assertEqual(self.core.project_approval_refusal(run_id, at=bad),
                                 "the check time is not an aware datetime")

    def test_public_check_refuses_an_unreadable_record(self):
        run_id, bound = self.large()
        self.approve(run_id, bound)
        unreadable = "the run record is unreadable"
        self.assertEqual(self.core.project_approval_refusal("\ud800", at=self.START), unreadable)
        for payload in ("{", "5", "null"):  # not JSON, then not an object
            with self.subTest(payload=payload):
                with sqlite3.connect(self.db) as connection:
                    connection.execute("UPDATE work_event SET payload_json = ? WHERE run_id = ?", (payload, run_id))
                connection.close()
                self.assertEqual(self.core.project_approval_refusal(run_id, at=self.START), unreadable)

    def test_public_check_writes_nothing(self):
        run_id, bound = self.large()
        self.approve(run_id, bound)
        before = self.memory.latest_work_run(run_id), self.memory.work_events(run_id)
        for at in (self.START, self.END):
            self.core.project_approval_refusal(run_id, at=at)
        self.assertEqual((self.memory.latest_work_run(run_id), self.memory.work_events(run_id)), before)

    def test_large_approval_with_matching_brief_passes(self):
        run_id, bound = self.large()
        self.assertIs(self.approve(run_id, bound).state, RunState.BUILDING)
        self.assertEqual(self.last_payload(run_id)["approval"],
                         self.record(run_id, bound, brief_hash=bound["brief_hash"]))
        self.assertIsNone(self.core.project_approval_refusal(run_id, at=self.START))


if __name__ == "__main__":
    unittest.main()
