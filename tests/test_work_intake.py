"""AC2INTAKE1: one remaining-work item -> a run awaiting its plan card -> a building run with tasks."""

import ast
import contextlib
import ctypes
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from jarvis import app_home, clarify, job_sources, work_finish, work_intake, work_planner
from jarvis.core import AgentCore
from jarvis.face.proposals import item_id
from jarvis.memory import SQLiteMemoryStore
from jarvis.registry import ToolRegistry
from jarvis.work_ledger import RunState, WorkLedgerError
from jarvis.work_plan import Refusal
from jarvis.work_provider import Refused, slice_steps
from tests.adversarial import HOSTILE_PATH_PARTS, each
from tests.test_work_clarify_dialog import REST
from tests.test_work_finish import git, ran
from tests.test_work_plan import example
from tests.test_work_planner import NOT_PLAIN, FakePlanner, covering, generated_forms

BOOT = "0123456789abcdef"
NOW = datetime(2026, 10, 1, 9, tzinfo=timezone.utc)
START = int(NOW.timestamp())
ITEM = item_id({"part": "V2", "work": "tarif defteri", "status": "sırada", "tone": "wait"})
RUN = "item-" + ITEM
CLASSES = {key: example()[key] for key in ("connector_classes", "operation_classes")}
COVERED = covering("unit", "contract-1")  # contract-1 is the one example of the brief
SLICE = COVERED["slices"][0]


class IntakeBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(os.path.realpath(tmp.name))  # TEMP can be a short 8.3 spelling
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
        return json.dumps({**example(), **COVERED, "project_root": self.root, "connector_classes": [],
                           "operation_classes": [], "expires_at": START + 7 * 86_400, **changes})

    def argv(self, mode, /, **changes):
        own = ({"--item": ITEM, "--brief": str(self.brief_path)} if mode in ("intake", "show")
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
        self.assertEqual(0 if report["end"] in ("awaiting_approval", "building", "rejected", "approved", "still_waiting")
                         else 1, code)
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
                self.assertEqual({"end": "plan_failed", "refusals": ["bad_expires_at"]},
                                 self.intake(*[self.plan(expires_at=expires_at)] * 3))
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
                       str(self.dir / "missing" / "proj"), str(a_file), str(a_file / "proj"),
                       f"{self.dir}\\a:b", f"{self.dir}\\missing\\..\\a:b"):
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

    def assertReportRefused(self, kept, **changes):
        before = kept.read_bytes()
        with mock.patch.object(work_intake, "SQLiteMemoryStore") as store:
            code = work_intake.main(self.argv("intake", **changes), plan_model=FakePlanner(self.plan()))
        self.assertEqual((2, before), (code, kept.read_bytes()))
        store.assert_not_called()

    def test_report_over_the_brief_is_refused(self):
        for report in (str(self.brief_path), str(self.dir / "BRIEF.json"), "\\\\?\\" + str(self.brief_path),
                       str(self.dir / "x" / ".." / "brief.json").replace("\\", "/")):
            with self.subTest(report):
                self.assertReportRefused(self.brief_path, report=report)

    def test_report_over_the_ledger_is_refused(self):
        ledger = self.dir / "led.json"
        SQLiteMemoryStore(ledger)
        for report in (str(ledger), str(self.dir / "LED.json"), "\\\\?\\" + str(ledger)):
            with self.subTest(report):
                self.assertReportRefused(ledger, db=str(ledger), report=report)
                argv = self.argv("approve", db=str(ledger), report=report)
                self.assertEqual(2, work_intake.main(argv))
                self.assertTrue(ledger.read_bytes().startswith(b"SQLite format 3"))

    def test_report_in_another_letter_case_of_a_missing_file_is_refused(self):
        # realpath gives a file that is there its real spelling, one that is not there the spelling asked for
        argv = self.argv("approve", db=str(self.dir / "gone.json"), report=str(self.dir / "GONE.json"))
        self.assertEqual(2, work_intake.main(argv))
        self.assertFalse((self.dir / "gone.json").exists())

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

    def test_console_device_refused(self):
        opened = []

        def spy(path, *args, **kwargs):  # never the real device: a console would wait for a key
            opened.append(path)
            raise OSError("opened")

        for device in ("CON", "con", "CONIN$", "NUL", r"\\.\NUL", str(self.dir / "NUL")):
            with self.subTest(device), mock.patch.object(work_intake, "open", spy, create=True):
                self.assertIsNone(work_intake._read_brief(device))
                self.assertEqual([], opened)
        self.assertEqual({"end": "bad_brief"}, self.intake(brief="NUL"))
        self.assertEqual(0, self.asked)
        self.assertIsNone(self.memory.latest_work_run(RUN))

    def refused_untouched(self, command, flag, forms, kind=3):
        """Each form is a wrong command line, and no file call is made for it: every one is written down."""
        touched, planner = [], FakePlanner(self.plan())

        def seen(name):
            def call(path, *_args, **_kwargs):
                touched.append((name, path))
                raise OSError(name)
            return call
        for form in forms:
            argv = self.argv(command, plan_hash="0" * 64) if command == "approve" else self.argv(command)
            argv[argv.index(flag) + 1] = form
            with self.subTest(form, flag=flag, kind=kind), \
                    mock.patch.object(app_home, "_drive_type", return_value=kind), \
                    mock.patch.object(os, "stat", seen("stat")), mock.patch.object(os, "lstat", seen("lstat")), \
                    mock.patch.object(os.path, "realpath", seen("realpath")), \
                    mock.patch.object(os.path, "samefile", seen("samefile")), \
                    mock.patch.object(work_intake, "SQLiteMemoryStore", seen("ledger")), \
                    mock.patch.object(work_intake, "open", seen("open"), create=True):
                code = work_intake.main(argv, plan_model=planner)
            with self.subTest(form, flag=flag, kind=kind):
                self.assertEqual((2, []), (code, touched))
            touched.clear()
        self.assertEqual(0, len(planner.calls))
        self.assertFalse(self.report_path.exists())
        self.assertIsNone(self.memory.latest_work_run(RUN))

    def test_no_path_but_a_plain_local_one_reaches_a_file_call(self):
        forms = NOT_PLAIN + tuple(generated_forms())
        self.assertGreater(len(set(forms)), 300)
        for command, flag in (("intake", "--brief"), ("intake", "--db"), ("intake", "--report"),
                              ("approve", "--db"), ("approve", "--report")):
            self.refused_untouched(command, flag, forms)
        self.assertEqual([], [form for form in forms if app_home.plain_local(form)])

    def test_drive_that_is_not_fixed_or_removable_is_refused(self):
        for kind in (4, 0, 1, 5, 6):  # a share; unknown, no such drive, a CD, a RAM disk
            for flag in ("--brief", "--db", "--report"):
                self.refused_untouched("intake", flag, (r"Z:\b.json", "z:/x/b.json", "Z:b.json"), kind)

    def test_relative_name_is_judged_with_the_folder_it_is_in(self):
        for cwd in (r"\\host\share", r"\\?\C:\x", r"\\.\C:\..\UNC\host\share"):
            with mock.patch.object(work_intake.os, "getcwd", return_value=cwd):
                self.refused_untouched("intake", "--brief", ("b.json", r"x\b.json"))
        self.refused_untouched("intake", "--brief", (r"..\b.json", "../b.json", "./b.json", "x/../b.json"))

    def test_plain_local_answers_true_only_for_a_plain_text(self):
        good = ("C:\\", "C:/", "c:\\a\\b.json", "C:/a b/.git/b.json", "C:\\a/b\\", "C:\\USERS~1\\\u015eule\\b..c")
        for kind in (2, 3):
            with mock.patch.object(app_home, "_drive_type", return_value=kind) as asked:
                self.assertEqual([], [text for text in good if app_home.plain_local(text) is not True])
                self.assertEqual({"C:\\", "c:\\"}, {call.args[0] for call in asked.call_args_list})

        class Text(str):
            pass
        with mock.patch.object(app_home, "_drive_type", return_value=3):
            for odd in (None, b"C:\\a", Path("C:\\a"), Text("C:\\a"), 3, ["C:\\a"], ""):
                with self.subTest(odd=repr(odd)):
                    self.assertIs(app_home.plain_local(odd), False)
        # Another system has no kernel32 to ask: the answer is no, not an AttributeError.
        with mock.patch.object(app_home.os, "name", "posix"), \
                mock.patch.object(app_home, "_drive_type", side_effect=AssertionError("asked")):
            answers = [app_home.plain_local(text) for text in good]
        self.assertEqual([False] * len(good), answers)

    def test_unc_brief_refused_before_file_access(self):
        unc = (r"\\host\share\b.json", "//host/share/b.json", r"\/host\share\b.json", r"\\?\UNC\host\share\b.json",
               r"\\.\UNC\host\share\b.json", "//?/UNC/host/share/b.json", r"\??\UNC\host\share\b.json",
               r"\\?\GLOBALROOT\Device\Mup\host\share\b.json")
        mapped = (r"Z:\b.json", "Z:/b.json", r"\\?\Z:\b.json", r"\\.\Z:\b.json")
        planner, touched = FakePlanner(self.plan()), AssertionError("file access")
        for kind, forms in ((3, unc), (4, mapped), (1, mapped)):
            for form in forms:
                with self.subTest(form, kind=kind), \
                        mock.patch.object(app_home, "_drive_type", return_value=kind), \
                        mock.patch.object(os, "stat", side_effect=touched), \
                        mock.patch.object(os.path, "realpath", side_effect=touched), \
                        mock.patch.object(os.path, "samefile", side_effect=touched), \
                        mock.patch.object(work_intake, "open", side_effect=touched, create=True):
                    self.assertEqual(2, work_intake.main(self.argv("intake", brief=form), plan_model=planner))
        self.assertEqual(0, len(planner.calls))
        self.assertFalse(self.report_path.exists())
        self.assertIsNone(self.memory.latest_work_run(RUN))

    def test_local_brief_is_not_taken_for_a_network_one(self):
        full = str(self.brief_path)
        with mock.patch.object(work_intake.os, "getcwd", return_value=str(self.dir)):
            for form in (full, full.replace("\\", "/"), self.brief_path.name):
                with self.subTest(form):
                    pairs = work_intake._pairs(self.argv("intake", brief=form))
                    self.assertTrue(os.path.samefile(full, pairs["--brief"]))
                    self.assertTrue(os.path.isabs(pairs["--brief"]))
        self.refused_untouched("intake", "--brief", ("\\\\?\\" + full, r"\\.\NUL"))
        with mock.patch.object(work_intake.os, "name", "posix"):  # there a backslash is a letter of the name
            self.assertIsNotNone(work_intake._pairs(self.argv("intake", brief=r"\\.\NUL")))

    def test_brief_swapped_for_device_refused(self):
        good, reads = self.brief_path.read_bytes(), []

        def swapped(path, mode):  # a regular file at the first look, a pipe when it is opened
            out, into = os.pipe()
            os.write(into, good)  # a good brief: only the kind of the open file tells
            os.close(into)
            reads.append(path)
            return open(out, mode)

        with mock.patch.object(work_intake, "_report", return_value=True) as report, \
                mock.patch.object(work_intake, "open", swapped, create=True):
            self.assertIsNone(work_intake._read_brief(str(self.brief_path)))
            planner = FakePlanner(self.plan())
            self.assertEqual(1, work_intake.main(self.argv("intake"), plan_model=planner))
        self.assertEqual("bad_brief", report.call_args.args[1])
        self.assertEqual([str(self.brief_path)] * 2, reads)
        self.assertEqual(0, len(planner.calls))
        self.assertIsNone(self.memory.latest_work_run(RUN))

    def test_refused_plan_leaves_no_run(self):
        self.assertEqual({"end": "plan_failed", "refusals": ["schema"]}, self.intake(*["not a plan"] * 3))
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
                                       ("b" * 16, start + 2 * 86_400, start + 86_400)):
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
        # AC2WIRE2: without a PATH the child finds no claude program, so no model can start
        env = {key: value for key, value in os.environ.items() if key.upper() != "PATH"}
        done = subprocess.run([sys.executable, "-m", "jarvis.work_intake", *self.argv("intake")],
                              cwd=Path(__file__).resolve().parents[1], capture_output=True,
                              timeout=120, env={**env, "PATH": "", "PYTHONDONTWRITEBYTECODE": "1"})
        self.assertEqual((1, b"", b""), (done.returncode, done.stdout, done.stderr))
        self.assertEqual({"end": "no_model"}, json.loads(self.report_path.read_text(encoding="ascii")))


class IntakeContractTests(IntakeBase):
    """AC2LIVEGIVE1: the run keeps the hash of its brief, so its last check has a contract."""

    def built(self):
        """A run of the intake whose work is done and waits for the last check; its bound brief."""
        self.write_brief(target_location=self.root.replace("\\", "/"))  # as a person writes a folder
        self.assertEqual("building", self.approve(self.intake()["plan_hash"])["end"])
        self.core.advance_project_run(RUN, RunState.ACCEPTING, boot_id=BOOT, at=self.now)
        repo = Path(self.root)
        repo.mkdir(exist_ok=True)
        (repo / "a.txt").write_text("a", encoding="utf-8")
        git(repo, "init", "-q")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "one")
        git(repo, "update-ref", f"refs/heads/jarvis/{RUN}/main", git(repo, "rev-parse", "HEAD"))
        return replace(work_intake._read_brief(str(self.brief_path)), target_location=self.root)

    def finish(self, brief):
        self.delivered = []

        def deliver(_run_id, commit, root):
            self.delivered.append(root)
            return work_finish.Delivered(commit, "place")
        with mock.patch.object(work_finish, "run_check", return_value=ran()) as self.check:
            return work_finish.finish_run(
                self.core, RUN, brief=brief, repo=Path(self.root), scratch=self.dir, boot_id=BOOT,
                clock=lambda: self.now, deliver=deliver,
                approval=lambda run_id, at: self.core.project_approval_refusal(run_id, at=at),
                delivered=lambda *_: None, notify=lambda *_: True)

    def test_neg_a_changed_brief_is_refused(self):
        brief = self.built()
        for changes in ({"goal": "baska bir is"}, {"acceptance_examples": brief.acceptance_examples * 2},
                        {"target_location": str(self.dir / "other")}):
            with self.subTest(changes=list(changes)):
                got = self.finish(replace(brief, **changes))
                self.assertIs(Refusal, type(got))
                self.assertEqual("brief", got.code)
                self.assertEqual([], self.delivered)
                self.check.assert_not_called()
        self.assertIs(RunState.ACCEPTING, self.state())

    def test_a_run_from_the_intake_has_its_acceptance_contract(self):
        brief = self.built()
        rows = [json.loads(event.payload_json) for event in self.memory.work_events(RUN)]
        self.assertEqual(clarify.brief_hash(brief), rows[0]["brief_hash"])
        self.assertEqual([rows[0]["brief_hash"]],
                         [row["approval"]["brief_hash"] for row in rows if "approval" in row])
        got = self.finish(brief)
        self.assertIs(work_finish.Finished, type(got), got)
        self.assertEqual(1, self.check.call_count)  # contract-1, the one example of the brief
        self.assertEqual([Path(self.root)], [Path(root) for root in self.delivered])


class IntakeTargetTests(IntakeBase):
    """The real folder is judged and used, whatever name the brief gives it."""

    def take(self, target):
        """Intake with a planner that copies the root it was given, like an obedient model."""
        self.write_brief(target_location=str(target))
        self.seen = []

        def planner(context):
            self.seen.append((context["project_root"], context["brief"]["target_location"]))
            return self.plan(project_root=context["project_root"])
        return self.run_main(self.argv("intake"), planner)["end"]

    def assertRefusedAs(self, real, target):
        """The planner saw the real path, so the protected-folder rule could refuse it."""
        self.assertEqual("plan_failed", self.take(target))
        self.assertEqual({(str(real), str(real))}, set(self.seen))
        self.assertIsNone(self.memory.latest_work_run(RUN))

    def assertNoTarget(self, target):
        self.assertEqual("no_target", self.take(target))
        self.assertEqual([], self.seen)
        self.assertIsNone(self.memory.latest_work_run(RUN))

    def assertTakenAs(self, real, target):
        self.assertEqual("awaiting_approval", self.take(target))
        self.assertEqual([(str(real), str(real))], self.seen)
        payload = json.loads(self.memory.work_events(RUN)[0].payload_json)
        self.assertEqual((str(real), str(real)), (payload["project_root"], payload["plan"]["project_root"]))

    def protected(self, name):
        (self.dir / name / "sub").mkdir(parents=True)
        return self.dir / name / "sub"

    def junction(self, link, target):
        try:
            import _winapi
            _winapi.CreateJunction(str(target), str(link))
        except (ImportError, OSError) as exc:
            self.skipTest(f"no junction can be made here: {exc}")

    def test_trailing_dot_alias_of_a_protected_folder(self):
        for name in (".jarvis", ".git", "data"):
            with self.subTest(name):
                real = self.protected(name)
                self.assertNoTarget(self.dir / (name + ".") / "sub")
                self.assertNoTarget(self.dir / (name + ".") / "new")
                self.assertNoTarget(str(real.parent) + ".")
                self.assertRefusedAs(real, real)

    def test_trailing_space_alias_of_a_protected_folder(self):
        real = self.protected(".jarvis")
        self.assertNoTarget(str(self.dir) + "\\.jarvis \\sub")  # not found as written, there once joined
        self.assertNoTarget(str(self.dir) + "\\.jarvis \\new")
        self.assertRefusedAs(real.parent / "new", real.parent / "new")

    def test_stream_alias_of_a_protected_folder(self):
        self.protected(".jarvis")
        self.assertNoTarget(str(self.dir) + "\\.jarvis::$INDEX_ALLOCATION\\sub")

    def test_junction_to_a_protected_folder(self):
        real = self.protected(".jarvis")
        self.junction(self.dir / "link", real.parent)
        self.assertRefusedAs(real, self.dir / "link" / "sub")
        self.assertRefusedAs(real.parent, self.dir / "link")
        self.assertRefusedAs(real.parent / "new", self.dir / "link" / "new")

    def test_short_name_of_a_protected_folder(self):
        real = self.protected(".jarvis")
        buf = ctypes.create_unicode_buffer(1024)
        if os.name != "nt" or not ctypes.windll.kernel32.GetShortPathNameW(str(real), buf, len(buf)) \
                or ".jarvis" in buf.value.lower():
            self.skipTest("this volume has no short names")
        self.assertRefusedAs(real, buf.value)

    def test_colon_after_the_drive_is_refused(self):
        for tail in ("a:b", "a::$DATA", "proj:x:$DATA", "a:b\\proj"):
            with self.subTest(tail):
                self.assertNoTarget(f"{self.dir}\\{tail}")  # joined as text: pathlib reads "a:" as a drive

    def second_drive_names(self):
        """Last names that os.path.join reads as a drive, two of them links to a protected folder."""
        real = self.protected(".jarvis")
        self.junction(self.dir / "link", real.parent)
        if not os.path.lexists(self.dir / "JARVIS~1"):  # else the volume gave .jarvis this short name
            self.junction(self.dir / "JARVIS~1", real.parent)
        drive = self.dir.drive  # only the folder's own drive is dropped by the join
        return [f"{self.dir}\\{name}" for name in (drive + "link", drive + "JARVIS~1", "a:b", drive + "new")]

    def test_second_drive_in_the_last_name_is_refused(self):
        for target in self.second_drive_names():
            with self.subTest(target):
                self.assertNoTarget(target)

    def test_second_colon_is_refused_before_the_system_is_asked(self):
        with mock.patch("os.path.realpath", side_effect=AssertionError("opened")):
            for target in ("C:\\x\\C:link", "C:\\x\\C:JARVIS~1", "C:\\x\\a:b", "C:/x:/proj", "C:\\x\\proj:",
                           "C::\\proj", "C:\\x\n:y"):
                with self.subTest(target):
                    self.assertIsNone(work_intake._real_target(target))

    def test_joined_path_is_proved_without_the_colon_rule(self):
        targets = self.second_drive_names()
        with mock.patch.object(app_home, "_PLAIN", re.compile(r"[A-Za-z]:[\\/].*", re.DOTALL)):
            for target in targets:
                with self.subTest(target):
                    self.assertNoTarget(target)
            self.assertTakenAs(self.dir / "new", self.dir / "new")

    def test_last_name_windows_would_change_is_refused(self):
        for name in ("name.", "name..", "name ", "name\t", "name\n", "name\u00a0"):
            with self.subTest(name):
                self.assertNoTarget(str(self.dir) + "\\" + name)

    def test_existing_folder_with_a_blank_end_is_refused(self):
        (self.dir / "name\u00a0").mkdir()  # brief_facts would strip it and name another folder
        self.assertNoTarget(self.dir / "name\u00a0")

    def test_device_name_is_refused(self):
        for name in ("NUL", "nul.txt", "CON", "con.a.b", "prn", "AUX", "com1", "LPT9.x", "COM\u00b9",
                     "conin$", "CONOUT$", "con .txt"):
            with self.subTest(name):
                self.assertNoTarget(self.dir / name)
        self.assertTakenAs(self.dir / "console", self.dir / "console")

    def test_bad_characters_are_refused_before_the_system_is_trusted(self):
        for char in '<>"|?*\x01\x1f\x7f\x9f':
            with self.subTest(char=char):
                self.assertNoTarget(str(self.dir) + "\\a" + char + "b")
                # a file system that calls such a name just missing changes nothing
                real = os.path.realpath

                def missing(path, *, strict=False):
                    if char in str(path):
                        raise FileNotFoundError(path)
                    return real(path, strict=strict)
                with mock.patch("os.path.realpath", missing):
                    self.assertNoTarget(str(self.dir) + "\\a" + char + "b")

    def test_real_path_on_a_network_is_refused(self):
        for real in ("\\\\server\\share\\proj", "\\\\?\\C:\\proj", "\\\\?\\UNC\\server\\share"):
            with self.subTest(real), mock.patch("os.path.realpath", return_value=real), \
                    mock.patch("os.path.isdir", return_value=True):
                self.assertIsNone(work_intake._real_target(self.root))

    def test_network_and_long_forms_are_never_opened(self):
        with mock.patch("os.path.realpath", side_effect=AssertionError("opened")):
            for target in ("\\\\server\\share\\proj", "//server/share", "\\\\?\\" + self.root,
                           "\\\\.\\C:\\proj", " " + self.root, "C:proj", "proj"):
                with self.subTest(target):
                    self.assertIsNone(work_intake._real_target(target))

    def test_link_to_nowhere_is_refused(self):
        gone = self.dir / "gone"
        gone.mkdir()
        self.junction(self.dir / "link", gone)
        gone.rmdir()
        self.assertNoTarget(self.dir / "link")
        self.assertNoTarget(self.dir / "link" / "new")

    def test_other_spelling_is_stored_as_the_real_folder(self):
        real = self.dir / "Tarif Defteri"
        real.mkdir()
        self.assertTakenAs(real, str(self.dir / "TARIF defteri").replace("\\", "/") + "/")

    def test_target_with_a_parent_step_is_refused_unopened(self):
        with mock.patch("os.path.realpath", side_effect=AssertionError("opened")):
            for target in (f"{self.dir}\\x\\..\\proj", f"{self.dir}/x/../proj", f"{self.dir}\\..", f"{self.dir}\\.\\proj"):
                with self.subTest(target):
                    self.assertIsNone(work_intake._real_target(target))

    def test_target_on_a_mapped_drive_is_refused_unopened(self):
        with mock.patch.object(app_home, "_drive_type", return_value=4), \
                mock.patch("os.path.realpath", side_effect=AssertionError("opened")):
            self.assertIsNone(work_intake._real_target("Z:\\proj"))

    def test_link_that_ends_on_a_mapped_drive_is_refused(self):
        with mock.patch.object(app_home, "_drive_type", lambda root: 4 if root == "Z:\\" else 3), \
                mock.patch("os.path.realpath", return_value="Z:\\proj"), \
                mock.patch("os.path.isdir", return_value=True):
            self.assertIsNone(work_intake._real_target(self.root))

    def test_new_folder_keeps_its_name_in_the_real_parent(self):
        (self.dir / "Kitap").mkdir()
        self.assertTakenAs(self.dir / "Kitap" / "Yeni", str(self.dir / "KITAP" / "Yeni").replace("\\", "/"))

    def test_harmless_junction_is_stored_as_the_folder_it_points_to(self):
        real = self.dir / "real"
        real.mkdir()
        self.junction(self.dir / "link", real)
        self.assertTakenAs(real, self.dir / "link")


class IntakeRefusalWordsTests(IntakeBase):
    """PLANWORDS1: a refused plan says why, to the model on its next ask and in the report."""

    PAST, FAR = START - 1, START + 30 * 86_400 + 1
    TOLD = {"code": "bad_expires_at",
            "detail": f"expires_at must be after {START} and at most {START + 30 * 86_400}"}

    def told(self, *replies):
        """(report, the refusals each ask after the first was told of)."""
        planner = FakePlanner(*replies)
        report = self.run_main(self.argv("intake"), planner)
        self.assertEqual([], planner.calls[0]["refusals"])
        return report, [call["refusals"] for call in planner.calls[1:]]

    def test_neg_no_free_text_of_the_model_reaches_the_report(self):
        secret = "../model-says-hello"
        bad = self.plan(targets=[secret], slices=[{**SLICE, "targets": [secret], "slice_id": "model says hello"}])
        extra = json.dumps({**json.loads(self.plan()), "model-says-hello": 1})
        for reply, codes in ((bad, ["path_escape", "bad_slice_id"]), (extra, ["schema"]),
                             ("model-says-hello", ["schema"])):
            with self.subTest(codes=codes):
                self.assertEqual({"end": "plan_failed", "refusals": codes}, self.intake(reply, reply, reply))
                raw = self.report_path.read_bytes()
                self.assertNotIn(b"hello", raw)
                self.assertLess(len(raw), job_sources.REPORT_CAP)

    def test_neg_the_number_of_asks_does_not_grow(self):
        past, far, other = self.plan(expires_at=self.PAST), self.plan(expires_at=self.FAR), "not a plan"
        for replies in ((past, past, past), (other, past, far), (past, other, past), (far, far, other)):
            with self.subTest(replies=[r[:9] for r in replies]):
                planner = FakePlanner(*replies, self.plan())  # a fourth ask would be answered well
                self.assertEqual("plan_failed", self.run_main(self.argv("intake"), planner)["end"])
                self.assertEqual(work_planner.MAX_REASKS + 1, len(planner.calls))
                self.assertIsNone(self.memory.latest_work_run(RUN))

    def test_neg_at_most_five_codes_each_once_and_in_order(self):
        given = [Refusal(code, "free text") for code in "b a b c a f e d g".split()]
        self.assertEqual(["b", "a", "c", "f", "e"], work_intake._codes(given))
        self.assertEqual(job_sources.REFUSALS_CAP, work_intake.MAX_CODES)

    def test_neg_an_answer_over_the_cap_is_not_parsed_for_its_end_time(self):
        big = self.plan(goal="x" * work_planner.MAX_PLAN_BYTES, expires_at=self.PAST)
        self.assertEqual({"end": "plan_failed", "refusals": ["oversized"]}, self.intake(big, big, big))

    def test_neg_a_plan_that_ran_out_after_its_answer_is_refused(self):
        real = work_planner.plan_project

        def slow(*args, **kwargs):
            planned = real(*args, **kwargs)
            self.now = NOW + timedelta(seconds=60)
            return planned

        with mock.patch.object(work_planner, "plan_project", slow):
            report = self.intake(self.plan(expires_at=START + 60))
        self.assertEqual({"end": "plan_failed", "refusals": ["bad_expires_at"]}, report)
        self.assertEqual(1, self.asked)
        self.assertIsNone(self.memory.latest_work_run(RUN))

    def test_neg_a_plan_without_slices_stores_no_run_when_the_planner_lets_it_through(self):
        real = work_planner.plan_project

        def lax(*args, **kwargs):
            planned = real(*args, **kwargs)
            return replace(planned, plan=replace(planned.plan, slices=()))

        with mock.patch.object(work_planner, "plan_project", lax):
            self.assertEqual({"end": "plan_failed"}, self.intake())
        self.assertIsNone(self.memory.latest_work_run(RUN))

    def test_the_report_carries_the_refusal_codes(self):
        bad = self.plan(slices=[{**SLICE, "slice_id": "s_1"}], child_count=6, expires_at=self.PAST)
        report = self.intake(bad, bad, bad)
        self.assertEqual({"end": "plan_failed", "refusals": ["too_many_children", "bad_slice_id", "bad_expires_at"]},
                         report)
        self.assertEqual(report, job_sources.read_intake_report(self.report_path))
        self.assertNotIn("refusals", self.intake(bad, self.plan()))  # a plan in the end: nothing to explain

    def test_a_past_end_time_is_asked_again(self):
        for expires_at in (self.PAST, START, self.FAR, 10 ** 400):
            with self.subTest(digits=len(str(expires_at)), past=expires_at <= START):
                report, told = self.told(self.plan(expires_at=expires_at), "not a plan", "not a plan")
                self.assertEqual([self.TOLD], told[0])
                self.assertEqual(["schema"], [r["code"] for r in told[1]])  # what was wrong last, no more
                self.assertEqual(["schema"], report["refusals"])
        report, told = self.told(json.loads(self.plan(expires_at=self.PAST)), self.plan())  # an object, not a text
        self.assertEqual(("awaiting_approval", [[self.TOLD]]), (report["end"], told))

    def test_a_wrong_end_time_is_told_with_all_else_that_was_wrong(self):
        bad = self.plan(slices=[{**SLICE, "slice_id": "s_1"}], expires_at=self.PAST)
        _report, told = self.told(bad, self.plan())
        self.assertEqual(["bad_slice_id", "bad_expires_at"], [r["code"] for r in told[0]])
        self.assertEqual(self.TOLD, told[0][1])

    def test_a_model_that_answers_a_refusal_or_no_json_is_left_to_the_planner(self):
        for reply in (Refusal("timeout", "words"), {"goal": float("nan")}, None):
            with self.subTest(reply=reply):
                report = self.run_main(self.argv("intake"), lambda context: reply)
                self.assertEqual("plan_failed", report["end"])
                self.assertEqual(1, len(report["refusals"]))
                self.assertIn(report["refusals"][0], ("model_error", "schema"))


class IntakePlanTests(IntakeBase):
    """Everything approval needs is checked before the run is stored."""

    def assertNotTaken(self, reply, *codes):
        self.assertEqual({"end": "plan_failed", "refusals": [*codes]}, self.intake(*[reply] * 3))
        self.assertEqual(3, self.asked)
        self.assertIsNone(self.memory.latest_work_run(RUN))

    def test_expiry_too_far_away_is_refused(self):
        for expires_at in (START + 30 * 86_400 + 1, 10 ** 17, 10 ** 400):
            with self.subTest(digits=len(str(expires_at))):
                self.assertNotTaken(self.plan(expires_at=expires_at), "bad_expires_at")
        taken = self.intake(self.plan(expires_at=START + 30 * 86_400))
        self.assertEqual("building", self.approve(taken["plan_hash"])["end"])

    def test_slice_the_ledger_cannot_name_is_refused(self):
        for bad in ("s_1", "a.b", "-x", "slice 1", "a" * 41):
            with self.subTest(bad):
                self.assertNotTaken(self.plan(slices=[SLICE, {**SLICE, "slice_id": bad}], child_count=2), "bad_slice_id")
        taken = self.intake(self.plan(slices=[{**SLICE, "slice_id": "S-1"}]))  # the ledger lowers it
        self.assertEqual("building", self.approve(taken["plan_hash"])["end"])

    def test_plan_without_slices_is_refused(self):
        # only a brief of manual examples lets such a plan through the planner's own coverage check
        self.write_brief(acceptance_examples=[{"text": "looks right", "manual": True}])
        self.assertNotTaken(self.plan(slices=[], child_count=0), "no_slices")
        self.assertEqual("awaiting_approval", self.intake()["end"])

    def test_stop_between_the_ledger_writes_is_carried_on(self):
        with mock.patch.object(AgentCore, "advance_project_run", side_effect=OSError("disk full")):
            self.assertEqual({"end": "failed"}, self.intake())
        self.assertIs(RunState.PLANNING, self.state())
        self.brief_path.unlink()  # neither the brief nor the planner is needed again
        self.now = NOW - timedelta(minutes=5)  # a clock behind the run
        taken = self.intake()
        self.assertEqual(("awaiting_approval", RUN, 0), (taken["end"], taken["run"], self.asked))
        self.assertEqual("small", taken["plan_size"])
        self.assertIs(RunState.AWAITING_APPROVAL, self.state())
        self.assertEqual({"end": "already_taken"}, self.intake())
        self.assertEqual("building", self.approve(taken["plan_hash"])["end"])

    def test_carried_on_run_keeps_every_size(self):
        manual = [{"text": "looks right", "manual": True}]
        for item, want, brief, plan, folder in (
                ("a" * 16, "large", {}, CLASSES, False), ("b" * 16, "large", {"outgoing_or_money": True}, {}, False),
                ("c" * 16, "large", {"acceptance_examples": manual}, {}, False), ("d" * 16, "medium", {}, {}, True)):
            with self.subTest(item=item):
                self.write_brief(**brief)
                if folder:
                    Path(self.root).mkdir()
                with mock.patch.object(AgentCore, "advance_project_run", side_effect=OSError("disk full")):
                    self.intake(self.plan(**plan), item=item)
                taken = self.intake(item=item)
                self.assertEqual(("awaiting_approval", want, 0), (taken["end"], taken["plan_size"], self.asked))

    def test_carrying_on_that_the_ledger_refuses(self):
        with mock.patch.object(AgentCore, "advance_project_run", side_effect=OSError("disk full")):
            self.intake()
        with mock.patch.object(AgentCore, "advance_project_run", side_effect=WorkLedgerError("race")):
            self.assertEqual({"end": "ledger_refused"}, self.intake())

    def test_interrupted_run_is_not_carried_on(self):
        self.intake()
        self.core.recover_project_runs("f" * 16, now=self.now)
        self.assertIs(RunState.INTERRUPTED, self.state())
        self.assertEqual({"end": "already_taken"}, self.intake())

    def test_duplicate_brief_key_is_refused(self):
        good = self.brief_path.read_text(encoding="utf-8")
        for extra in ('{"goal": "a", ', '{"go\\u0061l": "a", '):
            with self.subTest(extra):
                self.brief_path.write_text(extra + good[1:], encoding="utf-8")
                self.assertEqual({"end": "bad_brief"}, self.intake())
                self.assertEqual(0, self.asked)

    def test_empty_ledger_file_is_refused_and_stays_empty(self):
        empty = self.dir / "empty.db"
        empty.write_bytes(b"")
        for mode in ("intake", "approve"):
            with self.subTest(mode):
                argv = self.argv(mode, db=str(empty))
                self.assertEqual({"end": "no_db"}, self.run_main(argv, FakePlanner(self.plan())))
                self.assertEqual(0, empty.stat().st_size)

    def test_report_never_writes_through_a_waiting_temp_file(self):
        self.report_path.parent.mkdir()
        other = self.dir / "other.txt"
        other.write_text("keep", encoding="utf-8")
        os.link(other, str(self.report_path) + ".tmp")
        self.assertEqual("awaiting_approval", self.intake()["end"])
        self.assertEqual("keep", other.read_text(encoding="utf-8"))

    def test_long_target_name_still_written(self):
        for length in (235, 255):  # 255 is the longest name; 235 was the first that failed
            with self.subTest(length):
                self.report_path = self.dir / ("r" * (length - 5) + ".json")
                self.assertTrue(work_intake._report(str(self.report_path), "failed", {}))
                self.assertEqual({"end": "failed"}, json.loads(self.report_path.read_text(encoding="ascii")))
                self.assertEqual([], list(self.dir.glob("*.tmp")))

    def test_report_temp_file_is_new_and_is_not_left_behind(self):
        taken = []
        with mock.patch.object(work_intake.os, "replace", side_effect=OSError("locked")) as replace:
            for _ in range(2):
                self.assertFalse(work_intake._report(str(self.report_path), "failed", {}))
                taken.append(replace.call_args.args[0])
                self.assertEqual([], list(self.report_path.parent.iterdir()))
        self.assertEqual(2, len(set(taken)))
        # a file that already has the temp name is not opened, and not removed
        Path(taken[0]).write_text("keep", encoding="utf-8")
        token = Path(taken[0]).name.split(".")[-2]
        with mock.patch.object(work_intake.secrets, "token_hex", return_value=token):
            self.assertFalse(work_intake._report(str(self.report_path), "failed", {}))
        self.assertEqual("keep", Path(taken[0]).read_text(encoding="utf-8"))


class IntakeApprovalTests(IntakeBase):
    """A refused approval leaves nothing behind."""

    def assertRefusedWithoutSession(self, plan_hash, state=RunState.AWAITING_APPROVAL):
        with mock.patch.object(AgentCore, "start_session") as start:
            self.assertEqual({"end": "approval_refused"}, self.approve(plan_hash))
        start.assert_not_called()
        self.assertIs(state, self.state())

    def test_wrong_hash_starts_no_session(self):
        self.intake()
        self.assertRefusedWithoutSession("0" * 64)

    def test_changed_plan_beside_the_old_hash_starts_no_session(self):
        plan_hash = self.intake()["plan_hash"]
        with sqlite3.connect(self.db) as db:
            changed = db.execute("UPDATE work_event SET payload_json = replace(payload_json, ?, ?)",
                                 (json.dumps(example()["goal"]), '"another goal"')).rowcount
        db.close()
        self.assertGreaterEqual(changed, 1)
        stored = work_intake._planning(self.core, RUN)
        self.assertEqual(("another goal", plan_hash), (stored["plan"]["goal"], stored["plan_hash"]))
        self.assertRefusedWithoutSession(plan_hash)

    def test_lapsed_plan_starts_no_session(self):
        plan_hash = self.intake(self.plan(expires_at=START + 60))["plan_hash"]
        for seconds in (60, 60.5, 61):
            with self.subTest(seconds=seconds):
                self.now = NOW + timedelta(seconds=seconds)
                self.assertRefusedWithoutSession(plan_hash)
        self.now = NOW + timedelta(seconds=59.5)
        self.assertEqual("building", self.approve(plan_hash)["end"])

    def test_repeated_approval_starts_no_session(self):
        plan_hash = self.intake()["plan_hash"]
        self.approve(plan_hash)
        self.assertRefusedWithoutSession(plan_hash, RunState.BUILDING)

    def test_root_that_became_a_file_is_refused(self):
        plan_hash = self.intake()["plan_hash"]
        Path(self.root).write_text("x", encoding="utf-8")
        self.assertRefusedWithoutSession(plan_hash)

    def test_root_that_became_a_link_is_refused(self):
        plan_hash = self.intake()["plan_hash"]
        (self.dir / "other").mkdir()
        IntakeTargetTests.junction(self, self.root, self.dir / "other")
        self.assertRefusedWithoutSession(plan_hash)

    def test_run_interrupted_by_another_boot_is_not_reported_building(self):
        plan_hash = self.intake()["plan_hash"]
        create = AgentCore.create_project_slice_tasks

        def late(core, *args, **kwargs):
            core.recover_project_runs("f" * 16, now=self.now)
            return create(core, *args, **kwargs)
        with mock.patch.object(AgentCore, "create_project_slice_tasks", late):
            self.assertEqual({"end": "tasks_incomplete", "run": RUN}, self.approve(plan_hash))
        self.assertIs(RunState.INTERRUPTED, self.state())


class FakeRunner:
    """The runner of the claude program: keeps each start, answers at once with one exit code and reply."""

    def __init__(self, text, code=0):
        self.text, self.code, self.starts = text, code, []

    def start(self, argv, cwd, env, stdin, verify_cwd):
        verify_cwd()
        self.starts.append((argv, Path(cwd), list(Path(cwd).iterdir()), stdin))
        return self

    def poll(self, _handle):
        return self.code

    def kill(self, _handle):
        pass

    def output(self, _handle):
        return json.dumps({"result": self.text, "is_error": self.code != 0, "subtype": "success"})


class IntakePlanModelTests(IntakeBase):
    """The child's own plan model, over a fake program."""

    PROGRAM = str(Path(sys.executable).resolve())  # an absolute path; only the fake runner gets it

    def setUp(self):
        super().setUp()
        kept = {k: v for k, v in os.environ.items() if not k.upper().startswith("ANTHROPIC_")}
        patch = mock.patch.dict(os.environ, kept, clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        self.looked = 0

    def model(self, runner, command=PROGRAM):
        def find(environ, _cwd):
            self.looked += 1
            self.assertEqual({}, environ)
            return SimpleNamespace(command=command)
        return work_intake.PlanModel(find=find, runner=runner)

    def test_neg_no_program_ends_no_model(self):
        def broken(_environ, _cwd):
            raise OSError("no such program")
        runner = FakeRunner(self.plan())
        for name, find in {
                "nothing found": lambda *_: None, "refused": lambda *_: Refused("no_claude", "x"),
                "lookup fails": broken, "empty": lambda *_: SimpleNamespace(command=""),
                "not text": lambda *_: SimpleNamespace(command=Path(self.PROGRAM)),
                "relative": lambda *_: SimpleNamespace(command="claude")}.items():
            with self.subTest(name):
                model = work_intake.PlanModel(find=find, runner=runner)
                self.assertEqual({"end": "no_model"}, self.run_main(self.argv("intake"), model))
                self.assertIsNone(self.memory.latest_work_run(RUN))
        self.assertEqual([], runner.starts)

    def test_neg_a_refused_call_ends_no_model_and_is_not_repeated(self):
        runner = FakeRunner(self.plan(), code=1)
        self.assertEqual({"end": "no_model"}, self.run_main(self.argv("intake"), self.model(runner)))
        self.assertEqual((1, 1), (len(runner.starts), self.looked))
        self.assertIsNone(self.memory.latest_work_run(RUN))

    def test_the_found_program_makes_the_plan_within_the_limits(self):
        runner = FakeRunner(self.plan())
        report = self.run_main(self.argv("intake"), self.model(runner))
        self.assertEqual("awaiting_approval", report["end"])
        (argv, cwd, inside, _stdin), = runner.starts
        self.assertEqual(self.PROGRAM, argv[0])
        for flag, value in (("--max-turns", "1"), ("--max-budget-usd", "0.5000"), ("--tools", "")):
            self.assertEqual(value, argv[argv.index(flag) + 1], flag)
        self.assertEqual([], inside)
        self.assertFalse(cwd.exists())  # a private folder of this one call

    def test_one_lookup_serves_every_plan_attempt(self):
        runner = FakeRunner(self.plan(slices=[], child_count=0))  # a plan that the planner refuses and asks again
        self.assertEqual({"end": "plan_failed", "refusals": ["uncovered_example", "no_slices"]},
                         self.run_main(self.argv("intake"), self.model(runner)))
        self.assertEqual((3, 1), (len(runner.starts), self.looked))

    def test_neg_the_program_is_not_looked_up_for_any_other_run(self):
        runner = FakeRunner(self.plan())
        model = self.model(runner)
        plan_hash = self.intake()["plan_hash"]
        good = self.brief_path.read_text(encoding="utf-8")
        ends = [self.run_main(self.argv(mode, **more), model)["end"] for mode, more in (
            ("show", {}), ("intake", {}), ("approve", {"plan_hash": plan_hash}), ("reject", {"plan_hash": plan_hash}))]
        self.brief_path.write_text("{}", encoding="utf-8")
        ends.append(self.run_main(self.argv("intake", item="f" * 16), model)["end"])
        self.brief_path.write_text(good, encoding="utf-8")
        self.assertEqual(["awaiting_approval", "already_taken", "building", "approval_refused", "bad_brief"], ends)
        self.assertEqual((0, []), (self.looked, runner.starts))

    def test_the_program_entry_passes_the_production_plan_model(self):
        tree = ast.parse(Path(work_intake.__file__).read_text(encoding="utf-8"))
        entry, = (n for n in tree.body if isinstance(n, ast.If) and ast.unparse(n.test) == "__name__ == '__main__'")
        calls, left = [], []
        names = {**vars(work_intake), "main": lambda *args, **more: calls.append((args, more)) or 7,
                 "sys": SimpleNamespace(argv=["work_intake", "--mode", "intake"], exit=left.append)}
        exec(compile(ast.Module(entry.body, []), work_intake.__file__, "exec"), names)  # the entry's own lines, main replaced
        ((args, more),) = calls
        self.assertEqual(((["--mode", "intake"],), ["plan_model"], [7]), (args, list(more), left))
        model = more["plan_model"]
        self.assertIs(work_intake.PlanModel, type(model))
        self.assertEqual((None, None), (model._find, model._runner))  # the real lookup and runner, not used before a call


class IntakeRunnerTests(unittest.TestCase):
    """The process runner, over this Python: no shell, no window, no model."""

    def go(self, code, stdin="", cap=1000):
        runner = work_intake._Runner(cap)
        self.verified = 0

        def verify():
            self.verified += 1
        handle = runner.start([sys.executable, "-I", "-S", "-c", code], os.getcwd(), dict(os.environ), stdin, verify)
        self.addCleanup(handle[0].wait)
        self.addCleanup(handle[0].kill)
        return runner, handle

    def test_text_goes_in_and_comes_out(self):
        runner, handle = self.go("import sys;sys.stdout.buffer.write(sys.stdin.buffer.read())", "tarif ışık")
        handle[0].wait(60)
        self.assertEqual((1, 0, "tarif ışık"), (self.verified, runner.poll(handle), runner.output(handle)))

    def test_neg_output_is_kept_only_to_its_cap(self):
        runner, handle = self.go("print('x' * 300000)", cap=1000)
        self.assertEqual(0, handle[0].wait(60))  # read to its end: a full pipe never blocks the program
        self.assertEqual("x" * 1000, runner.output(handle))

    def test_neg_a_program_that_ends_before_its_input_is_no_error(self):
        runner, handle = self.go("raise SystemExit(3)", "x" * 5_000_000)
        with mock.patch.object(threading, "excepthook") as hook:
            handle[0].wait(60)
            self.assertEqual("", runner.output(handle))
            for thread in threading.enumerate():
                if "_write" in thread.name:
                    thread.join(60)
        hook.assert_not_called()
        self.assertEqual(3, runner.poll(handle))

    def test_neg_a_failed_folder_check_starts_nothing(self):
        def moved():
            raise OSError("folder changed")
        with mock.patch.object(subprocess, "Popen") as popen, self.assertRaises(OSError):
            work_intake._Runner(10).start(["x"], ".", {}, "", moved)
        popen.assert_not_called()

    def test_neg_a_program_whose_reader_never_started_is_ended(self):
        real, made = subprocess.Popen, []

        def popen(*args, **kwargs):
            made.append(real(*args, **kwargs))
            return made[0]
        with mock.patch.object(subprocess, "Popen", popen), \
                mock.patch.object(threading.Thread, "start", side_effect=RuntimeError("no thread")), \
                self.assertRaises(RuntimeError):
            self.go("import sys;sys.stdin.read()")
        self.addCleanup(made[0].stdout.close)
        self.addCleanup(made[0].stdin.close)
        self.assertIsNotNone(made[0].poll())

    def test_neg_output_that_stays_open_is_refused_until_the_program_is_ended(self):
        runner, handle = self.go("import time;time.sleep(600)")
        with mock.patch.object(work_intake, "_END_S", 0.05), self.assertRaises(OSError):
            runner.output(handle)
        self.assertIsNone(runner.poll(handle))
        runner.kill(handle)
        self.assertIsNotNone(runner.poll(handle))
        self.assertEqual("", runner.output(handle))

    def told(self, code, *args):
        """A program of a runner that reads the error text."""
        runner, told = work_intake._Runner(1000), []
        runner.tell = told.append
        handle = runner.start([sys.executable, "-I", "-S", "-c", code, *args], os.getcwd(), dict(os.environ), "",
                              lambda: None)
        self.addCleanup(handle[0].wait)
        self.addCleanup(handle[0].kill)
        self.assertEqual([handle], told)
        return runner, handle

    def test_neg_a_program_that_floods_its_error_output_is_not_blocked_and_the_tail_is_capped(self):
        runner, handle = self.told("import sys;sys.stderr.write('x' * 3000000 + 'END');print('out')")
        self.assertEqual(0, handle[0].wait(60))  # read to its end: a full pipe never blocks the program
        handle[3].join(60)
        tail, cut = runner.error_tail(handle)
        self.assertEqual((b"x" * 1997 + b"END", True), (tail, cut))
        self.assertEqual("out", runner.output(handle).strip())

    def test_the_tail_is_whole_up_to_its_cap(self):
        for size, cut in ((0, False), (2000, False), (2001, True)):
            with self.subTest(size):
                runner, handle = self.told(f"import sys;sys.stderr.write('x' * {size});sys.exit(3)")
                self.assertEqual(3, handle[0].wait(60))
                handle[3].join(60)
                self.assertEqual((b"x" * min(size, 2000), cut), runner.error_tail(handle))

    def test_neg_a_child_that_keeps_the_handle_open_does_not_hold_the_end(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            free = Path(tmp, "free")
            child = "import os,sys,time\nfor _ in range(1200):\n if os.path.exists(sys.argv[1]): break\n time.sleep(.05)"
            runner, handle = self.told(
                "import subprocess,sys;sys.stderr.write('last words');sys.stderr.flush();"
                "subprocess.Popen([sys.executable,'-I','-S','-c',sys.argv[1],sys.argv[2]],stdin=subprocess.DEVNULL,"
                "stdout=subprocess.DEVNULL);sys.exit(3)", child, str(free))
            try:
                self.assertEqual(3, handle[0].wait(60))
                for _ in range(6000):  # the reader has the words soon after they were written
                    if handle[4][0][0]:
                        break
                    handle[3].join(0.01)
                else:
                    self.fail("the reader never got the words")
                with mock.patch.object(work_intake, "_ERROR_S", 0.05):
                    self.assertEqual((b"last words", False), runner.error_tail(handle))
                self.assertTrue(handle[3].is_alive())  # answered while the handle was still open
            finally:
                free.touch()
                handle[3].join(60)
            self.assertFalse(handle[3].is_alive())

    def test_neg_the_end_waits_for_the_error_reader_one_second_at_most(self):
        seen = []
        handle = (None, None, None, mock.Mock(join=seen.append), [(b"x", True)])
        self.assertEqual((b"x", True), work_intake._Runner.error_tail(handle))
        self.assertEqual([1.0], seen)

    def test_without_a_listener_no_error_text_is_read(self):
        with mock.patch.object(subprocess, "Popen", side_effect=OSError("not started")) as popen:
            for tell, want in ((None, subprocess.DEVNULL), (print, subprocess.PIPE)):
                runner = work_intake._Runner(10)
                self.assertIsNone(runner.tell)
                runner.tell = tell
                with self.assertRaises(OSError):
                    runner.start(["x"], ".", {}, "", lambda: None)
                self.assertEqual(want, popen.call_args.kwargs["stderr"])


class IntakeCardAgainTests(IntakeBase):
    """The card of a waiting run after a restart, and the new start after a No."""

    def show(self, **changes):
        def never(_context):
            self.fail("a plan was asked")
        return self.run_main(self.argv("show", **changes), never)

    def reject(self, plan_hash, **changes):
        return self.run_main(self.argv("reject", plan_hash=plan_hash, **changes))

    def events(self, run_id=RUN):
        return tuple(self.memory.work_events(run_id))

    def restart(self):
        self.core.recover_project_runs("f" * 16, now=self.now)
        self.assertIs(RunState.INTERRUPTED, self.state())

    def switch(self, content):
        path = self.dir / "switch.on"
        path.unlink(missing_ok=True)
        if content is not None:
            path.write_bytes(content)
        return str(path)

    def test_neg_a_phone_decision_reads_the_switch_itself_and_off_writes_nothing(self):
        """F1: the child is the last reader; a missing, empty or changed switch file is off, for yes and for no."""
        plan_hash = self.intake()["plan_hash"]
        before, sessions = self.events(), len(self.memory.list_sessions(50))
        for decide in (self.approve, self.reject):
            for content in (None, b"", b"off", b"on\n", b"on ", b"ON", b"o"):
                with self.subTest(decide=decide.__name__, content=content):
                    self.assertEqual({"end": "phone_off"}, decide(plan_hash, phone_switch=self.switch(content)))
                    self.assertEqual(before, self.events())
                    self.assertEqual(sessions, len(self.memory.list_sessions(50)))
                    self.assertIs(RunState.AWAITING_APPROVAL, self.state())
        self.assertEqual("building", self.approve(plan_hash, phone_switch=self.switch(b"on"))["end"])

    def test_a_phone_rejection_with_the_switch_on_is_saved(self):
        plan_hash = self.intake()["plan_hash"]
        self.assertEqual("rejected", self.reject(plan_hash, phone_switch=self.switch(b"on"))["end"])

    def test_neg_a_switch_turned_off_after_the_session_started_still_stops_the_approval(self):
        """F1: the last read stands right before the ledger write, after every wait of the child."""
        plan_hash = self.intake()["plan_hash"]
        before, reads = self.events(), []

        def on(pairs):
            reads.append(pairs[work_intake.PHONE_SWITCH])
            return len(reads) < 2
        with mock.patch.object(work_intake, "_phone_on", on):
            self.assertEqual({"end": "phone_off"}, self.approve(plan_hash, phone_switch=self.switch(b"on")))
        self.assertEqual(2, len(reads))
        self.assertEqual(before, self.events())
        self.assertIs(RunState.AWAITING_APPROVAL, self.state())

    def test_neg_a_switch_turned_off_between_the_reads_leaves_no_session(self):
        """PK6NET1: no press the switch stopped leaves an empty session, whichever of the two reads saw it."""
        plan_hash = self.intake()["plan_hash"]
        sessions = len(self.memory.list_sessions(50))
        for answers in ([False], [True, False]):
            with self.subTest(reads=answers), mock.patch.object(work_intake, "_phone_on", side_effect=answers):
                self.assertEqual({"end": "phone_off"}, self.approve(plan_hash, phone_switch=self.switch(b"on")))
                self.assertEqual(sessions, len(self.memory.list_sessions(50)))
        self.assertEqual("building", self.approve(plan_hash, phone_switch=self.switch(b"on"))["end"])
        self.assertEqual(sessions + 1, len(self.memory.list_sessions(50)))

    def test_neg_a_session_that_cannot_be_saved_leaves_the_card_to_be_pressed_again(self):
        """PK6NET1FIX F1: no yes is saved without its session, from either window; the same card then builds."""
        plan_hash = self.intake()["plan_hash"]
        sessions = len(self.memory.list_sessions(50))
        for error in (sqlite3.OperationalError("database is locked"), sqlite3.OperationalError("database or disk is full"),
                      OSError("disk")):
            for phone in ({}, {"phone_switch": self.switch(b"on")}):
                with self.subTest(error=str(error), phone=bool(phone)):
                    before = self.events()
                    with mock.patch.object(SQLiteMemoryStore, "save_session", side_effect=error):
                        self.assertEqual({"end": "approval_refused"}, self.approve(plan_hash, **phone))
                    self.assertEqual(before, self.events())
                    self.assertIs(RunState.AWAITING_APPROVAL, self.state())
        self.assertEqual(sessions, len(self.memory.list_sessions(50)))
        self.assertNoTasks()
        self.assertEqual("building", self.approve(plan_hash, phone_switch=self.switch(b"on"))["end"])
        self.assertEqual(sessions + 1, len(self.memory.list_sessions(50)))

    def test_neg_a_switch_turned_off_while_the_session_is_saved_still_stops_the_approval(self):
        """PK6NET1FIX F1: the session save can wait for the database, so the switch is read once more after it."""
        plan_hash, path = self.intake()["plan_hash"], self.switch(b"on")
        before, real = self.events(), AgentCore.start_session

        def start(core, goal):
            session = real(core, goal)
            Path(path).write_bytes(b"")  # what the host's phone_off() does to the file
            return session
        with mock.patch.object(AgentCore, "start_session", start):
            self.assertEqual({"end": "phone_off"}, self.approve(plan_hash, phone_switch=path))
        self.assertEqual(before, self.events())
        self.assertIs(RunState.AWAITING_APPROVAL, self.state())
        self.assertEqual("building", self.approve(plan_hash, phone_switch=self.switch(b"on"))["end"])

    def test_neg_the_switch_flag_is_taken_only_for_a_decision_and_never_names_the_report(self):
        plan_hash = self.intake()["plan_hash"]
        for mode in ("intake", "show"):
            self.assertIsNone(work_intake._pairs(self.argv(mode, phone_switch=self.switch(b"on"))), mode)
        for mode in ("approve", "reject"):
            self.assertIsNotNone(work_intake._pairs(self.argv(mode, plan_hash=plan_hash, phone_switch=self.switch(b"on"))))
            self.assertIsNone(work_intake._pairs(
                self.argv(mode, plan_hash=plan_hash, phone_switch=str(self.report_path))), mode)
            self.assertIsNone(work_intake._pairs(self.argv(mode, plan_hash=plan_hash) + [work_intake.PHONE_SWITCH, ""]))
        self.assertIn("phone_off", work_intake.ENDS)

    def test_neg_showing_a_card_again_makes_no_plan_and_no_call(self):
        for name, large in (("small", False), ("large", True)):
            with self.subTest(name):
                first = self.intake(self.plan(**(CLASSES if large else {})))
                card = {"end": "awaiting_approval", "run": RUN, "plan_hash": first["plan_hash"], "plan_size": name}
                before = self.events()
                self.assertEqual([card, card], [self.show(), self.show()])
                self.assertEqual(before, self.events())
                self.restart()
                before = self.events()
                self.assertEqual(card, self.show(boot="f" * 16))
                self.assertEqual(before, self.events())
            self.memory = SQLiteMemoryStore(self.dir / "large.db")
            self.db, self.core = self.dir / "large.db", AgentCore(ToolRegistry(), self.memory)

    def test_neg_only_a_waiting_run_is_shown(self):
        self.assertEqual({"end": "already_taken"}, self.show())  # no run
        plan_hash = self.intake()["plan_hash"]
        self.approve(plan_hash)
        self.assertEqual({"end": "already_taken"}, self.show())  # it builds
        self.restart()
        self.assertEqual({"end": "already_taken"}, self.show())  # interrupted while it built

    def test_neg_a_rejected_run_is_not_shown(self):
        self.reject(self.intake()["plan_hash"])
        self.assertEqual({"end": "already_taken"}, self.show())

    def test_neg_a_brief_that_cannot_be_read_never_makes_the_plan_smaller(self):
        first = self.intake()
        self.assertEqual("small", first["plan_size"])
        self.brief_path.write_text("[]", encoding="utf-8")
        self.assertEqual({**first, "plan_size": "large"}, self.show())

    def test_an_answer_counts_after_a_restart(self):
        plan_hash = self.intake()["plan_hash"]
        self.restart()
        self.assertEqual("building", self.approve(plan_hash, boot="f" * 16)["end"])
        self.assertIs(RunState.BUILDING, self.state())

    def test_neg_a_reject_needs_the_waiting_run_and_its_hash(self):
        self.assertEqual({"end": "unknown_run"}, self.reject("0" * 64))
        plan_hash = self.intake()["plan_hash"]
        before = self.events()
        self.assertEqual({"end": "approval_refused"}, self.reject("0" * 64))
        self.assertEqual(before, self.events())
        self.approve(plan_hash)
        before = self.events()
        self.assertEqual({"end": "approval_refused"}, self.reject(plan_hash))
        self.assertEqual((before, RunState.BUILDING), (self.events(), self.state()))
        self.restart()  # it was interrupted while it built: an approved run is not put back to its card
        before = self.events()
        self.assertEqual({"end": "approval_refused"}, self.reject(plan_hash, boot="f" * 16))
        self.assertEqual((before, RunState.INTERRUPTED), (self.events(), self.state()))
        with mock.patch.object(AgentCore, "advance_project_run") as move, \
                mock.patch.object(AgentCore, "reject_project_plan") as end:  # the ledger would refuse too: not even asked
            self.assertEqual({"end": "approval_refused"}, self.reject(plan_hash, boot="f" * 16))
        self.assertEqual((0, 0), (move.call_count, end.call_count))

    def test_a_reject_ends_the_run_once(self):
        plan_hash = self.intake()["plan_hash"]
        self.restart()
        self.assertEqual({"end": "rejected", "run": RUN, "plan_hash": plan_hash},
                         self.reject(plan_hash, boot="f" * 16))
        self.assertIs(RunState.CANCELLED, self.state())
        self.assertNoTasks()
        for again in (self.reject, self.approve):
            self.assertEqual({"end": "approval_refused"}, again(plan_hash))

    def test_a_ledger_that_refuses_the_reject_is_reported(self):
        plan_hash = self.intake()["plan_hash"]
        with mock.patch.object(AgentCore, "reject_project_plan", side_effect=WorkLedgerError("x")):
            self.assertEqual({"end": "approval_refused"}, self.reject(plan_hash))

    def test_a_rejected_item_gets_a_new_run_and_a_new_plan(self):
        first = self.intake()
        self.reject(first["plan_hash"])
        for number in (2, 3):
            run_id = f"{RUN}-{number}"
            again = self.intake(self.plan(goal=f"plan {number}"))
            self.assertEqual(("awaiting_approval", run_id, 1), (again["end"], again["run"], self.asked))
            self.assertNotEqual(first["plan_hash"], again["plan_hash"])
            self.assertEqual((run_id, again["plan_hash"]), (self.show()["run"], self.show()["plan_hash"]))
            self.assertEqual("rejected", self.reject(again["plan_hash"], run=run_id)["end"])
        last = self.intake(self.plan(goal="plan 4"))
        self.assertEqual("building", self.approve(last["plan_hash"], run=RUN + "-4")["end"])
        self.assertIs(RunState.CANCELLED, self.state())

    def test_neg_a_run_that_was_cancelled_otherwise_is_not_started_anew(self):
        self.approve(self.intake()["plan_hash"])
        self.core.advance_project_run(RUN, RunState.CANCELLED, boot_id=BOOT, at=self.now)
        self.assertEqual({"end": "already_taken"}, self.intake(self.plan(goal="another")))
        self.assertEqual(0, self.asked)

    def test_neg_one_item_has_a_bounded_number_of_runs(self):
        with mock.patch.object(work_intake, "MAX_RUNS", 2):
            for number in (1, 2):
                report = self.intake(self.plan(goal=f"plan {number}"))
                self.reject(report["plan_hash"], run=report["run"])
            self.assertEqual({"end": "already_taken"}, self.intake(self.plan(goal="plan 3")))
        self.assertEqual(0, self.asked)

    def test_neg_only_the_form_of_a_run_id_is_taken(self):
        for tail in ("-", "-0", "-1", "-02", "-100", "-2x", "-2-3", "\n"):
            with self.subTest(tail=tail):
                self.assertEqual({"end": "bad_args"}, self.approve("0" * 64, run=RUN + tail))
        self.assertEqual({"end": "unknown_run"}, self.approve("0" * 64, run=RUN + "-99"))

    # -- a yes whose answer was lost: the ledger is asked, and only read ------------------------------------------

    def read(self, plan_hash, run=RUN, db=None):
        got = work_intake.read_approval(self.db if db is None else db, run, plan_hash, clock=lambda: self.now)
        self.assertIs(work_intake.ApprovalRead, type(got))
        return got.said

    def check(self, plan_hash, **changes):
        return self.run_main(self.argv("check", plan_hash=plan_hash, **changes))

    def rows(self):
        with contextlib.closing(sqlite3.connect(self.db)) as db:
            return list(db.iterdump())

    def test_neg_a_yes_for_another_plan_hash_is_no_yes(self):
        plan_hash = self.intake()["plan_hash"]
        other = ("0" if plan_hash[0] != "0" else "1") + plan_hash[1:]
        self.assertEqual(("still_waiting", "not_known"), (self.read(plan_hash), self.read(other)))
        self.approve(plan_hash)
        self.assertEqual(("approved", "not_known"), (self.read(plan_hash), self.read(other)))
        self.assertEqual({"end": "approved", "run": RUN, "plan_hash": plan_hash}, self.check(plan_hash))
        self.assertEqual({"end": "not_known"}, self.check(other))
        self.assertEqual("not_known", self.read(plan_hash, run=RUN + "-2"))  # nor for another run

    def test_neg_the_read_never_writes(self):
        plan_hash = self.intake()["plan_hash"]
        for said in ("still_waiting", "approved"):
            with self.subTest(said):
                before = self.rows()
                self.assertEqual((said, "not_known"), (self.read(plan_hash), self.read("0" * 64)))
                self.assertEqual(said, self.check(plan_hash)["end"])
                self.assertEqual(before, self.rows())
            self.approve(plan_hash)
        with self.assertRaisesRegex(sqlite3.OperationalError, "readonly"), \
                contextlib.closing(work_intake._ReadOnlyStore(self.db)._connect()) as db:
            db.execute("DELETE FROM work_run")
        with mock.patch.object(SQLiteMemoryStore, "_connect", side_effect=AssertionError("opened for writing")):
            self.assertEqual("approved", self.read(plan_hash))

    def test_neg_a_store_that_is_not_there_is_not_made(self):
        for db in (self.dir / "none.db", self.dir / "no folder" / "x.db"):
            self.assertEqual("not_known", self.read("0" * 64, db=db))
        self.assertEqual([], list(self.dir.glob("no*")))
        (self.dir / "text.db").write_text("no database", encoding="utf-8")
        for db in (self.dir / "text.db", self.dir, None, 7, b"x", "\0"):
            self.assertEqual("not_known", work_intake.read_approval(db, RUN, "0" * 64).said)

    def test_neg_odd_values_and_a_failing_read_are_not_known(self):
        plan_hash = self.intake()["plan_hash"]
        self.approve(plan_hash)

        class Text(str):
            pass
        for run, asked in ((None, plan_hash), (RUN, None), (RUN.upper(), plan_hash), (RUN + "\n", plan_hash), (RUN, plan_hash.upper()),
                           (RUN, plan_hash + " "), (Text(RUN), plan_hash), (RUN, Text(plan_hash)), ([RUN], plan_hash), (7, 7), ("", "")):
            with self.subTest(run=run, asked=asked):
                self.assertEqual("not_known", self.read(asked, run=run))
        for name in ("latest_work_run", "work_events", "work_steps"):
            for error in (sqlite3.OperationalError("database is locked"), OSError("x"), KeyError("plan")):
                with self.subTest(name, error=error), mock.patch.object(SQLiteMemoryStore, name, side_effect=error):
                    self.assertEqual("not_known", self.read(plan_hash))
        self.assertEqual("approved", self.read(plan_hash))

    def test_neg_a_yes_that_no_longer_stands_is_not_known(self):
        plan_hash = self.intake()["plan_hash"]
        self.approve(plan_hash)
        now, self.now = self.now, self.now + timedelta(days=400)  # the plan and its approval have expired
        self.assertEqual("not_known", self.read(plan_hash))
        self.now = now
        self.assertEqual("approved", self.read(plan_hash))
        self.restart()  # another boot took the run over
        self.assertEqual("not_known", self.read(plan_hash))

    def test_neg_a_yes_of_somebody_else_is_not_known(self):
        plan_hash = self.intake()["plan_hash"]
        self.approve(plan_hash)
        real = work_intake._payloads

        def other(core, run_id):
            return [{**p, "approval": {**p["approval"], "approver": "policy"}} if "approval" in p else p for p in real(core, run_id)]
        with mock.patch.object(work_intake, "_payloads", other):
            self.assertEqual("not_known", self.read(plan_hash))

    def test_neg_a_yes_with_half_of_its_steps_is_not_known(self):
        plan_hash = self.intake(self.plan(targets=["a.py", "b.py"], slices=[
            SLICE, {**SLICE, "slice_id": "s2", "targets": ["b.py"]}]))["plan_hash"]
        real, saved = SQLiteMemoryStore.save_task, []

        def save_task(store, *args, **kwargs):
            if saved:
                raise OSError("disk full")
            saved.append(1)
            return real(store, *args, **kwargs)
        with mock.patch.object(SQLiteMemoryStore, "save_task", save_task):
            self.assertEqual("tasks_incomplete", self.approve(plan_hash)["end"])
        self.assertIs(RunState.BUILDING, self.state())
        self.assertEqual("not_known", self.read(plan_hash))

    def test_a_yes_told_as_incomplete_stands_when_all_its_steps_do(self):
        plan_hash = self.intake()["plan_hash"]
        create = AgentCore.create_project_slice_tasks

        def broken(core, *args, **kwargs):
            create(core, *args, **kwargs)
            raise OSError("x")
        with mock.patch.object(AgentCore, "create_project_slice_tasks", broken):
            self.assertEqual("tasks_incomplete", self.approve(plan_hash)["end"])
        self.assertEqual("approved", self.read(plan_hash))

    def test_neg_a_run_that_has_begun_is_not_known(self):
        plan_hash = self.intake()["plan_hash"]
        self.approve(plan_hash)
        with contextlib.closing(sqlite3.connect(self.db)) as db, db:
            self.assertEqual(1, db.execute("UPDATE work_step SET state = 'running' WHERE ordinal = 1").rowcount)
        self.assertEqual("not_known", self.read(plan_hash))

    def test_a_no_is_read_as_a_no(self):
        plan_hash = self.intake()["plan_hash"]
        self.reject(plan_hash)
        self.assertEqual({"end": "rejected", "run": RUN, "plan_hash": plan_hash}, self.check(plan_hash))

    def test_a_large_plan_that_waits_after_a_restart_still_waits(self):
        plan_hash = self.intake(self.plan(**CLASSES))["plan_hash"]
        self.restart()
        self.assertEqual("still_waiting", self.read(plan_hash))


if __name__ == "__main__":
    unittest.main()
