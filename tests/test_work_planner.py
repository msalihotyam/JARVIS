"""PM11: the planner call after a confirmed read-back, driven by fake models."""

import json
import os
import subprocess
import tempfile
import unittest
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from unittest import mock

from jarvis import app_home, clarify, work_live_ports, work_planner, work_proc
from jarvis.core import AgentCore, ResumeRefused
from jarvis.memory import SQLiteMemoryStore
from jarvis.registry import ToolRegistry
from jarvis.work_controls import Usage
from jarvis.work_ledger import EventKind, RunSize, RunState, WorkLedgerError
from jarvis.work_plan import Plan
from tests.test_work_clarify_dialog import CONV, IDEA, REST, ROUND1, T0, FakeModel, round2
from tests.test_work_plan import example


class FakePlanner:
    """Scripted plan replies; records every context."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    def __call__(self, context):
        self.calls.append(context)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def covering(*check_ids):
    """The checks and slices of example(), with the slice's one check copied under each id."""
    base = example()
    return {"checks": [{**base["checks"][0], "check_id": name} for name in check_ids],
            "slices": [{**base["slices"][0], "check_ids": list(check_ids)}]}


NOT_PLAIN = (
    # the reported four: Windows drops the drive that os.path.abspath keeps
    "\\\\.\\C:\\..\\UNC\\host\\share\\b.json", "//./C:/../UNC/host/share/b.json", "\\\\.\\C:\\..\\Z:\\b.json",
    "\\\\.\\C:\\..\\GLOBALROOT\\Device\\Mup\\host\\s\\b.json",
    # the same class under other names
    "\\\\?\\C:\\..\\UNC\\host\\share\\b.json", "\\??\\C:\\..\\UNC\\host\\share\\b.json", "\\\\.\\C:\\b.json",
    "\\\\?\\C:\\b.json", "\\\\.\\UNC\\host\\share\\b.json", "\\\\host\\share\\b.json", "/\\host/share/b.json",
    "\\\\.\\pipe\\b.json", "\\\\?\\GLOBALROOT\\Device\\Mup\\host\\s\\b.json", "C:\\x\\..\\b.json", "C:\\..\\b.json",
    # a stream, a second drive, a part Windows would shorten, no drive letter
    "C:\\x\\b.json:s.json", "C:\\x\\C:\\b.json", "C:\\x.\\b.json", "C:\\x \\b.json", "C:\\.\\b.json", "1:\\b.json",
    "\u00c7:\\b.json", "C:\\x\\b?.json", "C:\\x\\b\n.json")


def generated_forms():
    """Every prefix form times ".." in each place times both slashes (and the two mixed); sorted, no twins."""
    prefixes = ("", "\\", "\\\\", "\\\\?\\", "\\\\.\\", "\\??\\", "\\\\?\\UNC\\", "\\\\.\\UNC\\",
                "\\\\?\\GLOBALROOT\\Device\\Mup\\", "\\\\.\\GLOBALROOT\\Device\\Mup\\")
    bodies = (("C:", "x", "b.json"), ("Z:", "x", "b.json"), ("host", "share", "b.json"),
              ("C:", "UNC", "host", "share", "b.json"))
    forms = set()
    for prefix in prefixes:
        for body in bodies:
            for place in range(len(body)):
                text = prefix + "\\".join((*body[:place], "..", *body[place:]))
                head = len(prefix) or 1
                forms |= {text, text.replace("\\", "/"), text[:head] + text[head:].replace("\\", "/"),
                          text[:head].replace("\\", "/") + text[head:]}
    return sorted(forms)


class PlannerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.db = self.dir / "x.db"
        self.memory = SQLiteMemoryStore(self.db)
        self.core = AgentCore(ToolRegistry(), self.memory)
        self.turn = 0
        self.root = str(self.dir / "proj")
        self.part1 = {"goal": "tarif saklamak", "users": "ben", "platform": "Windows",
                      "target_location": self.root}

    def plan(self, **changes):
        # no declared action classes: those alone force large (CDXINT109 F2)
        return json.dumps({**example(), **covering("unit", "contract-1"), "project_root": self.root, "connector_classes": [],
                           "operation_classes": [], **changes})

    def checkout(self, name="JARVIS"):
        home = self.dir / name
        for sub in ("jarvis", "data", "projects"):
            (home / sub).mkdir(parents=True, exist_ok=True)
        return home

    def overlap(self, home, root, *targets):
        """plan_project for root with JARVIS_ROOT = home; every reply targets targets."""
        root = str(root)
        reply = self.plan(project_root=root, targets=list(targets),
                          slices=[{**covering("unit", "contract-1")["slices"][0], "targets": list(targets)}])
        facts = dict(target_folders=[root], existing_repo=True, outgoing_actions=False,
                     money_actions=False, manual_checks=False, jarvis_repo=True)
        planner = FakePlanner(reply, reply, reply)
        with mock.patch.object(work_planner, "JARVIS_ROOT", home):
            return work_planner.plan_project(self.brief(), root, facts, planner), planner

    def assertRefused(self, outcome, code, calls=3):
        result, planner = outcome
        self.assertIsInstance(result, work_planner.PlanFailed)
        self.assertIn(code, [r.code for r in result.refusals])
        self.assertEqual(len(planner.calls), calls)

    def say(self, text, model, planner=None, *, boot="boot-1"):
        self.turn += 1
        return self.core.clarify_turn(
            CONV, text, turn=self.turn, boot_id=boot, at=T0 + timedelta(minutes=self.turn),
            propose=model, plan_model=planner,
        )

    def confirm(self, planner):
        model = FakeModel(questions=[ROUND1, round2(self.part1)], answers=[self.part1, REST])
        self.say(IDEA, model)
        self.say("evet", model)
        self.say("tarif saklamak, ben, Windows", model)
        self.assertTrue(self.say("geri kalanlar", model).startswith("Anladığım kadarıyla:"))
        run_id = self.memory.work_runs_open()[0].run_id
        return run_id, self.say("evet", model, planner)

    def last_payload(self, run_id):
        events = [e for e in self.memory.work_events(run_id) if e.kind is EventKind.RUN_STATE]
        return json.loads(events[-1].payload_json)

    def test_valid_plan_is_validated_classified_hashed_and_recorded(self):
        planner = FakePlanner(self.plan())
        run_id, reply = self.confirm(planner)
        self.assertEqual(reply, "Plan hazır (küçük); onaylanan özete bağlı olarak inşa aşamasına geçti.")
        run = self.memory.latest_work_run(run_id)
        self.assertIs(run.state, RunState.BUILDING)
        self.assertEqual(run.size.value, "small")
        payload = self.last_payload(run_id)
        self.assertEqual(payload["plan_hash"], Plan.from_json(self.plan()).plan_hash)
        self.assertEqual(payload["plan"], json.loads(self.plan()))
        self.assertEqual(payload["attempts"], 1)
        self.assertEqual(payload["to"], "building")
        self.assertEqual(payload["brief_hash"], clarify.brief_hash(self.brief()))
        self.assertEqual(len(planner.calls), 1)
        self.assertEqual(planner.calls[0]["refusals"], [])

    def test_invalid_then_valid_reasks_once(self):
        planner = FakePlanner("{not json", self.plan())
        run_id, _ = self.confirm(planner)
        self.assertEqual(len(planner.calls), 2)
        self.assertEqual(planner.calls[1]["attempt"], 2)
        self.assertEqual(planner.calls[1]["refusals"][0]["code"], "schema")
        self.assertIs(self.memory.latest_work_run(run_id).state, RunState.BUILDING)
        self.assertEqual(self.last_payload(run_id)["attempts"], 2)

    def test_three_invalid_plans_need_input_then_cancel(self):
        planner = FakePlanner("[]", "{}", self.plan(targets=["*.py"]))
        run_id, reply = self.confirm(planner)
        self.assertTrue(reply.startswith("Geçerli bir proje planı oluşturulamadı"))
        self.assertEqual(len(planner.calls), 3)
        self.assertIs(self.memory.latest_work_run(run_id).state, RunState.NEEDS_INPUT)
        self.assertEqual(self.last_payload(run_id)["refusals"][0]["code"], "glob")
        self.assertEqual(self.say("iptal", FakeModel()), "Peki, projeyi iptal ettim.")
        self.assertIs(self.memory.latest_work_run(run_id).state, RunState.CANCELLED)

    def test_oversized_plan_is_reasked(self):
        big = {**example()["budgets"], "worker_sessions": 11}
        planner = FakePlanner(self.plan(budgets=big), self.plan())
        run_id, _ = self.confirm(planner)
        self.assertIn("oversized", [r["code"] for r in planner.calls[1]["refusals"]])
        self.assertIs(self.memory.latest_work_run(run_id).state, RunState.BUILDING)

    def sliced(self, pieces, sessions=None, **changes):
        """self.plan() with that many slices and, unless told otherwise, two sessions for each."""
        one = covering("unit", "contract-1")["slices"][0]
        budgets = {**example()["budgets"], "worker_sessions": 2 * pieces if sessions is None else sessions}
        return self.plan(**{"slices": [{**one, "slice_id": f"s{n}"} for n in range(pieces)],
                            "child_count": pieces, "budgets": budgets, **changes})

    def create(self, run_id, text, size):
        return self.core.create_project_run(run_id, Plan.from_json(text), project_root=self.root,
                                            jarvis_repo=False, size=size, boot_id="boot-1", at=T0)

    def resume(self, run_id, **bound):
        """Interrupt the run and resume it, with the bound payload changed as a tampered record would be."""
        self.core.recover_project_runs("boot-2", now=T0 + timedelta(hours=1))
        self.assertIs(self.memory.latest_work_run(run_id).state, RunState.INTERRUPTED)
        first, last = self.core._project_run_payloads(run_id)
        first = {name: value for name, value in {**first, **bound}.items() if value is not self}  # self: left out
        with mock.patch.object(self.core, "_project_run_payloads", return_value=(first, last)):
            return self.core.resume_project_run(
                run_id, boot_id="boot-2", now=T0 + timedelta(hours=1), granted_targets={"a.py"},
                lease=timedelta(minutes=10), usage=Usage())

    def assertNotResumed(self, result, reason):
        self.assertIsInstance(result, ResumeRefused)
        self.assertEqual(("plan", reason), (result.code, result.detail))

    def test_neg_a_small_plan_of_six_is_refused_at_every_call(self):
        # the planner: five slices that state six are small by classification
        stated = self.sliced(5, sessions=10, child_count=6)
        root, facts = work_planner.brief_facts(self.brief(), large_forced=False)
        planner = FakePlanner(*[stated] * 3)
        self.assertRefused((work_planner.plan_project(self.brief(), root, facts, planner), planner),
                           "too_many_children")
        self.assertEqual("6 slices, at most 5", planner.calls[1]["refusals"][0]["detail"])
        # creation
        with self.assertRaisesRegex(WorkLedgerError, "^plan refused: too_many_children$"):
            self.create("small", self.sliced(6), RunSize.SMALL)
        self.assertIsNone(self.memory.latest_work_run("small"))
        # resume
        self.create("six", self.sliced(6), RunSize.MEDIUM)
        self.assertNotResumed(self.resume("six", size="small"), "too_many_children")
        # the live ports: six start only with a mark that says a larger size; small, none or an unknown one does not
        for size in ("small", None, "huge", self):
            with self.subTest(size=size if type(size) is str else "no text"), \
                    self.assertRaises(work_live_ports._Stop) as stop:
                work_live_ports._plan(Plan.from_json(self.sliced(6)), self.root, size)
            self.assertEqual("plan_too_many_children", stop.exception.args[0])
        work_live_ports._plan(Plan.from_json(self.sliced(6)), self.root, "medium")
        work_live_ports._plan(Plan.from_json(self.sliced(5, slices=[
            {**covering("unit", "contract-1")["slices"][0], "slice_id": f"s{n}"} for n in range(5)])), self.root, "small")

    def test_neg_no_grant_for_more_than_five_slices_without_the_approved_larger_size(self):
        Path(self.root).mkdir()
        self.root = str(Path(self.root).resolve())
        latest, now = work_proc._latest, T0 + timedelta(minutes=1)
        for pieces, other in ((6, ()), (5, ("a.py",))):
            with self.subTest(pieces=pieces):
                run_id, text = f"run{pieces}", self.sliced(pieces)
                self.create(run_id, text, RunSize.LARGE)
                self.core.advance_project_run(run_id, RunState.AWAITING_APPROVAL, boot_id="boot-1", at=T0)
                self.core.approve_project_plan(run_id, Plan.from_json(text).plan_hash, approver="operator",
                                               boot_id="boot-1", at=T0, expires_at=T0 + timedelta(days=1))
                self.assertIs(self.memory.latest_work_run(run_id).state, RunState.BUILDING)
                self.assertEqual(("a.py",), tuple(work_proc.run_grant(self.db, run_id, now)))  # approved as large
                for size in ("small", None, "huge"):  # the approved record says no larger size: six get nothing
                    with mock.patch.object(work_proc, "_latest", lambda *key, size=size: {**latest(*key), "size": size}):
                        self.assertEqual(other, tuple(work_proc.run_grant(self.db, run_id, now)), size)

    def test_neg_a_plan_that_lies_about_its_size_is_refused(self):
        run_id, _ = self.confirm(FakePlanner(self.sliced(6)))
        self.assertEqual("medium", self.last_payload(run_id)["size"])
        # the bound facts say medium: every other bound size is a lie, also one that would let the plan through
        for size in ("large", "small", "huge", self):
            with self.subTest(size=size if type(size) is str else "missing"):
                if self.memory.latest_work_run(run_id).state is not RunState.INTERRUPTED:
                    self.core.recover_project_runs("boot-2", now=T0 + timedelta(hours=1))
                self.assertNotResumed(self.resume(run_id, size=size), "the bound size is not the plan's own")
        # facts that no longer say medium
        facts = self.core._project_run_payloads(run_id)[0]["facts"]
        for lie in ({**facts, "money_actions": True}, {}, None):
            with self.subTest(facts=lie):
                self.assertNotResumed(self.resume(run_id, facts=lie), "the bound size is not the plan's own")
        # a plan that names a size itself, or a slice count that is not its own
        root, facts = work_planner.brief_facts(self.brief(), large_forced=False)
        claimed = json.dumps({**json.loads(self.sliced(6)), "size": "large"})
        planner = FakePlanner(*[claimed] * 3)
        self.assertRefused((work_planner.plan_project(self.brief(), root, facts, planner), planner), "schema")
        planner = FakePlanner(*[self.sliced(16, sessions=30, child_count=5)] * 3)
        self.assertRefused((work_planner.plan_project(self.brief(), root, facts, planner), planner),
                           "too_many_children")
        # the untouched record resumes
        self.assertIs(self.resume(run_id).state, RunState.BUILDING)

    def test_neg_an_unknown_size_is_small(self):
        for size in (None, "medium", "large", "huge", 15):  # creation takes a RunSize, never a word for one
            with self.subTest(size=size), self.assertRaisesRegex(WorkLedgerError, "too_many_children"):
                self.create("words", self.sliced(6), size)
        self.create("six", self.sliced(6), RunSize.MEDIUM)
        for size in ("huge", "Medium", "", None, 15, ["medium"], self):
            with self.subTest(bound=size if size is not self else "missing"):
                self.assertNotResumed(self.resume("six", size=size), "too_many_children")

    def test_neg_two_slices_with_two_sessions_are_refused_and_the_planner_is_told_why(self):
        planner = FakePlanner(self.sliced(2, sessions=2), self.sliced(2, sessions=4))
        run_id, _ = self.confirm(planner)
        self.assertEqual(2, len(planner.calls))
        self.assertEqual([{"code": "too_few_sessions",
                           "detail": "2 slices need at least 4 worker_sessions, 2 per slice; the plan has 2"}],
                         planner.calls[1]["refusals"])
        self.assertIs(self.memory.latest_work_run(run_id).state, RunState.BUILDING)
        self.assertEqual(4, self.last_payload(run_id)["plan"]["budgets"]["worker_sessions"])
        with self.assertRaisesRegex(WorkLedgerError, "^plan refused: too_few_sessions$"):
            self.create("few", self.sliced(2, sessions=3), RunSize.SMALL)

    def test_a_medium_plan_of_ten_slices_passes_planner_and_core(self):
        planner = FakePlanner(self.sliced(10))
        run_id, _ = self.confirm(planner)
        self.assertEqual(1, len(planner.calls))
        run = self.memory.latest_work_run(run_id)
        self.assertEqual((RunState.BUILDING, "medium"), (run.state, run.size.value))
        self.assertEqual("medium", self.last_payload(run_id)["size"])
        self.assertIs(self.resume(run_id).state, RunState.BUILDING)

    def brief(self):
        return clarify.fill_brief(clarify.ProjectBrief(), {**self.part1, **REST})

    def test_byte_cap_and_glob_targets_are_refused(self):
        root, facts = work_planner.brief_facts(self.brief(), large_forced=False)
        huge = "x" * (work_planner.MAX_PLAN_BYTES + 1)
        result = work_planner.plan_project(self.brief(), root, facts, FakePlanner(huge, huge, huge))
        self.assertEqual({r.code for r in result.refusals}, {"oversized"})
        for char in "*?[]{}!":
            planner = FakePlanner(*[self.plan(targets=[f"a{char}.py"])] * 3)
            result = work_planner.plan_project(self.brief(), root, facts, planner)
            self.assertIsInstance(result, work_planner.PlanFailed, char)
            self.assertIn("glob", [r.code for r in result.refusals], char)
            self.assertEqual(len(planner.calls), 3)

    def test_model_cannot_claim_jarvis_repo_false(self):
        claimed = json.dumps({**json.loads(self.plan()), "jarvis_repo": False})
        planner = FakePlanner(claimed, self.plan())
        with mock.patch.object(work_planner, "JARVIS_ROOT", self.dir):
            run_id, reply = self.confirm(planner)
        self.assertEqual(reply, "Plan hazır (büyük); onayınız bekleniyor.")
        self.assertEqual(planner.calls[1]["refusals"][0]["code"], "schema")
        run = self.memory.latest_work_run(run_id)
        self.assertIs(run.state, RunState.AWAITING_APPROVAL)
        self.assertEqual(run.size.value, "large")
        self.assertTrue(self.last_payload(run_id)["facts"]["jarvis_repo"])
        self.assertTrue(self.last_payload(run_id)["jarvis_repo"])

    def test_root_above_the_jarvis_checkout_is_refused_before_any_model_call(self):
        # V3, CDXINT109 F1: root=<parent>, "JARVIS/jarvis/memory.py"
        home = self.checkout()
        with mock.patch.object(work_planner, "JARVIS_ROOT", home):
            _, facts = work_planner.brief_facts(self.brief(), large_forced=False)
        self.assertFalse(facts["jarvis_repo"])  # self.root is a sibling
        self.part1["target_location"] = str(self.dir)
        with mock.patch.object(work_planner, "JARVIS_ROOT", home):
            _, facts = work_planner.brief_facts(self.brief(), large_forced=False)
        self.assertTrue(facts["jarvis_repo"])
        result, planner = self.overlap(home, self.dir, "JARVIS/jarvis/memory.py")
        self.assertEqual(result, work_planner.PlanFailed(
            (work_planner.Refusal("jarvis_ancestor", str(self.dir)),), 0))
        self.assertEqual(planner.calls, [])

    def test_root_at_the_checkout_sees_self_targets(self):  # V1
        home = self.checkout()
        self.assertRefused(self.overlap(home, home, "jarvis/memory.py"), "self_target")
        self.assertRefused(self.overlap(home, home, "data/x.txt"), "protected_path")

    def test_root_under_the_checkout_checks_targets_checkout_relative(self):  # V2, V8
        home = self.checkout()
        self.assertRefused(self.overlap(home, home / "jarvis", "memory.py"), "self_target")
        self.assertRefused(self.overlap(home, home / "jarvis", ".env"), "protected_path")
        self.assertRefused(self.overlap(home, home / "data", "x.txt"), "protected_path")
        # an ordinary file under a checkout subfolder still plans, as large
        result, _ = self.overlap(home, home / "projects", "a.py")
        self.assertIsInstance(result, work_planner.Planned)
        self.assertEqual(result.size, "large")

    def marked(self, copy="copies/v1"):
        """(copy, main): a copy whose marker names the main checkout."""
        self.dir = Path(os.path.realpath(self.dir))  # a marker names a real path only
        main, copy = self.checkout("main"), self.checkout(copy)
        self.assertIsInstance(app_home.write(copy, home=main), app_home.Ok)
        return copy, main

    def test_neg_a_marked_copy_refuses_its_own_files_and_the_main_checkouts(self):  # E7HOME2
        copy, main = self.marked()
        for home in (main, copy):
            for root, target, code in ((home, "jarvis/memory.py", "self_target"),
                                       (home / "jarvis", "memory.py", "self_target"),
                                       (home, "data/x.txt", "protected_path"),
                                       (home / "data", "x.txt", "protected_path"),
                                       (str(home / "jarvis").upper(), "memory.py", "self_target")):
                with self.subTest(home=home.name, root=str(root)[-20:]):
                    self.assertRefused(self.overlap(copy, root, target), code)
            self.part1["target_location"] = str(home / "projects")
            with self.subTest(facts=home.name), mock.patch.object(work_planner, "JARVIS_ROOT", copy):
                self.assertIs(work_planner.brief_facts(self.brief(), large_forced=False)[1]["jarvis_repo"], True)
        # a sibling project is still an ordinary one
        with mock.patch.object(work_planner, "JARVIS_ROOT", copy):
            self.assertEqual(work_planner.checkout_relation(str(self.dir / "proj")), (None, ""))

    def test_neg_a_root_above_the_copy_or_the_main_checkout_is_an_ancestor(self):  # E7HOME2
        copy, main = self.marked("main/copies/v1")  # a copy kept inside the main checkout
        for root in (main, main / "copies", self.dir):
            with self.subTest(root=root.name):
                self.assertRefused(self.overlap(copy, root, "a.py"), "jarvis_ancestor", calls=0)
        copy, main = self.marked("elsewhere/v2")
        self.assertRefused(self.overlap(copy, copy.parent, "a.py"), "jarvis_ancestor", calls=0)

    def test_neg_an_ancestor_of_the_main_checkout_wins_over_inside_the_copy(self):  # E7HOME2G F8
        # U+FF2B and K are two NTFS folders with one NFKC key: the root looks like the copy itself
        self.dir = Path(os.path.realpath(self.dir))
        copy, main = self.checkout("\uff2b"), self.checkout("K/Main")
        self.assertIsInstance(app_home.write(copy, home=main), app_home.Ok)
        for home in (main, copy):
            with self.subTest(run_from=home.name), mock.patch.object(work_planner, "JARVIS_ROOT", home):
                self.assertEqual(work_planner.checkout_relation(str(main.parent)), ("ancestor", ""))
        self.assertRefused(self.overlap(copy, main.parent, "Main/jarvis/memory.py"), "jarvis_ancestor", calls=0)

    def test_neg_both_inside_answers_judge_a_target(self):  # E7HOME2GFIX2 F1
        # the main checkout is inside the copy by name key ("Main/") and is itself by its own path ("")
        self.dir = Path(os.path.realpath(self.dir))
        copy, main = self.checkout("\uff2b"), self.checkout("K/Main")
        self.assertIsInstance(app_home.write(copy, home=main), app_home.Ok)
        for run_from in (copy, main):
            for root, target, code in ((main, "conftest.py", "self_target"), (main, "json.py", "self_target"),
                                       (main, "setup.py", "self_target"), (main, "jarvis.py", "self_target"),
                                       (main, "jarvis/memory.py", "self_target"),
                                       (main / "jarvis", "memory.py", "self_target"),
                                       (main, "data/x.txt", "protected_path")):
                with self.subTest(run_from=run_from.name, root=root.name, target=target):
                    self.assertRefused(self.overlap(run_from, root, target), code)
            with self.subTest(run_from=run_from.name, root="projects"):  # an ordinary file still plans
                self.assertIsInstance(self.overlap(run_from, main / "projects", "a.py")[0], work_planner.Planned)
            with self.subTest(run_from=run_from.name, root="proj"), \
                    mock.patch.object(work_planner, "JARVIS_ROOT", run_from):  # and a project outside both
                _, facts = work_planner.brief_facts(self.brief(), large_forced=False)
                self.assertIs(facts["jarvis_repo"], False)
                self.assertIsInstance(
                    work_planner.plan_project(self.brief(), self.root, facts, FakePlanner(self.plan(targets=["conftest.py"]))),
                    work_planner.Planned)

    def test_neg_the_order_of_the_checkouts_decides_nothing(self):  # E7HOME2GFIX2
        # nested checkouts: each prefix is asked, whichever of the two answers first
        outer = self.checkout("outer")
        inner = self.checkout("outer/copies/v1")
        for run_from, home in ((inner, outer), (outer, inner)):
            with self.subTest(run_from=run_from.name), \
                    mock.patch.object(app_home, "find", return_value=app_home.Home(home, True)):
                self.assertRefused(self.overlap(run_from, inner, "conftest.py"), "self_target")
                self.assertIsInstance(self.overlap(run_from, inner / "projects", "a.py")[0], work_planner.Planned)

    def test_neg_an_ancestor_of_either_checkout_wins_in_both_orders(self):  # E7HOME2G F8
        outer = self.checkout("outer")
        inner = self.checkout("outer/copies/v1")
        for root, home in ((inner, outer), (outer, inner)):
            # find is faked: a real marker refuses a main checkout inside its copy
            with self.subTest(run_from=root.name), mock.patch.object(work_planner, "JARVIS_ROOT", root), \
                    mock.patch.object(app_home, "find", return_value=app_home.Home(home, True)):
                self.assertEqual(work_planner.checkout_relation(str(outer / "copies")), ("ancestor", ""))
                self.assertEqual(work_planner.checkout_relation(str(outer / "projects")), ("inside", "projects/"))
                self.assertEqual(work_planner.checkout_relation(str(self.dir / "proj")), (None, ""))

    def test_neg_a_broken_home_marker_refuses_every_root_unasked(self):  # E7HOME2
        copy, main = self.marked()
        (copy / app_home.MARKER).write_text("{", encoding="utf-8")
        for root in (main, copy, self.dir / "proj"):
            with self.subTest(root=root.name):
                self.assertRefused(self.overlap(copy, root, "a.py"), "root_unresolvable", calls=0)
        with mock.patch.object(work_planner, "JARVIS_ROOT", copy):
            _, facts = work_planner.brief_facts(self.brief(), large_forced=False)
        self.assertIs(facts["jarvis_repo"], True)

    def test_other_spellings_of_the_checkout_overlap(self):  # V4, V5
        home = self.checkout()
        for root in (str(home / "jarvis").upper(), str(home / "jarvis").lower()):
            with self.subTest(root=root):
                self.assertRefused(self.overlap(home, root, "memory.py"), "self_target")
        # Windows drops the end of these names, so they are not plain: refused before the planner is asked
        for root in (str(home / "jarvis") + ".", str(home / "jarvis") + " ", str(home) + ". \\jarvis"):
            with self.subTest(root=root):
                self.assertRefused(self.overlap(home, root, "memory.py"), "root_unresolvable", calls=0)

    def refused_untouched(self, root):
        """checkout_relation refuses root and asks no file call about it."""
        touched = AssertionError("touched")
        with mock.patch.object(os, "stat", side_effect=touched), mock.patch.object(os, "lstat", side_effect=touched), \
                mock.patch.object(os.path, "realpath", side_effect=touched), \
                mock.patch("builtins.open", side_effect=touched):
            with self.assertRaisesRegex(ValueError, "plain path"):
                work_planner.checkout_relation(root)

    def test_no_root_but_a_plain_local_one_reaches_a_file_call(self):  # PK3INTAKE1FIX F1
        forms = generated_forms()
        self.assertGreater(len(forms), 300)
        with mock.patch.object(app_home, "_drive_type", return_value=3):  # every drive letter a fixed one
            for root in (*NOT_PLAIN, *forms, "", "x", "\\x", "C:x", None, 5, Path(self.root)):
                with self.subTest(root=root):
                    self.refused_untouched(root)
        for root in NOT_PLAIN[:4]:
            with self.subTest(root=root):
                self.assertRefused(self.overlap(self.checkout(), root, "a.py"), "root_unresolvable", calls=0)

    def test_root_on_a_drive_that_is_not_fixed_or_removable_is_refused(self):  # PK3INTAKE1FIX F1
        for kind in (4, 0, 1, 5, 6):
            with self.subTest(kind=kind), mock.patch.object(app_home, "_drive_type", return_value=kind):
                self.refused_untouched("Z:\\proj")
        for kind in (2, 3):
            with self.subTest(kind=kind), mock.patch.object(app_home, "_drive_type", return_value=kind):
                self.assertEqual(work_planner.checkout_relation(self.root), (None, ""))

    def test_short_name_of_the_checkout_overlaps(self):  # V6
        home = self.checkout("JARVIS-checkout-long")
        try:
            import ctypes
            buf = ctypes.create_unicode_buffer(1024)
            size = ctypes.windll.kernel32.GetShortPathNameW(str(home / "jarvis"), buf, 1024)
        except (ImportError, AttributeError, OSError):
            self.skipTest("no GetShortPathNameW")
        if not size or "~" not in buf.value:
            self.skipTest("8.3 names disabled on this volume")
        self.assertRefused(self.overlap(home, buf.value, "memory.py"), "self_target")

    def test_links_into_the_checkout_overlap(self):  # V7
        home = self.checkout()
        made = []
        for name, source in (("junction", home / "jarvis"), ("symlink", home / "jarvis"),
                             ("junction-up", self.dir)):
            link = self.dir / "links" / name
            link.parent.mkdir(exist_ok=True)
            try:
                if name.startswith("junction"):
                    import _winapi
                    _winapi.CreateJunction(str(source), str(link))
                else:
                    os.symlink(source, link, target_is_directory=True)
            except (ImportError, AttributeError, OSError):
                continue
            # remove the link itself before the temp dir is cleaned up
            self.addCleanup(os.rmdir, link)
            made.append(name)
            with self.subTest(name=name):
                if name == "junction-up":  # a link to the parent is an ancestor
                    self.assertRefused(self.overlap(home, link, "JARVIS/jarvis/memory.py"),
                                       "jarvis_ancestor", calls=0)
                else:
                    self.assertRefused(self.overlap(home, link, "memory.py"), "self_target")
        if not made:
            self.skipTest("no junction or symlink support")

    def test_missing_root_refused(self):
        facts = dict(target_folders=[], existing_repo=False, outgoing_actions=False,
                     money_actions=False, manual_checks=False, jarvis_repo=True)
        for root in (None, "", 5, b"C:\\proj", Path(self.root), [self.root]):
            with self.subTest(root=root):
                planner = FakePlanner(self.plan())
                result = work_planner.plan_project(self.brief(), root, facts, planner)
                self.assertRefused((result, planner), "root_unresolvable", calls=0)
                with self.assertRaises(ValueError):
                    work_planner.checkout_relation(root)

    def test_relative_root_is_refused_before_any_model_call(self):  # V9
        home = self.checkout()
        for root in ("proj", "\\proj", "C:proj", "\\\\localhost\\c$\\proj",
                     "\\\\?\\C:\\proj", "//server/share/proj"):
            with self.subTest(root=root):
                self.assertRefused(self.overlap(home, root, "a.py"), "root_unresolvable",
                                   calls=0)
                self.part1["target_location"] = root
                with mock.patch.object(work_planner.Path, "exists") as exists:
                    _, facts = work_planner.brief_facts(self.brief(), large_forced=False)
                exists.assert_not_called()  # a UNC root is never stat'ed
                self.assertTrue(facts["jarvis_repo"] and facts["existing_repo"])

    def test_action_classes_force_large_or_are_refused(self):  # F2
        root, facts = work_planner.brief_facts(self.brief(), large_forced=False)
        self.assertFalse(facts["jarvis_repo"] or facts["outgoing_actions"])
        declared = FakePlanner(self.plan(connector_classes=["local"],
                                         operation_classes=["stage_write", "check"]))
        result = work_planner.plan_project(self.brief(), root, facts, declared)
        self.assertEqual((result.size, result.reasons), ("large", ("declared action classes",)))
        for name in ("connector_classes", "operation_classes"):
            planner = FakePlanner(*[self.plan(**{name: ["network"]})] * 3)
            result = work_planner.plan_project(self.brief(), root, facts, planner)
            self.assertIn(work_planner.Refusal("unknown_class", "network"), result.refusals)
            self.assertEqual(len(planner.calls), 3)

    def assertLiveStop(self, text, code):
        """The live run ends the same plan with ``code``: the planner refuses what it would refuse."""
        with self.assertRaises(work_live_ports._Stop) as stop:
            work_live_ports._plan(Plan.from_json(text), self.root, "small")
        self.assertEqual(str(stop.exception), code)

    def ask_twice(self, bad, good):
        root, facts = work_planner.brief_facts(self.brief(), large_forced=False)
        planner = FakePlanner(bad, good)
        result = work_planner.plan_project(self.brief(), root, facts, planner)
        self.assertIsInstance(result, work_planner.Planned)
        self.assertEqual((result.attempts, len(planner.calls)), (2, 2))  # asked again, never shown to him
        return planner.calls[1]["refusals"]

    def test_neg_a_zero_budget_that_the_live_run_refuses_is_refused_at_plan_time(self):
        plan = json.loads(self.plan())
        for name in ("worker_sessions", "wall_clock_seconds", "model_calls"):
            with self.subTest(budget=name):
                bad = self.plan(budgets={**plan["budgets"], name: 0})
                self.assertLiveStop(bad, "plan_invalid")
                self.assertIn({"code": "schema", "detail": f"budgets.{name} must be at least 1"},
                              self.ask_twice(bad, self.plan()))
        for name in ("timeout_seconds", "output_cap_bytes"):
            with self.subTest(check=name):
                first, last = plan["checks"]
                bad = self.plan(checks=[first, {**last, name: 0}])
                self.assertLiveStop(bad, "plan_invalid")
                self.assertEqual(self.ask_twice(bad, self.plan()),
                                 [{"code": "schema", "detail": f"check contract-1: {name} must be at least 1"}])

    def test_the_smallest_limits_the_live_run_takes_are_a_plan(self):
        plan = json.loads(self.plan())
        text = self.plan(
            checks=[{**check, "timeout_seconds": 1, "output_cap_bytes": 1} for check in plan["checks"]],
            budgets={"worker_sessions": 2, "revisions_per_slice": 0, "failed_slices": 0,
                     "wall_clock_seconds": 1, "model_calls": 1})
        work_live_ports._plan(Plan.from_json(text), self.root, "small")
        root, facts = work_planner.brief_facts(self.brief(), large_forced=False)
        self.assertIsInstance(
            work_planner.plan_project(self.brief(), root, facts, FakePlanner(text)), work_planner.Planned)

    def test_neg_an_unused_check_is_refused_at_plan_time(self):
        bad = self.plan(checks=covering("unit", "contract-1", "spare")["checks"])
        self.assertLiveStop(bad, "check_unused")
        self.assertEqual(self.ask_twice(bad, self.plan()), [
            {"code": "unknown_check", "detail": "check spare: no slice uses it; add it to a slice or drop it"}])

    def test_model_errors_are_reasked_until_the_third_attempt(self):  # F3
        root, facts = work_planner.brief_facts(self.brief(), large_forced=False)
        planner = FakePlanner(RuntimeError("down"), TimeoutError("slow"), self.plan())
        result = work_planner.plan_project(self.brief(), root, facts, planner)
        self.assertIsInstance(result, work_planner.Planned)
        self.assertEqual(result.attempts, 3)
        self.assertEqual(planner.calls[1]["refusals"], [{"code": "model_error", "detail": "RuntimeError"}])
        self.assertEqual(planner.calls[2]["refusals"], [{"code": "model_error", "detail": "TimeoutError"}])

    def test_encoded_glob_in_slice_targets_is_refused(self):  # F3
        root, facts = work_planner.brief_facts(self.brief(), large_forced=False)
        for target in ("a%2A.py", "a%3f.py", "a＊.py", "a［1］.py"):
            with self.subTest(target=target):
                reply = self.plan(slices=[{**covering("unit", "contract-1")["slices"][0], "targets": [target]}])
                planner = FakePlanner(reply, reply, reply)
                result = work_planner.plan_project(self.brief(), root, facts, planner)
                self.assertIn(work_planner.Refusal("glob", target), result.refusals)
                self.assertEqual(len(planner.calls), 3)

    def test_chat_planned_run_resumes_after_restart(self):
        run_id, _ = self.confirm(FakePlanner(self.plan()))
        core = AgentCore(ToolRegistry(), SQLiteMemoryStore(self.db))
        self.assertEqual(core.recover_project_runs("boot-2", now=T0 + timedelta(hours=1)), [run_id])
        resumed = core.resume_project_run(
            run_id, boot_id="boot-2", now=T0 + timedelta(hours=1, minutes=1),
            granted_targets={"a.py"}, lease=timedelta(minutes=10), usage=Usage(),
        )
        self.assertIs(resumed.state, RunState.BUILDING)

    def test_nothing_executes(self):
        boom = AssertionError("executed")
        with mock.patch.object(subprocess, "run", side_effect=boom), \
                mock.patch.object(subprocess, "Popen", side_effect=boom), \
                mock.patch.object(os, "system", side_effect=boom):
            run_id, _ = self.confirm(FakePlanner(self.plan()))
        self.assertIs(self.memory.latest_work_run(run_id).state, RunState.BUILDING)
        self.assertFalse(Path(self.root).exists())

    def test_restart_mid_planning_is_interrupted_without_resume(self):
        def crash(context):
            raise SystemExit("power cut")

        with self.assertRaises(SystemExit):
            self.confirm(crash)
        run_id = self.memory.work_runs_open()[0].run_id
        self.assertIs(self.memory.latest_work_run(run_id).state, RunState.PLANNING)
        core = AgentCore(ToolRegistry(), SQLiteMemoryStore(self.db))
        self.assertEqual(core.recover_project_runs("boot-2", now=T0 + timedelta(hours=1)), [run_id])
        self.assertIs(self.memory.latest_work_run(run_id).state, RunState.INTERRUPTED)
        planner = FakePlanner(self.plan())
        self.core = core
        self.assertIsNone(self.say("evet", FakeModel(), planner, boot="boot-2"))
        self.assertEqual(planner.calls, [])
        self.assertIs(self.memory.latest_work_run(run_id).state, RunState.INTERRUPTED)


class CoverageTests(unittest.TestCase):
    """AC7PLANCOVER1: each example that is not manual needs its reserved check in the plan."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = str(Path(tmp.name) / "proj")
        self.brief = clarify.fill_brief(clarify.ProjectBrief(), {
            **REST, "goal": "tarif saklamak", "users": "ben", "platform": "Windows",
            "target_location": self.root,
            "acceptance_examples": [{"text": "tarif ekle", "check": "test_add"},
                                    {"text": "ekran güzel", "check": "", "manual": True},
                                    {"text": "tarif sil", "check": "test_delete"}]})

    def reply(self, *check_ids, **changes):
        return json.dumps({**example(), **covering(*check_ids), "project_root": self.root,
                           "connector_classes": [], "operation_classes": [], **changes})

    def ask(self, *replies, brief=None):
        planner = FakePlanner(*replies)
        _, facts = work_planner.brief_facts(self.brief, large_forced=True)
        return work_planner.plan_project(brief or self.brief, self.root, facts, planner), planner

    def test_plan_missing_an_example_is_refused(self):
        result, planner = self.ask(*[self.reply("unit", "contract-1")] * 3)
        self.assertIsInstance(result, work_planner.PlanFailed)
        self.assertEqual([r.code for r in result.refusals], ["uncovered_example"])
        self.assertEqual(len(planner.calls), 3)

    def test_check_that_no_slice_uses_is_refused(self):
        unused = self.reply("contract-1", "contract-3", slices=covering("contract-1")["slices"])
        result, _ = self.ask(*[unused] * 3)
        self.assertEqual([r.code for r in result.refusals], ["uncovered_example"])

    def test_refusal_names_the_example(self):
        result, planner = self.ask(self.reply("unit"), self.reply("contract-1", "contract-3"))
        self.assertEqual(planner.calls[1]["refusals"], [
            {"code": "uncovered_example",
             "detail": "example 1: no slice uses a check with id contract-1: tarif ekle"},
            {"code": "uncovered_example",
             "detail": "example 3: no slice uses a check with id contract-3: tarif sil"}])
        self.assertIsInstance(result, work_planner.Planned)
        self.assertEqual(result.attempts, 2)

    def test_refusal_quotes_a_bounded_example(self):
        cap = work_planner.MAX_EXAMPLE_CHARS
        brief = replace(self.brief, acceptance_examples=(
            clarify.AcceptanceExample("x" * (cap + 1), "test_add"),))
        result, _ = self.ask(*[self.reply("unit")] * 3, brief=brief)
        self.assertTrue(result.refusals[0].detail.endswith(": " + "x" * cap))

    def test_duplicate_check_id_is_a_refusal_not_a_crash(self):
        result, planner = self.ask(*[self.reply("contract-1", "contract-3", "contract-3")] * 3)
        self.assertIsInstance(result, work_planner.PlanFailed)
        self.assertIn("duplicate_check", [r.code for r in result.refusals])
        self.assertEqual(len(planner.calls), 3)

    def test_unreadable_contract_is_refused_before_any_model_call(self):
        for brief, code in ((replace(self.brief, acceptance_examples=()), "no_examples"),
                            (object(), "input")):
            with self.subTest(code=code):
                result, planner = self.ask(brief=brief)
                self.assertIsInstance(result, work_planner.PlanFailed)
                self.assertEqual([r.code for r in result.refusals], [code])
                self.assertEqual((result.attempts, planner.calls), (0, []))

    def test_covered_plan_passes(self):
        result, planner = self.ask(self.reply("contract-1", "contract-3"))
        self.assertIsInstance(result, work_planner.Planned)
        self.assertEqual(result.attempts, 1)
        block = planner.calls[0]["contract"]
        self.assertIs(block["untrusted"], True)
        self.assertEqual([(i["number"], i["text"], i["manual"], i["check_id"]) for i in block["items"]],
                         [(1, "tarif ekle", False, "contract-1"), (2, "ekran güzel", True, ""),
                          (3, "tarif sil", False, "contract-3")])


if __name__ == "__main__":
    unittest.main()
