"""AC2LIVEFINISH1: the live finish step reads the stored brief and delivers one run once.

Ledger, brief store, git, notices and the delivery folder are real and live under TEMP; only the
check process is faked. The clock is a field of the case.
"""

import _winapi
from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from unittest import mock

from jarvis import work_brief_store, work_deliver, work_live_finish
from jarvis.clarify import ProjectBrief, brief_hash
from jarvis.notify import NotificationCore
from jarvis.work_checks import CheckRefused, CheckResult
from jarvis.work_finish import Answer, Delivered, Finished
from jarvis.work_ledger import RunState, event_payload_json
from jarvis.work_plan import Refusal
from tests import test_work_finish as base

ITEM = "0123456789abcdef"
RUN = f"item-{ITEM}"


def passed(argv, **_given):
    return CheckResult(tuple(argv), "unittest", 0, 0.1, "Ran 1 test in 0.1s\n\nOK\n", "", False, False)


class Died(BaseException):
    """The process ends here; no handler of the code under test runs."""


#: The fixture of the finish tests; that module deletes its name so that no loader collects it.
FinishCase = base.RealResultTests.__base__


class LiveCase(FinishCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        base.git(cls.repo, "update-ref", f"refs/heads/jarvis/{RUN}/main", cls.commit)

    def setUp(self):
        super().setUp()
        self.checks.side_effect = passed
        patcher = mock.patch.object(work_live_finish, "run_check", side_effect=passed)
        self.addCleanup(patcher.stop)
        self.page_checks = patcher.start()
        self.briefs, self.out, self.tmp = (self.scratch / name for name in ("state", "out", "tmp"))
        for folder in (self.briefs, self.out, self.tmp):
            folder.mkdir()
        self.dest = self.out / f"repo-teslim-{RUN}"
        self.file = self.briefs / work_brief_store.DIR_NAME / f"{ITEM}.json"

    def live(self, *examples, to=RunState.ACCEPTING, store=True, **changes):
        """The run that the intake binds, with the brief that the operator approved in the store."""
        brief = ProjectBrief(
            goal="track expenses", users="one person", platform="Windows", target_location=str(self.repo),
            definition_of_done="the list works", acceptance_examples=examples or (base.ADD, base.LIST),
            constraints="none", out_of_scope="sync", data_sensitivity="private", outgoing_or_money=False)
        approval = {"run_id": RUN, "plan_hash": self.plan().plan_hash, "approver": "operator",
                    "brief_hash": brief_hash(brief), "approved_at": int(base.NOW.timestamp()),
                    "expires_at": int((base.NOW + 24 * base.HOUR).timestamp())}
        self.ready(brief, to=to, run_id=RUN, **{"approval": approval, **changes})
        if store:
            self.assertEqual(self.file, work_brief_store.write_brief(self.briefs, ITEM, brief, brief_hash(brief)))
        else:  # the store has its folder, only this brief is not in it
            self.file.parent.mkdir()

    def note(self, point, key, step_key, seq):
        free = self.memory.work_events(RUN)[-1].seq + 1
        return NotificationCore(self.memory.append_work_event, self.memory.work_events).notify(
            RUN, point, key, seq=free if seq is None else seq, at=self.now, step_key=step_key)

    def go(self, run_id=RUN, **changes):
        given = {"briefs": self.briefs, "deliveries": self.out, "scratch": self.tmp, "boot_id": "new",
                 "clock": lambda: self.now, "notify": self.note, "how_to_run": ("python", "a.py")}
        return work_live_finish.finish(self.core, run_id, **{**given, **changes})

    def yes(self, *numbers):
        return Answer(RUN, self.bound.plan_hash, brief_hash(self.brief), self.commit, accepted=numbers)

    def payloads(self):
        return [json.loads(event.payload_json) for event in self.memory.work_events(RUN)]

    def state(self, run_id=RUN):
        return super().state(run_id)

    def refused(self, code, got, state=RunState.ACCEPTING):
        """A refusal that left the run where it was and delivered nothing."""
        self.assertIs(Refusal, type(got), got)
        self.assertEqual(code, got.code, got)
        self.assertIs(state, self.state())
        self.assertEqual([], list(self.out.iterdir()))

    def needs_input(self, reason, got):
        self.assertIs(Finished, type(got), got)
        self.assertIn(reason, got.reason)
        self.assertIs(RunState.NEEDS_INPUT, self.state())
        self.assertEqual("needs_input", self.points()[-1])
        self.assertEqual([], list(self.out.iterdir()))

    def waiting(self, got):
        self.assertIs(Finished, type(got), got)
        return tuple(item.number for item in got.waiting)

    def done(self, got):
        self.assertIs(Finished, type(got), got)
        self.assertIs(RunState.DONE, got.state, got)
        self.assertIs(RunState.DONE, self.state())
        self.assertEqual([self.dest], list(self.out.iterdir()))
        self.assertTrue((self.dest / "sonuc" / "tests" / "test_good.py").is_file())


class InputTests(LiveCase):
    def test_bad_run_id_refused(self):
        for run_id in (None, 7, "", "r", "item-0123", f"{RUN}-1", f"{RUN}-100", f"{RUN}/..", f"{RUN}\n",
                       RUN.upper(), "item-٠123456789abcdef", type("Id", (str,), {})(RUN)):
            with self.subTest(run_id=run_id):
                got = self.go(run_id)
                self.assertEqual(("input", "invalid run id"), (got.code, got.detail))

    def test_wrong_folder_never_ends_the_run(self):
        self.live()
        gone, file = self.scratch / "gone", self.scratch / "file"
        file.write_text("x", encoding="utf-8")
        for name in ("briefs", "deliveries", "scratch"):
            for folder in (None, 7, "", "out", gone, file, r"\\server\share", str(self.out) + "\0"):
                with self.subTest(name=name, folder=folder):
                    got = self.go(**{name: folder})
                    self.refused("input", got)
                    self.assertEqual(f"{name} is not a plain local folder", got.detail)
        self.checks.assert_not_called()

    def test_folder_behind_a_link_higher_up_is_refused(self):
        self.live()
        link = self.scratch / "link"
        _winapi.CreateJunction(str(self.scratch), str(link))
        self.addCleanup(os.rmdir, link)
        for name, folder in (("briefs", self.briefs), ("deliveries", self.out)):
            with self.subTest(name=name):
                got = self.go(**{name: link / folder.name})
                self.refused("input", got)
                self.assertEqual(f"{name} is not a plain local folder", got.detail)
        self.checks.assert_not_called()

    def test_folder_in_other_case_is_the_same_folder(self):
        self.live()
        self.done(self.go(briefs=str(self.briefs).upper(), deliveries=str(self.out).upper()))

    def test_scratch_in_the_project_folder_is_refused(self):
        self.live()
        (self.repo / "inner").mkdir()
        link = self.scratch / "link"
        _winapi.CreateJunction(str(self.repo), str(link))
        self.addCleanup(os.rmdir, link)
        for folder in (self.repo, str(self.repo).upper(), self.repo / "inner", self.repo / ".git", link / "inner"):
            with self.subTest(folder=folder):
                got = self.go(scratch=folder)
                self.refused("input", got)
                self.assertEqual("scratch lies in the project folder", got.detail)
        self.checks.assert_not_called()

    def test_scratch_whose_real_place_is_a_share_is_refused(self):
        self.live()
        real = os.path.realpath
        for share in (r"\\server\share\tmp", r"\\?\UNC\server\share\tmp"):
            def follow(path, *, share=share, **given):
                return share if os.fspath(path) == str(self.tmp) else real(path, **given)

            with self.subTest(share=share), mock.patch.object(os.path, "realpath", follow):
                got = self.go()
                self.refused("input", got)
                self.assertEqual("scratch is not a plain local folder", got.detail)
        self.checks.assert_not_called()

    def test_scratch_behind_a_local_link_higher_up_is_taken(self):
        self.live()
        link = self.scratch / "link"
        _winapi.CreateJunction(str(self.scratch), str(link))
        self.addCleanup(os.rmdir, link)
        self.done(self.go(scratch=link / self.tmp.name))

    def test_unknown_run_refused(self):
        self.assertEqual("unknown_run", self.go().code)

    def test_project_folder_with_another_name_refused(self):
        self.live()
        events = self.memory.work_events(RUN)
        first = json.loads(events[0].payload_json)
        for root in (str(self.repo).upper(), str(self.repo) + "\\.", "repo", None, 7):
            changed = replace(events[0], payload_json=event_payload_json({**first, "project_root": root}))
            with self.subTest(root=root), mock.patch.object(
                    self.memory, "work_events", return_value=[changed, *events[1:]]):
                got = self.go()
                self.refused("repo", got)
                self.assertEqual("the project folder is not one real local path", got.detail)

    def test_bad_boot_id_refused(self):
        self.live()
        for boot_id in (None, 7, ""):
            with self.subTest(boot_id=boot_id):
                got = self.go(boot_id=boot_id)
                self.refused("input", got)
                self.assertEqual("invalid boot id", got.detail)

    def test_odd_parts_never_raise(self):
        self.live()
        for changes in ({"clock": None}, {"notify": 7}, {"answer": "yes"}, {"halt": 1}):
            with self.subTest(changes=changes):
                self.assertIs(Refusal, type(self.go(**changes)))
        self.assertEqual("unavailable", work_live_finish.finish(
            None, RUN, briefs=self.briefs, deliveries=self.out, scratch=self.tmp, boot_id="b", clock=None,
            notify=None, how_to_run=()).code)


class BriefTests(LiveCase):
    def test_missing_brief_needs_input(self):
        self.live(store=False)
        self.needs_input("the brief file is missing", self.go())
        self.checks.assert_not_called()

    def test_missing_brief_after_a_restart_needs_input(self):
        self.live(store=False)
        self.assertEqual([RUN], self.core.recover_project_runs("next", now=self.now))
        self.needs_input("the brief file is missing", self.go())

    def test_missing_brief_after_the_yes_does_not_end_the_run(self):
        self.live(to=RunState.INTEGRATING, store=False)
        self.refused("brief", self.go(), RunState.INTEGRATING)
        work_brief_store.write_brief(self.briefs, ITEM, self.brief, brief_hash(self.brief))
        self.done(self.go())

    def test_missing_brief_keeps_the_other_refusals(self):
        self.live(store=False)
        with mock.patch.object(self.core, "execution_gate", return_value=False):
            self.refused("policy", self.go())
        self.go()
        self.assertEqual("wrong_state", self.go().code)

    def test_missing_brief_leaves_a_run_that_was_stopped_alone(self):
        self.live(store=False)
        self.refused("stopped", self.go(halt=lambda seconds: "lost"))

    def test_briefs_folder_that_goes_away_after_the_look_does_not_end_the_run(self):
        self.live()
        away, read = self.scratch / "away", work_brief_store.read_brief_state

        def late(*args):
            self.briefs.rename(away)
            return read(*args)

        with mock.patch.object(work_brief_store, "read_brief_state", late):
            got = self.go()
        self.refused("input", got)
        self.assertEqual("briefs is not a plain local folder", got.detail)
        away.rename(self.briefs)
        self.done(self.go())

    def test_broken_brief_does_not_end_the_run(self):
        self.live()
        self.file.write_bytes(b"{")
        self.refused("brief", self.go())
        work_brief_store.write_brief(self.briefs, ITEM, self.brief, brief_hash(self.brief), replace=True)
        self.done(self.go())

    def test_brief_that_breaks_after_the_look_is_refused(self):
        self.live()
        with mock.patch.object(work_live_finish.work_intake, "_read_brief", side_effect=[self.brief, None]):
            self.refused("brief", self.go())

    def test_brief_behind_a_link_is_refused(self):
        self.live()
        elsewhere = self.briefs / "elsewhere"
        self.file.parent.rename(elsewhere)
        _winapi.CreateJunction(str(elsewhere), str(self.file.parent))
        self.addCleanup(os.rmdir, self.file.parent)
        self.assertTrue(self.file.is_file())
        self.refused("brief", self.go())

    def test_folder_that_was_away_for_one_look_does_not_end_the_run(self):
        self.live()
        real, away, looks = work_brief_store.read_brief_state, self.scratch / "away", []

        def look(*args):
            looks.append(args)
            if len(looks) > 1:
                return real(*args)
            self.briefs.rename(away)
            try:
                return real(*args)
            finally:
                away.rename(self.briefs)

        with mock.patch.object(work_brief_store, "read_brief_state", look):
            self.done(self.go())
        self.assertEqual(2, len(looks))

    def test_folder_that_is_away_for_every_look_does_not_end_the_run(self):
        real = work_brief_store.read_brief_state
        for name in ("briefs", "folder of the files"):
            with self.subTest(name):
                self.setUp()
                self.live()
                away = self.scratch / "away"
                folder = self.briefs if name == "briefs" else self.file.parent

                def look(*args, folder=folder, away=away):
                    folder.rename(away)
                    try:
                        return real(*args)
                    finally:
                        away.rename(folder)

                with mock.patch.object(work_brief_store, "read_brief_state", look):
                    self.refused("brief", self.go())
                self.done(self.go())

    def test_folder_that_goes_away_at_the_listing_does_not_end_the_run(self):
        self.live()
        real = os.listdir
        for gone in (self.briefs, self.file.parent):
            def listing(path=".", *, gone=gone):
                if gone in (Path(path), *Path(path).parents):
                    raise FileNotFoundError(path)
                return real(path)

            with self.subTest(gone=gone), mock.patch.object(os, "listdir", listing), \
                    mock.patch.object(work_brief_store, "read_brief_state", return_value="missing"):
                self.refused("input", self.go())
        self.done(self.go())

    def test_another_brief_is_refused(self):
        self.live(store=False)
        for other in (replace(self.brief, goal="another"), replace(self.brief, target_location=str(self.out))):
            with self.subTest(goal=other.goal):
                work_brief_store.write_brief(self.briefs, ITEM, other, brief_hash(other), replace=True)
                self.refused("brief", self.go())

    def test_other_name_of_the_target_folder_is_the_same_brief(self):
        self.live(store=False)
        other = replace(self.brief, target_location=str(self.repo).upper())
        work_brief_store.write_brief(self.briefs, ITEM, other, brief_hash(other))
        self.done(self.go())

    def test_briefs_subfolder_that_goes_away_after_the_read_does_not_end_the_run(self):
        self.live()
        folder, away = self.file.parent, self.scratch / "away"
        real = work_brief_store.read_brief_state

        def read(*args):
            folder.rename(away)
            return real(*args)

        with mock.patch.object(work_brief_store, "read_brief_state", read):
            got = self.go()
        self.refused("input", got)
        self.assertIn("briefs is not a plain local folder", got.detail)
        away.rename(folder)
        self.done(self.go())


class ApprovalTests(LiveCase):
    def test_missing_or_old_approval_needs_input(self):
        self.live()
        self.now = base.NOW + 25 * base.HOUR
        self.needs_input("the approval is expired", self.go())
        self.setUp()
        self.live()
        with mock.patch.object(self.core, "project_approval_refusal", return_value="no approval"):
            self.needs_input("no approval", self.go())
        self.checks.assert_not_called()

    def test_read_back_is_not_the_operators_yes(self):
        ready = self.ready

        def read_back(brief, **given):
            ready(brief, **{**given, "approval": {**given["approval"], "approver": "readback"}})

        with mock.patch.object(self, "ready", read_back):
            self.live()
        self.assertIsNone(self.core.project_approval_refusal(RUN, at=self.now))
        self.needs_input("the approval is not the operator's", self.go())

    def on_page_check(self, action):
        """Run ``action`` while the check of the page runs, after ``finish_run`` asked everything."""
        def check(argv, **given):
            action()
            return passed(argv, **given)

        self.page_checks.side_effect = check

    def test_approval_that_ends_during_the_page_checks_delivers_nothing(self):
        self.live()
        end = base.NOW + 24 * base.HOUR
        self.now = end - base.HOUR / 3600
        self.on_page_check(lambda: setattr(self, "now", end))
        got = self.go()
        self.refused("not_delivered", got, RunState.INTEGRATING)
        self.assertIn("the approval is expired", got.detail)

    def test_approval_that_changes_during_the_page_checks_delivers_nothing(self):
        self.live()
        real, changed = self.core.project_approval_refusal, []
        self.on_page_check(lambda: changed.append(1))
        with mock.patch.object(self.core, "project_approval_refusal",
                               lambda *args, **given: "withdrawn" if changed else real(*args, **given)):
            got = self.go()
        self.refused("not_delivered", got, RunState.INTEGRATING)
        self.assertIn("withdrawn", got.detail)
        self.done(self.go())  # the claim was given back

    def test_clock_that_goes_back_does_not_make_the_approval_younger(self):
        self.live()
        real, asked = self.core.project_approval_refusal, []
        self.on_page_check(lambda: setattr(self, "now", base.NOW))

        def approval(run_id, *, at):
            asked.append((at, self.memory.latest_work_run(run_id).updated_at, self.page_checks.call_count))
            return real(run_id, at=at)

        with mock.patch.object(self.core, "project_approval_refusal", approval):
            self.done(self.go())
        at, updated, checks = asked[-1]
        self.assertEqual(2, checks)  # asked after the last check
        self.assertGreater(updated, base.NOW)
        self.assertEqual(updated, at)

    def test_time_that_the_run_recorded_is_never_taken_back(self):
        """The approval ends right before the claim is recorded and the clock goes back after it."""
        self.live()
        end = base.NOW + 24 * base.HOUR

        real = work_live_finish._Call._move

        def move(call, run, state, *args, **given):
            if state is RunState.INTEGRATING:
                self.now = end
            return real(call, run, state, *args, **given)

        self.on_page_check(lambda: setattr(self, "now", base.NOW))
        with mock.patch.object(work_live_finish._Call, "_move", move):
            got = self.go()
        self.refused("not_delivered", got, RunState.INTEGRATING)
        self.assertIn("the approval is expired", got.detail)
        self.assertGreaterEqual(max(event.at for event in self.memory.work_events(RUN)), end)
        # the next call has only the record of the run to know that time from
        self.assertEqual(base.NOW, self.now)
        got = self.go()
        self.assertIs(RunState.FAILED, getattr(got, "state", got))
        self.assertIs(RunState.FAILED, self.state())
        self.assertEqual([], list(self.out.iterdir()))

    def test_clock_that_fails_at_the_last_look_gives_the_claim_back(self):
        self.live()
        broken = []
        self.on_page_check(lambda: broken.append(1) if self.page_checks.call_count == 2 else None)
        got = self.go(clock=lambda: broken.pop() if broken else self.now)
        self.refused("not_delivered", got, RunState.INTEGRATING)
        self.assertIn("TypeError", got.detail)
        self.done(self.go())

    def test_run_that_is_cancelled_or_paused_during_the_page_checks_delivers_nothing(self):
        for to in (RunState.CANCELLED, RunState.PAUSED, RunState.INTERRUPTED):
            with self.subTest(to=to):
                self.setUp()
                self.live()
                self.on_page_check(lambda: self.page_checks.call_count == 2 and (
                    self.core.advance_project_run(RUN, to, boot_id="ui", at=self.now)))
                got = self.go()
                self.refused("not_delivered", got, to)
                self.assertIn(to.value, got.detail)

    def at_the_last_halt(self, action):
        """A ``halt`` that runs ``action`` once, at the last question before the delivery."""
        done = []

        def halt(seconds):
            if self.page_checks.call_count == 2 and seconds == 0.0 and not done:
                done.append(action())

        return halt

    def test_approval_that_ends_during_the_last_halt_delivers_nothing(self):
        self.live()
        end = base.NOW + 24 * base.HOUR
        self.now = end - base.HOUR / 3600
        got = self.go(halt=self.at_the_last_halt(lambda: setattr(self, "now", end)))
        self.refused("not_delivered", got, RunState.INTEGRATING)
        self.assertIn("the approval is expired", got.detail)

    def test_run_that_is_cancelled_or_paused_during_the_last_halt_delivers_nothing(self):
        for to in (RunState.CANCELLED, RunState.PAUSED):
            with self.subTest(to=to):
                self.setUp()
                self.live()
                got = self.go(halt=self.at_the_last_halt(
                    lambda: self.core.advance_project_run(RUN, to, boot_id="ui", at=self.now)))
                self.refused("not_delivered", got, to)
                self.assertIn(to.value, got.detail)

    def test_run_that_is_cancelled_or_paused_during_the_last_approval_delivers_nothing(self):
        for to in (RunState.CANCELLED, RunState.PAUSED):
            with self.subTest(to=to):
                self.setUp()
                self.live()
                real = self.core.project_approval_refusal

                def approval(run_id, *, at, to=to, real=real):
                    got = real(run_id, at=at)
                    if self.page_checks.call_count == 2 and self.state() is RunState.INTEGRATING:
                        self.core.advance_project_run(RUN, to, boot_id="ui", at=self.now)
                    return got

                with mock.patch.object(self.core, "project_approval_refusal", approval):
                    got = self.go()
                self.refused("not_delivered", got, to)
                self.assertIn(to.value, got.detail)

    def test_approval_is_the_last_question_before_the_delivery(self):
        self.live()
        real, looked, asked = self.core.project_approval_refusal, os.path.lexists, []

        def note(name, call):
            return lambda *args, **given: asked.append(name) or call(*args, **given)

        with mock.patch.object(self.core, "project_approval_refusal", note("approval", real)), \
                mock.patch.object(work_live_finish.os.path, "lexists", note("place", looked)), \
                mock.patch.object(work_deliver, "publish", note("publish", work_deliver.publish)):
            self.done(self.go(halt=note("halt", lambda seconds: None)))
        self.assertEqual(["halt", "approval", "place"], asked[:asked.index("publish")][-3:])

    def test_clock_that_keeps_failing_still_gives_the_claim_back(self):
        def raises():
            raise OSError("no clock")

        for name, bad in (("raises", raises), ("None", lambda: None),
                          ("no zone", lambda: base.NOW.replace(tzinfo=None))):
            with self.subTest(name):
                self.setUp()
                self.live()
                got = self.go(clock=lambda bad=bad: bad() if self.page_checks.call_count == 2 else self.now)
                self.refused("not_delivered", got, RunState.INTEGRATING)
                times = [event.at for event in self.memory.work_events(RUN)]
                self.assertEqual(sorted(times), times)
                self.done(self.go())

    def test_clock_that_fails_after_the_delivery_is_not_hidden(self):
        self.live(to=RunState.INTEGRATING)
        bad = []
        real = work_deliver.publish
        with mock.patch.object(work_deliver, "publish",
                               lambda *args, **given: (real(*args, **given), bad.append(1))[0]):
            got = self.go(clock=lambda: None if bad else self.now)
        self.assertEqual("unavailable", got.code)
        self.assertIs(RunState.INTEGRATING, self.state())
        self.done(self.go())  # the first delivery is found again

    def test_clock_that_is_none_is_refused_as_input(self):
        self.live()
        self.refused("input", self.go(clock=None))


class DeliveryTests(LiveCase):
    def test_existing_foreign_folder_refused(self):
        self.live()
        self.dest.mkdir()
        (self.dest / "mine.txt").write_text("mine", encoding="utf-8")
        got = self.go()
        self.assertEqual("not_delivered", got.code)
        self.assertIn("destination_exists", got.detail)
        self.assertEqual(["mine.txt"], [path.name for path in self.dest.iterdir()])
        self.assertIs(RunState.INTEGRATING, self.state())

    def plant(self, folder, last="", result=True, commit=None):
        """A folder that looks like a delivery of the commit and that no run wrote."""
        folder.mkdir()
        if result:
            (folder / work_deliver.RESULT).mkdir()
        (folder / work_deliver.PAGE).write_text(
            f"{work_deliver._HEADER}{commit or self.commit}\n\n{last}", encoding="utf-8", newline="\n")

    def own_line(self, run_id=RUN):
        return f"  {getattr(work_live_finish, '_PAGE_RUN', '')}{run_id}\n"

    def test_place_that_is_taken_is_never_this_runs_delivery(self):
        self.live(to=RunState.INTEGRATING)
        real = self.scratch / "real"
        self.plant(real)
        for name, plant, remove in (
                ("empty result", lambda: self.plant(self.dest), shutil.rmtree),
                ("names the run", lambda: self.plant(self.dest, self.own_line()), shutil.rmtree),
                ("no result", lambda: self.plant(self.dest, result=False), shutil.rmtree),
                ("file", lambda: self.dest.write_text("x", encoding="utf-8"), os.unlink),
                ("junction", lambda: _winapi.CreateJunction(str(real), str(self.dest)), os.rmdir)):
            with self.subTest(name), mock.patch.object(work_deliver, "prepare") as prepare:
                plant()
                got = self.go()
                remove(self.dest)
                self.refused("not_delivered", got, RunState.INTEGRATING)
                self.assertIn("destination_exists", got.detail)
                prepare.assert_not_called()
        self.done(self.go())

    def test_folder_that_appears_during_the_page_checks_is_refused(self):
        self.live(base.ADD)

        def check(argv, **given):
            self.plant(self.dest)
            return passed(argv, **given)

        self.page_checks.side_effect = check
        got = self.go()
        self.assertEqual("not_delivered", got.code)
        self.assertIn("destination_exists", got.detail)
        self.assertEqual([], list((self.dest / work_deliver.RESULT).iterdir()))
        self.assertNotIn("claimed", [each.get("delivery") for each in self.payloads()])

    def test_neg_folder_that_appears_after_the_preparation_claims_nothing(self):
        self.live()
        real = work_deliver.prepare

        def prepare(*args, **given):
            prepared = real(*args, **given)
            self.dest.mkdir()
            return prepared

        with mock.patch.object(work_deliver, "prepare", prepare):
            got = self.go()
        self.dest.rmdir()
        self.assertIn("destination_exists", got.detail)
        self.refused("not_delivered", got, RunState.INTEGRATING)
        self.assertNotIn("claimed", [each.get("delivery") for each in self.payloads()])

    def test_neg_clock_that_fails_after_a_refused_rename_gives_the_claim_back(self):
        self.live()
        real, broken = work_deliver.publish, []

        def clock():
            if broken:
                raise OSError("no clock")
            return self.now

        def publish(prepared):  # another folder is there between the claim and the rename
            self.dest.mkdir()
            broken.append(True)
            return real(prepared)

        with mock.patch.object(work_deliver, "publish", publish):
            got = self.go(clock=clock)
        self.dest.rmdir()
        self.assertIn("destination_exists", got.detail)
        self.refused("not_delivered", got, RunState.INTEGRATING)
        self.assertEqual(["claimed", "not_delivered"],
                         [each["delivery"] for each in self.payloads() if "delivery" in each])
        self.done(self.go())

    def test_folder_that_appears_after_the_last_look_is_not_done(self):
        for name, last, commit in (("no run", "", None), ("run -2", self.own_line(f"{RUN}-2"), None),
                                   ("other run", self.own_line("item-" + "f" * 16), None),
                                   ("not the last line", self.own_line() + "  more\n", None),
                                   ("other commit", self.own_line(), "0" * 40)):
            with self.subTest(name):
                self.setUp()
                self.live()
                real = work_deliver.publish

                def publish(*args, last=last, real=real, commit=commit, **given):
                    self.plant(self.dest, "x\n" + last, commit=commit)
                    return real(*args, **given)

                with mock.patch.object(work_deliver, "publish", publish):
                    got = self.go()
                self.assertEqual("not_delivered", getattr(got, "code", got))
                self.assertIn("destination_exists", got.detail)
                self.assertEqual([], list((self.dest / work_deliver.RESULT).iterdir()))
                shutil.rmtree(self.dest)
                self.done(self.go())  # the claim was given back

    def test_delivery_that_cannot_be_read_back_is_unknown(self):
        self.live(to=RunState.INTEGRATING)
        real, kept = work_deliver.publish, self.scratch / "kept"

        def publish(*args, **given):
            got = real(*args, **given)
            got.page.rename(kept)
            return got

        with mock.patch.object(work_deliver, "publish", publish):
            self.assertEqual("delivery_unknown", getattr(self.go(), "code", "done"))
        self.assertIs(RunState.INTEGRATING, self.state())
        kept.rename(self.dest / work_deliver.PAGE)
        self.done(self.go())

    def test_place_is_looked_at_before_the_checks(self):
        self.live(to=RunState.INTEGRATING)
        self.plant(self.dest, "x\n" + self.own_line())
        self.page_checks.side_effect = Died  # a death here would leave the claim open
        got = self.go()
        self.assertEqual("not_delivered", got.code)
        self.assertIn("destination_exists", got.detail)
        self.page_checks.assert_not_called()
        shutil.rmtree(self.dest)
        self.page_checks.side_effect = passed
        self.done(self.go())

    def test_recovery_reads_commit_and_run_from_one_page(self):
        self.live(to=RunState.INTEGRATING)
        self.die_after_delivery()
        page = self.dest / work_deliver.PAGE
        whole = page.read_bytes()

        def swap(path, *args, **given):  # after every check that comes before the page is opened
            page.write_bytes(whole.replace(self.commit.encode(), b"0" * 40))
            return open(path, *args, **given)

        with mock.patch.object(work_deliver, "open", swap, create=True):
            self.assertEqual("delivery_unknown", getattr(self.go(), "code", "done"))
        page.write_bytes(whole)
        opened = []

        def note(path, *args, **given):
            opened.append(Path(path))
            return open(path, *args, **given)

        with mock.patch.object(work_deliver, "open", note, create=True), \
                mock.patch.object(work_live_finish, "open", note, create=True):
            self.done(self.go())
        self.assertEqual([page], opened)  # commit and run come from one handle

    def marks(self):
        return [each["delivery"] for each in self.payloads() if "delivery" in each]

    def stands(self, code, got):
        """A refusal at a place where something stands; the run waits in INTEGRATING."""
        self.assertIs(Refusal, type(got), got)
        self.assertEqual(code, got.code, got)
        self.assertIs(RunState.INTEGRATING, self.state())
        self.assertEqual([self.dest], list(self.out.iterdir()))

    def settles(self):
        """The next call finds the delivery that is there and makes no second one."""
        with mock.patch.object(work_deliver, "publish") as publish:
            self.done(self.go())
        publish.assert_not_called()
        self.assertEqual(["claimed"], self.marks())

    def test_refusal_that_hides_this_runs_delivery_keeps_the_claim(self):
        self.live()
        real = work_deliver.publish

        def publish(prepared):
            real(prepared)
            return work_deliver.DeliverRefused("delivery_failed", "OSError: the drive is gone")

        with mock.patch.object(work_deliver, "publish", publish):
            got = self.go()
        self.stands("delivery_unknown", got)
        self.settles()

    def test_neg_refusal_at_a_place_that_cannot_be_read_keeps_the_claim(self):
        page, result = work_deliver.PAGE, work_deliver.RESULT
        for name, owner, call, part, error in (
                ("page held", work_deliver, "open", page, PermissionError),
                ("page", os, "lstat", page, PermissionError),
                ("result", os, "lstat", result, PermissionError),
                ("place", os, "lstat", "", PermissionError),
                ("page said to be missing", os, "lstat", page, FileNotFoundError),
                ("result said to be missing", os, "lstat", result, FileNotFoundError),
                ("place said to be missing", os, "lstat", "", FileNotFoundError)):
            with self.subTest(name):
                self.setUp()
                self.live()
                at = self.dest / part
                moved, rename, read = [], os.rename, getattr(owner, call, open)

                def late(source, target, *args, **given):
                    rename(source, target, *args, **given)
                    if Path(target) == self.dest:
                        moved.append(True)
                        raise OSError("the drive is gone")

                def broken(path, *args, **given):
                    if moved and at in (Path(path), *Path(path).parents):
                        raise error("no answer")
                    return read(path, *args, **given)

                with mock.patch.object(os, "rename", late), \
                        mock.patch.object(owner, call, broken, create=True):
                    got = self.go()
                    again = self.go()  # the claim is open now, and still nobody can say
                self.assertEqual([True], moved)
                self.stands("delivery_unknown", got)
                self.stands("delivery_unknown", again)
                self.settles()

    def test_neg_what_no_delivery_can_be_gives_the_claim_back(self):
        def oversize():
            self.plant(self.dest, self.own_line())  # this run's own words, one byte over the cap
            page = self.dest / work_deliver.PAGE
            whole = page.read_bytes()
            fill = b"x" * (work_deliver.MAX_PAGE + 1 - len(whole))
            page.write_bytes(whole.replace(b"\n\n", b"\n" + fill + b"\n"))
            self.assertEqual(work_deliver.MAX_PAGE + 1, page.stat().st_size)

        def folder_as_page():
            (self.dest / work_deliver.PAGE).mkdir(parents=True)
            (self.dest / work_deliver.RESULT).mkdir()

        def file_as_result():
            self.plant(self.dest, self.own_line(), result=False)
            (self.dest / work_deliver.RESULT).write_text("x", encoding="utf-8")

        for name, plant in (("file", lambda: self.dest.write_text("x", encoding="utf-8")),
                            ("no result", lambda: self.plant(self.dest, self.own_line(), result=False)),
                            ("oversize", oversize), ("folder as page", folder_as_page),
                            ("file as result", file_as_result)):
            with self.subTest(name):
                self.setUp()
                self.live()
                real = work_deliver.publish

                def publish(prepared, plant=plant, real=real):
                    plant()
                    return real(prepared)

                with mock.patch.object(work_deliver, "publish", publish):
                    got = self.go()
                self.stands("not_delivered", got)
                self.assertEqual(["claimed", "not_delivered"], self.marks())
                os.unlink(self.dest) if self.dest.is_file() else shutil.rmtree(self.dest)
                self.done(self.go())

    def test_neg_link_at_the_place_keeps_the_claim_until_it_is_gone(self):
        def place(there):
            _winapi.CreateJunction(str(there), str(self.dest))

        def page(there):
            self.plant(self.dest, self.own_line())
            os.remove(self.dest / work_deliver.PAGE)
            _winapi.CreateJunction(str(there), str(self.dest / work_deliver.PAGE))

        for name, plant, part in (("place", place, ""), ("page", page, work_deliver.PAGE)):
            with self.subTest(name):
                self.setUp()
                self.live()
                real, there = work_deliver.publish, self.scratch / "there"
                self.plant(there, self.own_line())

                def publish(prepared, plant=plant, there=there, real=real):
                    plant(there)
                    return real(prepared)

                with mock.patch.object(work_deliver, "publish", publish):
                    got = self.go()
                self.stands("delivery_unknown", got)
                self.stands("delivery_unknown", self.go())
                os.rmdir(self.dest / part)  # the link alone; what it names stays
                if part:
                    shutil.rmtree(self.dest)
                self.refused("not_delivered", self.go(), RunState.INTEGRATING)  # the empty place gives it back
                self.done(self.go())

    def test_recovery_takes_no_folder_inside_the_repo(self):
        self.live(to=RunState.INTEGRATING)
        with mock.patch.object(work_deliver, "publish", side_effect=Died), self.assertRaises(Died):
            self.go()
        self.core.recover_project_runs("boot-2", now=self.now)
        inside = self.repo / self.dest.name
        self.addCleanup(shutil.rmtree, inside)
        self.plant(inside, self.own_line())
        self.refused("delivery_unknown", self.go(deliveries=self.repo), RunState.INTEGRATING)

    def test_recovery_needs_the_page_to_name_this_run(self):
        self.live(to=RunState.INTEGRATING)
        self.die_after_delivery()
        page = self.dest / work_deliver.PAGE
        whole, own = page.read_bytes(), self.own_line().encode()
        cut = whole[:whole.rindex(own)] if own in whole else whole
        for name, text in (("no run", cut), ("run -2", cut + self.own_line(f"{RUN}-2").encode()),
                           ("other run", cut + self.own_line("item-" + "f" * 16).encode()),
                           ("not the last line", whole + b"  more\n"), ("cut short", whole[:-1]),
                           ("short page", whole[:whole.index(b"\n") + 1])):
            with self.subTest(name):
                page.write_bytes(text)
                self.assertEqual("delivery_unknown", getattr(self.go(), "code", "taken"))
        page.write_bytes(whole)
        self.done(self.go())

    def test_line_of_the_run_leaves_the_rules_for_how_to_run(self):
        self.live(to=RunState.INTEGRATING)
        for how in ((), ["python"], ("x",) * work_deliver.MAX_EXAMPLES, ("",), None):
            with self.subTest(how=how):
                got = self.go(how_to_run=how)
                self.refused("not_delivered", got, RunState.INTEGRATING)
                self.assertIn("bad_how_to_run", got.detail)
        self.done(self.go(how_to_run=("x",) * (work_deliver.MAX_EXAMPLES - 1)))
        page = (self.dest / work_deliver.PAGE).read_text(encoding="utf-8")
        self.assertTrue(page.endswith("\n" + self.own_line()), page[-200:])

    def test_delivery_inside_repo_refused(self):
        self.live()
        got = self.go(deliveries=self.repo)
        self.assertEqual("not_delivered", got.code)
        self.assertIn("inside_repo", got.detail)
        self.assertFalse((self.repo / self.dest.name).exists())
        self.done(self.go())  # the acceptance is recorded: the right folder and no answer are enough

    def test_stop_before_delivery_delivers_nothing(self):
        self.live()
        asked = []

        def halt(seconds):
            asked.append(seconds)
            return "stopped" if self.page_checks.call_count == 2 else None

        self.refused("not_delivered", self.go(halt=halt), RunState.INTEGRATING)
        self.assertEqual([60, 60, 0.0], asked[-3:])
        self.done(self.go())

    def test_stop_reaches_the_finish_run_itself(self):
        self.live()
        self.refused("stopped", self.go(halt=lambda seconds: "lost"))
        self.page_checks.assert_not_called()

    def test_stop_before_a_check_of_the_page_runs_none(self):
        self.live(to=RunState.INTEGRATING)
        with mock.patch.object(work_live_finish.stage_git, "export_commit",
                               side_effect=lambda *args: setattr(self, "exported", True) or self.tmp):
            got = self.go(halt=lambda seconds: "stopped" if hasattr(self, "exported") else None)
        self.refused("not_delivered", got, RunState.INTEGRATING)
        self.page_checks.assert_not_called()

    def test_check_that_does_not_pass_again_delivers_nothing(self):
        ok = passed(("python",))
        for result, why in ((replace(ok, exit_code=1), "example 2 did not"),
                            (replace(ok, exit_code=None), "example 2 did not"),
                            (replace(ok, timed_out=True), "example 2 did not"),
                            (replace(ok, truncated=True), "example 2 did not"),
                            (CheckRefused("not_a_test_run"), "example 2: not_a_test_run"),
                            (OSError("full"), "OSError")):
            with self.subTest(result=str(result)[:80]):
                self.setUp()
                self.live()
                self.page_checks.side_effect = [ok, result]
                got = self.go()
                self.refused("not_delivered", got, RunState.INTEGRATING)
                self.assertIn(why, got.detail)
                self.page_checks.side_effect = passed
                self.done(self.go())  # the claim was given back

    def test_linked_place_is_no_earlier_delivery(self):
        self.live(to=RunState.INTEGRATING)
        self.die_after_delivery()
        with mock.patch.object(work_deliver, "_exists_unlinked",
                               side_effect=work_deliver.DeliverRefused("linked_path", "x")):
            self.assertEqual("delivery_unknown", self.go().code)
        self.assertIs(RunState.INTEGRATING, self.state())

    def die_after_delivery(self):
        real = work_deliver.publish

        def publish(*args, **given):
            self.assertIs(work_deliver.Delivered, type(real(*args, **given)))
            raise Died

        with mock.patch.object(work_deliver, "publish", publish), self.assertRaises(Died):
            self.go()
        self.core.recover_project_runs("boot-2", now=self.now)

    def test_restart_finds_first_delivery(self):
        self.live()
        self.die_after_delivery()
        before = (self.dest / work_deliver.PAGE).stat().st_mtime_ns
        self.page_checks.reset_mock()
        with mock.patch.object(work_deliver, "prepare") as first, mock.patch.object(work_deliver, "publish") as again:
            self.done(self.go())
        first.assert_not_called()
        again.assert_not_called()
        self.page_checks.assert_not_called()
        self.assertEqual(before, (self.dest / work_deliver.PAGE).stat().st_mtime_ns)
        self.assertEqual([str(self.dest / work_deliver.PAGE)],
                         [p["delivered_to"] for p in self.payloads() if "delivered_to" in p])

    def test_other_commit_or_foreign_folder_is_no_earlier_delivery(self):
        self.live(to=RunState.INTEGRATING)
        self.die_after_delivery()
        page = self.dest / work_deliver.PAGE
        page.write_bytes(page.read_bytes().replace(self.commit.encode(), b"0" * 40))
        self.assertEqual("delivery_unknown", self.go().code)

    def test_death_before_the_delivery_gives_the_claim_back(self):
        self.live(to=RunState.INTEGRATING)
        with mock.patch.object(work_deliver, "publish", side_effect=OSError("gone")):
            self.assertEqual("delivery_unknown", self.go().code)
        self.refused("not_delivered", self.go(), RunState.INTEGRATING)
        self.done(self.go())

    def die_before_delivery(self):
        with mock.patch.object(work_deliver, "publish", side_effect=Died), self.assertRaises(Died):
            self.go()
        self.assertEqual([], list(self.out.iterdir()))
        self.core.recover_project_runs("boot-2", now=self.now)

    def test_death_during_the_page_checks_delivers_at_the_next_try(self):
        for number in (1, 2):
            with self.subTest(number=number):
                self.setUp()
                self.live()
                self.page_checks.side_effect = [mock.DEFAULT] * (number - 1) + [Died]
                self.page_checks.return_value = passed(("python",))
                with self.assertRaises(Died):
                    self.go()
                self.core.recover_project_runs("boot-2", now=self.now)
                self.page_checks.side_effect = passed
                self.assertNotIn("claimed", [each.get("delivery") for each in self.payloads()])
                self.done(self.go())

    def test_claim_that_is_given_back_needs_the_approval_again(self):
        self.live()
        self.die_before_delivery()
        self.now = base.NOW + 24 * base.HOUR
        self.refused("not_delivered", self.go(), RunState.INTEGRATING)
        self.go()
        self.assertIs(RunState.FAILED, self.state())
        self.assertEqual([], list(self.out.iterdir()))

    def test_place_that_is_not_plainly_absent_stays_unknown(self):
        self.live(to=RunState.INTEGRATING)
        self.die_before_delivery()
        real, lost = self.scratch / "real", self.scratch / "lost"
        real.mkdir()
        lost.mkdir()

        def dangling():
            _winapi.CreateJunction(str(lost), str(self.dest))
            lost.rmdir()

        for name, plant, remove in (
                ("file", lambda: self.dest.write_text("x", encoding="utf-8"), os.unlink),
                ("empty folder", self.dest.mkdir, os.rmdir),
                ("link", lambda: _winapi.CreateJunction(str(real), str(self.dest)), os.rmdir),
                ("link to nothing", dangling, os.rmdir)):
            with self.subTest(name):
                plant()
                got = self.go()
                remove(self.dest)
                self.refused("delivery_unknown", got, RunState.INTEGRATING)
        self.dest.mkdir()
        with mock.patch.object(work_deliver, "_exists_unlinked", return_value=False):
            got = self.go()  # the look-up finds nothing, but the folder still lists the name
        self.dest.rmdir()
        self.refused("delivery_unknown", got, RunState.INTEGRATING)
        self.refused("not_delivered", self.go(), RunState.INTEGRATING)
        self.done(self.go())

    def test_parent_that_cannot_be_read_stays_unknown(self):
        self.live(to=RunState.INTEGRATING)
        self.die_before_delivery()
        real = os.listdir
        for error in (PermissionError, FileNotFoundError):
            def listing(path=".", *, error=error):
                if os.path.normcase(os.fspath(path)) == os.path.normcase(str(self.out)):
                    raise error(path)
                return real(path)

            with self.subTest(error=error.__name__):
                with mock.patch.object(os, "listdir", listing):
                    got = self.go()
                self.refused("delivery_unknown", got, RunState.INTEGRATING)
        self.refused("not_delivered", self.go(), RunState.INTEGRATING)

    def test_place_in_another_folder_than_the_stored_one_stays_unknown(self):
        self.live(to=RunState.INTEGRATING)
        self.die_before_delivery()
        other, first = self.scratch / "other", self.scratch / "first"
        other.mkdir()
        self.refused("delivery_unknown", self.go(deliveries=other), RunState.INTEGRATING)
        self.assertEqual([], list(other.iterdir()))
        self.out.rename(first)  # the same path, but not the folder that the claim names
        self.out.mkdir()
        self.refused("delivery_unknown", self.go(), RunState.INTEGRATING)
        self.out.rmdir()
        first.rename(self.out)
        self.refused("not_delivered", self.go(deliveries=str(self.out).upper()), RunState.INTEGRATING)
        self.done(self.go())

    def test_delivers_once_to_new_folder(self):
        self.live()
        self.done(self.go())
        self.assertEqual("wrong_state", self.go().code)
        self.assertEqual([self.dest], list(self.out.iterdir()))
        self.assertEqual([], list(self.tmp.iterdir()))
        page = (self.dest / work_deliver.PAGE).read_text(encoding="utf-8")
        self.assertIn(self.commit, page)
        self.assertIn("track expenses", page)
        self.assertEqual([str(self.dest / work_deliver.PAGE)],
                         [p["delivered_to"] for p in self.payloads() if "delivered_to" in p])

    def test_second_run_of_the_item_has_its_own_folder(self):
        self.assertIsNotNone(work_live_finish._RUN.fullmatch(f"{RUN}-2"))
        live = work_live_finish._Live(None, f"{RUN}-2", None, self.out, *[None] * 7)
        self.assertEqual(f"repo-teslim-{RUN}-2", live._place(str(self.repo)).name)

    def test_page_gets_the_checks_run_again_on_the_commit(self):
        self.live(base.ADD, base.LOOK, base.LIST)
        self.assertEqual((2,), self.waiting(self.go()))
        with mock.patch.object(work_deliver, "prepare", wraps=work_deliver.prepare) as prepare:
            self.done(self.go(answer=self.yes(2)))
        argv = ("python", "-m", "unittest", "tests.test_good")
        self.assertEqual(((argv, passed(argv)), (None, None), (argv, passed(argv))),
                         prepare.call_args.kwargs["checks"])
        for call in self.page_checks.call_args_list:
            self.assertEqual((60, 4096, False), tuple(
                call.kwargs[key] for key in ("timeout_s", "output_cap", "jarvis_repo")))
            self.assertIn(self.tmp, Path(call.kwargs["stage"]).parents)


class LockTests(LiveCase):
    """What stands beside the place and in the claim when a call is refused, dies or meets another."""

    def prepared(self, action):
        """Run ``action`` right after the slow part, before the lock is taken."""
        real = work_deliver.prepare

        def prepare(*args, **given):
            got = real(*args, **given)
            self.assertIs(work_deliver.Prepared, type(got))
            action()
            return got

        return mock.patch.object(work_deliver, "prepare", prepare)

    def marks(self):
        return [each["delivery"] for each in self.payloads() if "delivery" in each]

    def test_neg_a_second_caller_during_the_delivery_is_busy(self):
        for name, owner, marks in (("before the claim", work_live_finish._Live, []),
                                   ("before the rename", work_deliver, ["claimed"])):
            with self.subTest(name):
                self.setUp()
                self.live(to=RunState.INTEGRATING)
                step = "_last_look" if owner is work_live_finish._Live else "publish"
                real, second = getattr(owner, step), []

                def meet(*args, real=real, second=second, **given):
                    before = sorted(self.out.iterdir())
                    second.append((self.go(), self.marks(), before == sorted(self.out.iterdir())))
                    return real(*args, **given)

                with mock.patch.object(owner, step, meet):
                    self.done(self.go())
                [(got, seen, untouched)] = second
                self.assertEqual("busy", getattr(got, "code", got))
                self.assertEqual(marks, seen)
                self.assertTrue(untouched)
                self.assertEqual(["claimed"], self.marks())

    def test_neg_an_approval_that_ends_during_the_export_delivers_nothing(self):
        self.live()
        with self.prepared(lambda: setattr(self, "now", base.NOW + 24 * base.HOUR)):
            got = self.go()
        self.refused("not_delivered", got, RunState.INTEGRATING)
        self.assertIn("the approval is expired", got.detail)
        self.assertEqual([], self.marks())

    def test_neg_a_stop_during_the_export_delivers_nothing(self):
        self.live()
        stop = []
        with self.prepared(lambda: stop.append(1)):
            got = self.go(halt=lambda seconds: "stopped" if stop else None)
        self.refused("not_delivered", got, RunState.INTEGRATING)
        self.assertIn("the caller stopped", got.detail)
        self.assertEqual([], self.marks())
        self.done(self.go())

    def test_neg_nothing_is_left_beside_the_place_after_a_refusal(self):
        def taken():
            self.dest.mkdir()

        def cancelled():
            self.core.advance_project_run(RUN, RunState.CANCELLED, boot_id="ui", at=self.now)

        def ended():
            self.now = base.NOW + 24 * base.HOUR

        for action, left in ((taken, True), (cancelled, False), (ended, False)):
            with self.subTest(action.__name__):
                self.setUp()
                self.live(to=RunState.INTEGRATING)
                seen = []
                with self.prepared(lambda: (seen.extend(self.out.iterdir()), action())):
                    got = self.go()
                self.assertEqual("not_delivered", getattr(got, "code", got))
                self.assertEqual(1, len(seen))  # it was built beside the place
                self.assertEqual([self.dest] if left else [], list(self.out.iterdir()))
                self.assertEqual([], self.marks())
        with self.subTest("busy"):
            self.setUp()
            self.live(to=RunState.INTEGRATING)
            lock = self.out / f".teslim-{RUN}"
            with work_live_finish.n6_lease._locked(lock) as alone:
                self.assertTrue(alone)
                self.assertEqual("busy", getattr(self.go(), "code", "done"))
                self.assertEqual([f"{lock.name}.lock"], [each.name for each in self.out.iterdir()])
            self.assertEqual([], self.marks())
            self.done(self.go())

    def test_neg_an_unknown_page_stays_unknown(self):
        self.live(to=RunState.INTEGRATING)
        DeliveryTests.die_after_delivery(self)
        page = self.dest / work_deliver.PAGE
        whole = page.read_bytes()
        page.write_bytes(b"something else")
        for _ in range(2):
            self.assertEqual("delivery_unknown", getattr(self.go(), "code", "done"))
        self.assertEqual(b"something else", page.read_bytes())
        self.assertEqual(["claimed"], self.marks())
        page.write_bytes(whole)
        self.done(self.go())

    def test_a_death_after_the_claim_and_before_the_rename_delivers_later(self):
        self.live(to=RunState.INTEGRATING)
        with mock.patch.object(work_deliver, "discard"):  # a dead process takes nothing away
            with mock.patch.object(work_deliver, "publish", side_effect=Died), self.assertRaises(Died):
                self.go()
        [left] = self.out.iterdir()
        self.assertEqual(["claimed"], self.marks())
        self.core.recover_project_runs("boot-2", now=self.now)
        self.assertEqual("not_delivered", getattr(self.go(), "code", "done"))
        self.assertEqual(["claimed", "not_delivered"], self.marks())
        self.assertIs(Finished, type(self.go()))
        self.assertIs(RunState.DONE, self.state())
        self.assertEqual({left, self.dest}, set(self.out.iterdir()))
        self.assertEqual(["claimed", "not_delivered", "claimed"], self.marks())

    def test_a_death_after_the_rename_is_done(self):
        self.live(to=RunState.INTEGRATING)
        DeliveryTests.die_after_delivery(self)
        before = (self.dest / work_deliver.PAGE).stat().st_mtime_ns
        with mock.patch.object(work_deliver, "prepare") as prepare, \
                mock.patch.object(work_deliver, "publish") as publish:
            self.done(self.go())
        prepare.assert_not_called()
        publish.assert_not_called()
        self.assertEqual(before, (self.dest / work_deliver.PAGE).stat().st_mtime_ns)
        self.assertEqual(["claimed"], self.marks())

    def test_the_lock_of_a_dead_process_is_free(self):
        self.live(to=RunState.INTEGRATING)
        code = ("import pathlib, sys; from jarvis import n6_lease\n"
                "with n6_lease._locked(pathlib.Path(sys.argv[1])) as alone: print(alone, flush=True); sys.stdin.read()")
        child = subprocess.Popen(
            [sys.executable, "-c", code, str(self.out / f".teslim-{RUN}")], text=True,
            cwd=Path(work_live_finish.__file__).parents[1], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        try:
            self.assertEqual("True", child.stdout.readline().strip())
            self.assertEqual("busy", getattr(self.go(), "code", "done"))
            self.assertEqual([], self.marks())
        finally:
            child.kill()
            child.communicate()
        self.done(self.go())  # and the lock file is gone as well

    def test_open_claim_is_looked_up_only_under_the_lock(self):
        self.live(to=RunState.INTEGRATING)
        DeliveryTests.die_before_delivery(self)
        with work_live_finish.n6_lease._locked(self.out / f".teslim-{RUN}"), \
                mock.patch.object(work_live_finish._Live, "_delivered") as look:
            self.assertEqual("busy", getattr(self.go(), "code", "done"))
        look.assert_not_called()
        self.assertEqual(["claimed"], self.marks())

    def locks(self):
        """Note every lock file that is opened."""
        return mock.patch.object(
            work_live_finish.n6_lease, "_locked", wraps=work_live_finish.n6_lease._locked)

    def test_neg_an_open_claim_writes_no_lock_file_into_a_wrong_folder(self):
        self.live(to=RunState.INTEGRATING)
        DeliveryTests.die_before_delivery(self)
        other, first = self.scratch / "other", self.scratch / "first"
        other.mkdir()
        for name, folder in (("another folder", other), ("in the project", self.repo),
                             ("the project", self.repo.parent)):
            with self.subTest(name), self.locks() as locked:
                self.refused("delivery_unknown", self.go(deliveries=folder), RunState.INTEGRATING)
                locked.assert_not_called()
        with self.subTest("replaced"), self.locks() as locked:
            self.out.rename(first)
            self.out.mkdir()
            self.refused("delivery_unknown", self.go(), RunState.INTEGRATING)
            locked.assert_not_called()
        self.assertEqual(["claimed"], self.marks())

    def test_neg_a_project_folder_is_refused_before_the_lock_even_when_the_claim_names_it(self):
        self.live(to=RunState.INTEGRATING)
        DeliveryTests.die_before_delivery(self)
        refused = work_deliver.DeliverRefused("inside_repo", "in the project")
        with mock.patch.object(work_deliver, "_outside", side_effect=[None, refused, refused]), \
                self.locks() as locked:  # the first question is about the scratch
            self.refused("delivery_unknown", self.go(), RunState.INTEGRATING)
        locked.assert_not_called()

    def test_neg_a_passing_error_before_the_lock_gives_no_claim_back(self):
        self.live(to=RunState.INTEGRATING)
        DeliveryTests.die_before_delivery(self)
        # The scratch is fine, the first look at the place fails, the next one finds it empty.
        with mock.patch.object(work_deliver, "_outside", side_effect=[None, PermissionError, None]):
            self.refused("delivery_unknown", self.go(), RunState.INTEGRATING)
        self.assertEqual(["claimed"], self.marks())

    def test_deliveries_folder_that_moved_with_the_delivery_in_it_is_still_done(self):
        self.live(to=RunState.INTEGRATING)
        DeliveryTests.die_after_delivery(self)
        moved = self.scratch / "moved"
        self.out.rename(moved)
        with self.locks() as locked:
            self.assertIs(Finished, type(self.go(deliveries=moved)))
        locked.assert_not_called()
        self.assertIs(RunState.DONE, self.state())
        self.assertEqual([self.dest.name], [each.name for each in moved.iterdir()])

    def test_neg_a_place_that_the_other_caller_has_just_filled_is_busy(self):
        check = work_live_finish._Live._check_again

        def filled(live, *args):
            self.dest.mkdir()
            return check(live, *args)

        for name in ("before the checks", "during the checks"):
            with self.subTest(name):
                self.setUp()
                self.live(to=RunState.INTEGRATING)
                if name == "before the checks":
                    self.dest.mkdir()
                with work_live_finish.n6_lease._locked(self.out / f".teslim-{RUN}"), \
                        mock.patch.object(work_live_finish._Live, "_check_again", filled):
                    self.assertEqual("busy", getattr(self.go(), "code", "done"))
                self.assertEqual([], self.marks())

    def test_neg_another_refusal_keeps_its_reason_while_the_lock_is_held(self):
        self.live(to=RunState.INTEGRATING)
        failed = work_live_finish.Refusal("check_failed", "example 1 did not pass again")
        with work_live_finish.n6_lease._locked(self.out / f".teslim-{RUN}"), \
                mock.patch.object(work_live_finish._Live, "_check_again", return_value=failed):
            got = self.go()
        self.assertEqual("not_delivered", getattr(got, "code", "done"))
        self.assertEqual(failed.detail, got.detail)
        self.assertEqual([], self.marks())

    def test_taken_place_is_refused_when_nobody_holds_the_lock(self):
        self.live(to=RunState.INTEGRATING)
        self.dest.mkdir()
        lock = self.out / f".teslim-{RUN}.lock"
        with self.subTest("no lock file"), self.locks() as locked:
            self.assertEqual("not_delivered", getattr(self.go(), "code", "done"))
            locked.assert_not_called()  # nothing is written beside a folder of somebody else
        with self.subTest("the lock file of a dead process"):
            lock.touch()
            self.assertEqual("not_delivered", getattr(self.go(), "code", "done"))
            self.assertEqual([self.dest], list(self.out.iterdir()))
        with self.subTest("a lock file that is just being deleted"):
            lock.touch()
            with mock.patch.object(work_live_finish.n6_lease, "_locked", side_effect=PermissionError):
                got = self.go()
            self.assertEqual("not_delivered", getattr(got, "code", "done"))
            self.assertIn("destination_exists", got.detail)
        self.assertEqual([], self.marks())

    def test_deliveries_folder_that_is_replaced_before_the_claim_is_refused(self):
        self.live(to=RunState.INTEGRATING)
        real, first = work_deliver.prepare, self.scratch / "first"

        def prepare(*args, **given):
            self.out.rename(first)
            self.out.mkdir()
            return real(*args, **given)

        with mock.patch.object(work_deliver, "prepare", prepare):
            got = self.go()
        self.refused("not_delivered", got, RunState.INTEGRATING)
        self.assertIn("the deliveries folder was replaced", got.detail)
        self.assertEqual([], self.marks())
        self.done(self.go())

    def test_deliveries_folder_that_is_replaced_during_the_lookup_stays_unknown(self):
        self.live(to=RunState.INTEGRATING)
        DeliveryTests.die_before_delivery(self)
        home = work_live_finish._Live._home_id
        looks = []

        def home_id(live):
            looks.append(1)
            return home(live) if len(looks) == 1 else "another folder"

        with mock.patch.object(work_live_finish._Live, "_home_id", home_id):
            self.refused("delivery_unknown", self.go(), RunState.INTEGRATING)
        self.assertEqual(["claimed"], self.marks())

    def test_scratch_link_that_is_pointed_elsewhere_is_not_followed_again(self):
        self.live(to=RunState.INTEGRATING)
        one, two, link = (self.scratch / name for name in ("one", "two", "link"))
        for folder in (one, two):
            (folder / "temp").mkdir(parents=True)
        _winapi.CreateJunction(str(one), str(link))
        read, export, folders = work_brief_store.read_brief_state, work_live_finish.stage_git.export_commit, []

        def turn(*args):
            os.rmdir(link)
            _winapi.CreateJunction(str(two), str(link))
            return read(*args)

        def note(root, commit, folder):
            folders.append(Path(os.path.realpath(folder)))
            return export(root, commit, folder)

        with mock.patch.object(work_brief_store, "read_brief_state", turn), \
                mock.patch.object(work_live_finish.stage_git, "export_commit", note):
            self.done(self.go(scratch=link / "temp"))
        os.rmdir(link)
        self.assertIn(Path(os.path.realpath(one)), folders[0].parents)
        self.assertEqual([], [each for each in folders if Path(os.path.realpath(two)) in each.parents])


class AnswerTests(LiveCase):
    def test_accepted_numbers_are_those_of_all_cards(self):
        self.live(base.ADD, base.LOOK, replace(base.LOOK, text="the colours fit"))
        self.assertEqual((2, 3), self.waiting(self.go()))
        self.assertEqual((3,), self.waiting(self.go(answer=self.yes(2))))
        # only the last card: 2 is asked again
        self.assertEqual((2,), self.waiting(self.go(answer=self.yes(3))))
        self.assertEqual([], list(self.out.iterdir()))
        self.done(self.go(answer=self.yes(2, 3)))

    def test_refused_delivery_after_the_last_yes_needs_no_second_yes(self):
        self.live(base.ADD, base.LOOK)
        self.go()
        self.dest.mkdir()
        self.assertEqual("not_delivered", self.go(answer=self.yes(2)).code)
        self.dest.rmdir()
        self.assertEqual("already_accepted", self.go(answer=self.yes(2)).code)
        self.done(self.go())

    def test_place_of_the_receipt_is_the_page(self):
        self.live()
        receipts = []
        real = work_live_finish._Live._publish

        def publish(live, *args):
            receipts.append(real(live, *args))
            return receipts[-1]

        with mock.patch.object(work_live_finish._Live, "_publish", publish):
            self.done(self.go())
        self.assertEqual([Delivered(self.commit, str(self.dest / work_deliver.PAGE))], receipts)


del FinishCase


if __name__ == "__main__":
    unittest.main()
