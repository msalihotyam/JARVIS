"""AC2INTAKE1: one remaining-work item -> a run awaiting its plan card -> a building run with tasks."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from jarvis import work_intake
from jarvis.core import AgentCore
from jarvis.face.proposals import item_id
from jarvis.memory import SQLiteMemoryStore
from jarvis.registry import ToolRegistry
from jarvis.work_ledger import RunState, WorkLedgerError
from jarvis.work_provider import Refused, slice_steps
from tests.adversarial import HOSTILE_PATH_PARTS, each
from tests.test_work_clarify_dialog import REST
from tests.test_work_plan import example
from tests.test_work_planner import FakePlanner

BOOT = "0123456789abcdef"
NOW = datetime(2026, 10, 1, 9, tzinfo=timezone.utc)
ITEM = item_id({"part": "V2", "work": "tarif defteri", "status": "sırada", "tone": "wait"})
RUN = "item-" + ITEM
CLASSES = {key: example()[key] for key in ("connector_classes", "operation_classes")}
SLICE = example()["slices"][0]


class IntakeBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.db = self.dir / "x.db"
        self.memory = SQLiteMemoryStore(self.db)
        self.core = AgentCore(ToolRegistry(), self.memory)
        self.root = str(self.dir / "proj")
        self.brief_path = self.dir / "brief.json"
        self.report_path = self.dir / "out" / "report.json"
        self.now = NOW
        self.write_brief()

    def write_brief(self, **changes):
        self.brief_path.write_text(json.dumps({
            "goal": "tarif saklamak", "users": "ben", "platform": "Windows",
            "target_location": self.root, **REST, **changes}), encoding="utf-8")

    def plan(self, **changes):
        """A plan reply without declared action classes, so a new folder makes it small."""
        return json.dumps({**example(), "project_root": self.root, "connector_classes": [],
                           "operation_classes": [], **changes})

    def argv(self, mode, /, **changes):
        own = ({"--item": ITEM, "--brief": str(self.brief_path)} if mode == "intake"
               else {"--run": RUN, "--plan-hash": "0" * 64})
        pairs = {"--mode": mode, "--db": str(self.db), "--boot": BOOT,
                 "--report": str(self.report_path), **own,
                 **{"--" + key.replace("_", "-"): value for key, value in changes.items()}}
        return [part for pair in pairs.items() for part in pair]

    def run_main(self, argv, planner=None):
        """(exit code, report dict); every end must come from the closed list."""
        self.report_path.unlink(missing_ok=True)
        code = work_intake.main(argv, plan_model=planner, clock=lambda: self.now)
        lines = self.report_path.read_text(encoding="ascii").splitlines()
        self.assertEqual(1, len(lines))
        report = json.loads(lines[0])
        self.assertIn(report["end"], work_intake.ENDS)
        self.assertEqual(0 if report["end"] in ("awaiting_approval", "building") else 1, code)
        return report

    def intake(self, *replies, **changes):
        planner = FakePlanner(*(replies or [self.plan()]))
        report = self.run_main(self.argv("intake", **changes), planner)
        self.asked = len(planner.calls)
        return report

    def approve(self, plan_hash, **changes):
        return self.run_main(self.argv("approve", plan_hash=plan_hash, **changes))

    def state(self):
        return self.memory.latest_work_run(RUN).state

    def assertNoTasks(self):
        self.assertEqual((), tuple(self.memory.work_steps(RUN)))


class IntakeRefusalTests(IntakeBase):
    def test_large_plan_never_builds_without_a_card(self):
        report = self.intake(self.plan(**CLASSES))
        self.assertEqual(("awaiting_approval", "large"), (report["end"], report["plan_size"]))
        self.assertNotIn("session", report)
        self.assertIs(RunState.AWAITING_APPROVAL, self.state())
        self.assertNoTasks()
        with self.assertRaises(WorkLedgerError):
            self.core.advance_project_run(RUN, RunState.BUILDING, boot_id=BOOT, at=self.now)
        self.assertIs(RunState.AWAITING_APPROVAL, self.state())

    def test_small_plan_also_waits_for_its_approval(self):
        report = self.intake()
        self.assertEqual(("awaiting_approval", "small"), (report["end"], report["plan_size"]))
        self.assertIs(RunState.AWAITING_APPROVAL, self.state())
        self.assertNoTasks()

    def test_wrong_plan_hash_is_refused(self):
        good = self.intake()["plan_hash"]
        for wrong in ("0" * 64, good[:-1] + ("0" if good[-1] != "0" else "1")):
            with self.subTest(wrong=wrong):
                self.assertEqual({"end": "approval_refused"}, self.approve(wrong))
                self.assertIs(RunState.AWAITING_APPROVAL, self.state())
                self.assertNoTasks()
        self.assertEqual("building", self.approve(good)["end"])

    def test_expired_plan_is_refused(self):
        for expires_at in (int(NOW.timestamp()), int(NOW.timestamp()) - 1):
            with self.subTest(expires_at=expires_at):
                self.assertEqual({"end": "plan_expired"}, self.intake(self.plan(expires_at=expires_at)))
                self.assertIsNone(self.memory.latest_work_run(RUN))
        # nothing was taken, so the same item can come in again with a fresh plan
        report = self.intake(self.plan(expires_at=int(NOW.timestamp()) + 60))
        self.assertEqual("awaiting_approval", report["end"])
        self.now = NOW + timedelta(seconds=61)
        self.assertEqual({"end": "approval_refused"}, self.approve(report["plan_hash"]))
        self.assertIs(RunState.AWAITING_APPROVAL, self.state())
        self.assertNoTasks()

    def test_missing_target_folder_is_refused(self):
        a_file = self.dir / "file.txt"
        a_file.write_text("x", encoding="utf-8")
        for target in ("proj", ".", "\\\\server\\share\\proj", "//server/share/proj", "C:proj",
                       str(self.dir / "missing" / "proj"), str(a_file), str(a_file / "proj")):
            with self.subTest(target=target):
                self.write_brief(target_location=target)
                self.assertEqual({"end": "no_target"}, self.intake())
                self.assertEqual(0, self.asked)
                self.assertIsNone(self.memory.latest_work_run(RUN))

    def test_second_intake_of_one_item_is_refused(self):
        first = self.intake()
        for _ in range(2):  # while it waits, then while it builds
            self.assertEqual({"end": "already_taken"}, self.intake())
            self.assertEqual(0, self.asked)
            self.approve(first["plan_hash"])
        self.assertIs(RunState.BUILDING, self.state())

    def test_intake_that_loses_the_race_is_refused(self):
        def planner(_context):  # another intake of the item lands while this one plans
            self.assertEqual("awaiting_approval", self.intake()["end"])
            return self.plan(goal="another plan")
        self.assertEqual({"end": "ledger_refused"}, self.run_main(self.argv("intake"), planner))
        run = self.memory.latest_work_run(RUN)
        self.assertIs(RunState.AWAITING_APPROVAL, run.state)

    def test_crash_during_tasks_is_not_enqueued(self):
        reply = self.plan(targets=["a.py", "b.py"], slices=[
            SLICE, {**SLICE, "slice_id": "s2", "targets": ["b.py"]}])
        plan_hash = self.intake(reply)["plan_hash"]
        real, saved, sessions = SQLiteMemoryStore.save_task, [], []
        start = AgentCore.start_session

        def save_task(store, *args, **kwargs):
            if saved:
                raise OSError("disk full")
            saved.append(1)
            return real(store, *args, **kwargs)

        def start_session(core, *args, **kwargs):
            sessions.append(start(core, *args, **kwargs))
            return sessions[-1]

        with mock.patch.object(SQLiteMemoryStore, "save_task", save_task), \
                mock.patch.object(AgentCore, "start_session", start_session):
            report = self.approve(plan_hash)
        self.assertEqual({"end": "tasks_incomplete", "run": RUN}, report)  # no session to enqueue
        steps = len(self.memory.work_steps(RUN))
        self.assertGreaterEqual(steps, 1)
        # the drive refuses that session too, and a repeat does not add the missing tasks
        self.assertIsInstance(slice_steps(sessions[0].id)(self.core, RUN), Refused)
        self.assertEqual({"end": "approval_refused"}, self.approve(plan_hash))
        self.assertEqual(steps, len(self.memory.work_steps(RUN)))

    def test_bad_argv_has_no_report(self):
        good = self.argv("intake")
        swapped = self.argv("intake", mode="approve")
        cases = [None, tuple(good), [], good[:-1], good[:-2], good + ["--x", "1"], good + good[:2],
                 good[:-1] + [""], good[:-1] + ["a\x00b"], good[:-1] + [7], swapped,
                 self.argv("intake", mode="build"),
                 self.argv("intake", report=str(self.dir / "report.txt"))]
        for argv in cases:
            with self.subTest(argv=argv):
                self.assertEqual(2, work_intake.main(argv, plan_model=FakePlanner()))
        self.assertFalse(self.report_path.parent.exists())
        self.assertFalse((self.dir / "report.txt").exists())

    def test_bad_values_are_refused(self):
        for mode, key, values in (
                ("intake", "item", ("ABCDEF0123456789", ITEM + "\n", ITEM[:-1], "../" + ITEM)),
                ("intake", "boot", (BOOT + "0", "boot-1")),
                ("approve", "run", (ITEM, RUN + "\n", "task-" + ITEM)),
                ("approve", "plan_hash", ("0" * 63, "A" * 64, "0" * 64 + "\n"))):
            for value in values:
                with self.subTest(key=key, value=value):
                    argv = self.argv(mode, **{key: value})
                    self.assertEqual({"end": "bad_args"}, self.run_main(argv, FakePlanner()))

    def test_hostile_item_ids_never_raise(self):
        each(self, HOSTILE_PATH_PARTS,
             lambda part: self.assertEqual({"end": "bad_args"}, self.intake(item=part)))

    def test_no_plan_model_is_refused(self):
        for model in (None, "opus"):
            with self.subTest(model=model), mock.patch.object(work_intake, "SQLiteMemoryStore") as store:
                self.assertEqual({"end": "no_model"}, self.run_main(self.argv("intake"), model))
                store.assert_not_called()

    def test_missing_ledger_is_refused_and_not_created(self):
        missing = self.dir / "none.db"
        for mode in ("intake", "approve"):
            with self.subTest(mode=mode):
                argv = self.argv(mode, db=str(missing))
                self.assertEqual({"end": "no_db"}, self.run_main(argv, FakePlanner()))
                self.assertFalse(missing.exists())

    def test_bad_brief_is_refused_before_the_planner(self):
        good = json.loads(self.brief_path.read_text(encoding="utf-8"))
        raws = {
            "over the cap": json.dumps(good).encode() + b" " * work_intake.BRIEF_CAP,
            "not utf-8": b'{"goal": "\xff"}', "not json": b"{", "deep": b"[" * 60_000,
            "a list": b"[]", "a string": b'"goal"',
            "unknown slot": json.dumps({**good, "approved": True}).encode(),
            "wrong type": json.dumps({**good, "goal": 7}).encode(),
            "incomplete": json.dumps({**good, "goal": " "}).encode(),
            "no example": json.dumps({**good, "acceptance_examples": []}).encode()}
        for name, raw in raws.items():
            with self.subTest(name):
                self.brief_path.write_bytes(raw)
                self.assertEqual({"end": "bad_brief"}, self.intake())
                self.assertEqual(0, self.asked)
        self.assertEqual({"end": "bad_brief"}, self.intake(brief=str(self.dir / "none.json")))
        self.assertIsNone(self.memory.latest_work_run(RUN))

    def test_refused_plan_leaves_no_run(self):
        self.assertEqual({"end": "plan_failed"}, self.intake(*["not a plan"] * 3))
        self.assertIsNone(self.memory.latest_work_run(RUN))

    def test_unknown_run_is_refused(self):
        self.assertEqual({"end": "unknown_run"}, self.approve("0" * 64))

    def test_unexpected_error_is_reported_not_raised(self):
        with mock.patch.object(work_intake, "SQLiteMemoryStore", side_effect=RuntimeError("x")):
            self.assertEqual({"end": "failed"}, self.intake())

    def test_unwritable_report_is_not_a_good_end(self):
        (self.dir / "out").write_text("a file, not a folder", encoding="utf-8")
        code = work_intake.main(self.argv("intake"), plan_model=FakePlanner(self.plan()),
                                clock=lambda: NOW)
        self.assertEqual(1, code)
        self.assertIs(RunState.AWAITING_APPROVAL, self.state())


class IntakeBuildTests(IntakeBase):
    def tasks(self, report):
        return slice_steps(report["session"])(self.core, RUN)

    def test_small_plan_reaches_building_with_tasks(self):
        taken = self.intake()
        self.assertEqual({"end": "awaiting_approval", "run": RUN, "plan_size": "small",
                          "plan_hash": taken["plan_hash"]}, taken)
        built = self.approve(taken["plan_hash"])
        self.assertEqual({"end": "building", "run": RUN, "session": built["session"],
                          "plan_hash": taken["plan_hash"]}, built)
        self.assertIs(RunState.BUILDING, self.state())
        self.assertEqual(1, len(self.tasks(built)))

    def test_existing_folder_and_large_plan_build_after_approval(self):
        Path(self.root).mkdir()
        taken = self.intake(self.plan(**CLASSES))
        self.assertEqual("building", self.approve(taken["plan_hash"])["end"])
        self.assertEqual(1, len(self.memory.work_steps(RUN)))

    def test_second_approval_adds_no_tasks(self):
        taken = self.intake()
        built = self.approve(taken["plan_hash"])
        self.assertEqual({"end": "approval_refused"}, self.approve(taken["plan_hash"]))
        self.assertEqual(1, len(self.memory.work_steps(RUN)))
        self.assertEqual(1, len(self.tasks(built)))

    def approval(self):
        payloads = [json.loads(e.payload_json) for e in self.memory.work_events(RUN)]
        return next(p["approval"] for p in payloads if "approval" in p)

    def test_approval_lasts_a_day_or_until_the_plan_expires(self):
        start = int(NOW.timestamp())
        for item, expires_at, want in (("a" * 16, start + 60, start + 60),
                                       ("b" * 16, 10 ** 17, start + 86_400)):
            with self.subTest(expires_at=expires_at), mock.patch(f"{__name__}.RUN", "item-" + item):
                taken = self.intake(self.plan(expires_at=expires_at), item=item)
                self.assertEqual("building", self.approve(taken["plan_hash"])["end"])
                self.assertEqual(want, self.approval()["expires_at"])

    def test_clock_behind_the_run_still_approves(self):
        taken = self.intake()
        self.now = NOW - timedelta(minutes=5)
        self.assertEqual("building", self.approve(taken["plan_hash"])["end"])
        self.assertEqual(int(NOW.timestamp()), self.approval()["approved_at"])

    def test_real_child_is_silent_and_has_no_plan_model(self):
        done = subprocess.run([sys.executable, "-m", "jarvis.work_intake", *self.argv("intake")],
                              cwd=Path(__file__).resolve().parents[1], capture_output=True,
                              timeout=120, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        self.assertEqual((1, b"", b""), (done.returncode, done.stdout, done.stderr))
        self.assertEqual({"end": "no_model"}, json.loads(self.report_path.read_text(encoding="ascii")))


if __name__ == "__main__":
    unittest.main()
