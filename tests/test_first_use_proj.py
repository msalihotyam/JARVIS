"""FUPROJ1B: the first real use of the project modules together, in the order of the window service.

"Başlat" opens the dialog, "evet" approves the brief, a new folder is made, the finished run asks with
the accept card, the result is delivered and named in the done row. The modules hand each other their
own values here, nothing is translated for them except the receipt of the delivery. Faked: the models,
the worker, the check process, the clock and the screen. Everything lives under TEMP.
"""

from dataclasses import replace
from datetime import timedelta
import json
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from jarvis import accept_card, clarify, new_project, work_deliver, work_finish
from jarvis.notify import NotificationCore
from jarvis.work_controls import Budget
from jarvis.work_ledger import RunState
from jarvis.work_plan import Refusal
from jarvis.write_stage import StageManager
from tests import test_ac7_acceptance as e2e, test_accept_card as cards, test_contract_dialog as dialog
from tests.test_work_clarify_dialog import REST

LOOKS = [{"text": "ekran okunaklı", "check": "aç ve bak", "manual": True},
         {"text": "renkler sakin", "manual": True}]
BOOT_1, BOOT_2 = dialog.BOOT, "fedcba9876543210"


class Models(e2e.Models):
    looks = 0  # how many examples of the brief a human must look at

    def propose(self, kind, context):
        if kind != "questions" and context["text"] == dialog.REST_TEXT:
            self.kinds.append(kind)
            return {**REST, "acceptance_examples": REST["acceptance_examples"] + LOOKS[:self.looks]}
        return super().propose(kind, context)


class FirstUseTests(dialog.Case):
    """Each test is one journey of one user; the helpers are the window service."""

    # Borrowed one by one: a second name for the class here would run its tests twice.
    open_core, clock, check, payloads, plan, brief, state, only_run, branch, build, exported = (
        getattr(e2e.IdeaToDeliveryTests, name) for name in (
            "open_core", "clock", "check", "payloads", "plan", "brief", "state", "only_run", "branch",
            "build", "exported"))

    def setUp(self):
        super().setUp()
        self.dir = self.dir.resolve()
        self.repo = new_project.create(self.dir, "Yemek tarifleri")
        self.assertIsInstance(self.repo, Path, self.repo)
        self.dest, self.scratch = self.dir / "teslim", self.dir / "scratch"
        self.scratch.mkdir()
        self.models = Models(self.repo)
        self.manager = StageManager(self.dir / "stages")
        self.ticks = 0
        self.writes = [("a.py", e2e.RIGHT)]
        self.tasks, self.reviewed, self.checked, self.delivered_to = [], [], [], []
        self.last = None  # what finish_run said last
        self.open_window(BOOT_1)
        patcher = mock.patch.object(work_finish, "run_check", self.check)
        patcher.start()
        self.addCleanup(patcher.stop)

    def open_window(self, boot):
        """A program start: only the files are left from the program before."""
        self.open_core(boot)
        self.dialog = self.make(boot_id=boot)
        desk = cards._Base()  # the real card flow and tap check, with a store in TEMP
        with mock.patch.object(cards, "_Run", return_value=SimpleNamespace(
                current=self.waiting_result, take=self.take)):
            desk.setUp()
        self.addCleanup(desk.doCleanups)
        self.desk = desk

    def provide(self, run_id, step):
        given = e2e.IdeaToDeliveryTests.provide(self, run_id, step)
        if self.memory.latest_work_run(run_id).size.value == "large":
            given["large_budget"] = Budget(30, 8 * 3600, self.plan(run_id).budgets.model_calls)
        return given

    def bound(self, run_id):
        return [p for p in self.payloads(run_id) if "plan" in p][-1]

    def kept(self):
        """The accepted numbers of the earlier cards, which the window keeps with the run."""
        path = self.dir / "accepted.json"
        return set(json.loads(path.read_text("utf-8"))) if path.exists() else set()

    def waiting_result(self, run_id):
        if self.state(run_id) is not RunState.ACCEPTING:
            return None
        brief, bound = self.brief(run_id), self.bound(run_id)
        left = tuple(number for number, item in enumerate(brief.acceptance_examples, start=1)
                     if item.manual and number not in self.kept())
        return accept_card.Pending(run_id, bound["plan_hash"], bound["brief_hash"], self.branch(run_id),
                                   brief, left[:self.per_card])

    per_card = 20  # examples on one card

    def take(self, answer):
        """The accept of the card: the run hears every number accepted so far."""
        numbers = self.kept() | set(answer.accepted)
        got = self.finish(answer.run_id, replace(answer, accepted=tuple(sorted(numbers))))
        if type(got) is not work_finish.Finished:
            return got
        (self.dir / "accepted.json").write_text(json.dumps(sorted(numbers)), "utf-8")
        return True

    def ask(self, run_id):
        return self.desk.ask(self.waiting_result(run_id))

    def deliver(self, run_id, commit, root):
        """The delivery of the window: its receipt names the page, a refusal goes on as it is."""
        self.delivered_to.append(self.dest)
        brief = self.brief(run_id)
        ran = (e2e.ADD, self.check(e2e.ADD, stage=self.exported(root, commit)))
        got = work_deliver.deliver(
            root, commit, self.dest, brief=brief, how_to_run=("python", "a.py"),
            checks=tuple((None, None) if item.manual else ran for item in brief.acceptance_examples))
        if type(got) is not work_deliver.Delivered:
            return got
        return work_finish.Delivered(got.commit, str(got.page))

    def delivered(self, _run_id, commit, _root):
        page = self.dest / work_deliver.PAGE
        if page.exists() and commit in page.read_text("utf-8").splitlines()[0]:
            return work_finish.Delivered(commit, str(page))
        return None

    def finish(self, run_id, answer=None):
        def notify(point, key, step_key, seq):
            free = self.memory.work_events(run_id)[-1].seq + 1
            return NotificationCore(self.memory.append_work_event, self.memory.work_events).notify(
                run_id, point, key, seq=free if seq is None else seq, at=self.clock(), step_key=step_key)

        self.last = work_finish.finish_run(
            self.core, run_id, brief=self.brief(run_id), repo=self.repo, scratch=self.scratch,
            boot_id=self.boot, clock=self.clock, deliver=self.deliver, delivered=self.delivered,
            notify=notify, answer=answer,
            approval=lambda run_id, at: self.core.project_approval_refusal(run_id, at=at))
        return self.last

    def built(self, looks=0):
        """"Başlat" with the text of the row, the questions, the read-back, "evet" and the build."""
        self.models.looks = looks
        shown = self.to_readback()
        for look in LOOKS[:looks]:
            self.assertIn(look["text"], shown.reply)
        said = self.say("evet").reply
        run_id = self.only_run()
        if looks:  # a human look makes the plan a large one: it waits for a second yes in the window
            self.assertIn("onayınız bekleniyor", said)
            now = self.clock()
            self.core.approve_project_plan(
                run_id, self.bound(run_id)["plan_hash"], approver="operator", boot_id=self.boot,
                at=now, expires_at=now + timedelta(days=1))
        self.assertIs(self.state(run_id), RunState.BUILDING)
        self.assertEqual(clarify.brief_hash(self.brief(run_id)), shown.brief_hash)
        self.build(run_id)
        self.assertIs(self.state(run_id), RunState.ACCEPTING)
        return run_id

    def assert_done(self, run_id):
        """The done row names the page, and the page and the files are there."""
        self.assertIs(self.state(run_id), RunState.DONE)
        row = [p for p in self.payloads(run_id) if p.get("to") == RunState.DONE.value][-1]
        page = Path(row["delivered_to"])
        self.assertEqual(page, self.dest / work_deliver.PAGE)
        self.assertIn(self.branch(run_id), page.read_text("utf-8").splitlines()[0])
        self.assertEqual((self.dest / work_deliver.RESULT / "a.py").read_text("utf-8"), e2e.RIGHT)
        points = [p["point"] for p in self.payloads(run_id) if "dedupe_key" in p]
        self.assertEqual(points.count("done"), 1, points)

    # the plain good way

    def test_an_idea_ends_as_a_done_row_that_opens_the_summary_page(self):
        run_id = self.built()
        got = self.finish(run_id)
        self.assertIsInstance(got, work_finish.Finished, got)
        self.assertEqual((got.state, got.waiting, got.lost), (RunState.DONE, (), 0))
        self.assert_done(run_id)
        self.assertEqual(self.delivered_to, [self.dest])

    # "Başlat" and "evet"

    def test_a_dialog_left_before_the_yes_builds_and_delivers_nothing(self):
        self.to_readback()
        run_id = self.only_run()
        self.assertIs(self.state(run_id), RunState.CLARIFYING)
        self.assertIsNone(self.waiting_result(run_id))  # no card is asked for it
        self.assertIsInstance(self.finish(run_id), Refusal)
        self.assertIs(self.state(run_id), RunState.CLARIFYING)
        self.assertEqual((self.tasks, self.delivered_to, self.dest.exists()), ([], [], False))

    def test_after_a_restart_the_same_row_can_be_started_again_and_is_delivered(self):
        self.to_readback()
        old = self.only_run()
        self.open_window(BOOT_2)
        self.assertEqual(self.core.recover_project_runs(BOOT_2, now=self.clock()), [old])
        self.to_readback()
        self.say("evet")
        run_id, = [run.run_id for run in self.memory.work_runs_open() if run.run_id != old]
        self.build(run_id)
        self.finish(run_id)
        self.assert_done(run_id)
        self.assertIsNot(self.state(old), RunState.DONE)

    # the new folder

    def test_the_new_folder_with_a_space_and_turkish_letters_takes_the_project(self):
        self.repo = new_project.create(self.dir, "Işık çizelgesi ğüşöç")
        self.assertIsInstance(self.repo, Path, self.repo)
        self.dest = self.dir / "İş teslimi"
        self.models.root = str(self.repo)
        run_id = self.built()
        self.finish(run_id)
        self.assert_done(run_id)

    # the accept card

    def test_accepting_the_card_delivers_the_result_and_names_it_in_the_done_row(self):
        run_id = self.built(looks=1)
        waits = self.finish(run_id)
        self.assertEqual([item.text for item in waits.waiting], ["ekran okunaklı"], waits)
        card, card_id = self.ask(run_id)
        self.assertIn("ekran okunaklı", card.text)
        self.assertIn(self.branch(run_id), card.text)
        got = self.desk.tap(card_id)
        self.assertEqual((got.verdict, got.reason), ("approved", ""), self.last)
        self.assert_done(run_id)

    def test_two_cards_for_one_result_are_both_heard(self):
        self.per_card = 1
        run_id = self.built(looks=2)
        self.finish(run_id)
        for text, state in (("ekran okunaklı", RunState.ACCEPTING), ("renkler sakin", RunState.DONE)):
            card, card_id = self.ask(run_id)
            self.assertIn(text, card.text)
            got = self.desk.tap(card_id)
            self.assertEqual((got.verdict, got.reason), ("approved", ""), self.last)
            self.assertIs(self.state(run_id), state)
        self.assert_done(run_id)

    def test_rejecting_the_card_ends_the_run_with_the_example_as_the_reason(self):
        run_id = self.built(looks=1)
        self.finish(run_id)
        card, card_id = self.ask(run_id)
        self.assertEqual(self.desk.tap(card_id, "reject").verdict, "rejected")
        got = self.finish(run_id, accept_card.rejection(self.waiting_result, card.ref, card.ref_hash))
        self.assertIsInstance(got, work_finish.Finished, got)
        self.assertIs(got.state, RunState.NEEDS_INPUT)
        self.assertIn("ekran okunaklı", got.reason)
        self.assertIs(self.state(run_id), RunState.NEEDS_INPUT)
        self.assertEqual((self.delivered_to, self.dest.exists()), ([], False))

    # the delivery

    def test_a_delivery_folder_that_is_taken_is_named_and_the_result_can_be_delivered_later(self):
        self.dest.mkdir()
        (self.dest / "benim.txt").write_text("mine", "utf-8")
        run_id = self.built()
        got = self.finish(run_id)
        self.assertIs(type(got), Refusal, got)
        self.assertEqual(got.code, "not_delivered", got)
        self.assertIn("destination_exists", got.detail)
        self.assertIs(self.state(run_id), RunState.INTEGRATING)
        self.assertEqual((self.dest / "benim.txt").read_text("utf-8"), "mine")
        self.dest = self.dir / "teslim 2"  # the user picks another folder
        self.finish(run_id)
        self.assert_done(run_id)

    # a restart in the middle

    def test_a_restart_between_two_cards_keeps_the_first_yes(self):
        self.per_card = 1
        run_id = self.built(looks=2)
        self.finish(run_id)
        self.assertEqual(self.desk.tap(self.ask(run_id)[1]).verdict, "approved", self.last)
        self.open_window(BOOT_2)
        self.assertEqual(self.core.recover_project_runs(BOOT_2, now=self.clock()), [run_id])
        waits = self.finish(run_id)  # the window asks again what the run waits for
        self.assertIs(self.state(run_id), RunState.ACCEPTING, waits)
        card, card_id = self.ask(run_id)
        self.assertIn("renkler sakin", card.text)
        self.assertNotIn("ekran okunaklı", card.text)
        self.assertEqual(self.desk.tap(card_id).verdict, "approved", self.last)
        self.assert_done(run_id)

    def test_a_restart_after_the_delivery_names_it_once_in_the_done_row(self):
        run_id = self.built()
        real = self.deliver

        def dies(*args):
            self.assertIsInstance(real(*args), work_finish.Delivered)
            raise dialog.Died

        with mock.patch.object(self, "deliver", dies), self.assertRaises(dialog.Died):
            self.finish(run_id)
        self.open_window(BOOT_2)
        self.assertEqual(self.core.recover_project_runs(BOOT_2, now=self.clock()), [run_id])
        self.finish(run_id)
        self.assert_done(run_id)
        self.assertEqual(self.delivered_to, [self.dest])
