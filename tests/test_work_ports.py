"""PM26A S3: the judgement ports read only the commit pinned in the JARVIS repo."""

import hashlib
import inspect
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import types
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from unittest import mock

from jarvis import n6_boot, n6_lease, stage_git, work_driver, work_ports, work_proc
from jarvis.memory import SQLiteMemoryStore
from jarvis.work_checks import CheckResult
from jarvis.work_ledger import (EventKind, RunState, StepState, WorkEvent, WorkLedgerError, WorkRun, WorkStep,
                                event_payload_json, step_key)
from jarvis.work_ports import _changes, build_ports
from jarvis.work_regress import TestResult
from jarvis.write_stage import Stage, StageError, StageManager
from jarvis.workers.base import WorkerResult
from tests.test_work_driver import KEY_A, RUN as DRIVEN, T0 as DRIVEN_AT, FakePorts

RUN = "run1"
T0 = datetime(2026, 10, 1, tzinfo=timezone.utc)
ACCEPTED = types.SimpleNamespace(outcome="accepted", logged=(), blocking=(), reason="")


def booted(ports):
    """N6-12FIX: the driver fails closed without boot ports; give it an empty, unheld boot."""
    ports.boot_scan = lambda: n6_boot.Report("w", "", None, (), Path("n6.lease"), 0.0)
    ports.boot_record = ports.boot_resume = lambda item: None
    return ports


def _check(stdout, *, exit_code=0, timed_out=False, truncated=False):
    return CheckResult(("python", "-m", "unittest"), "unittest", exit_code, 0.1, stdout, "",
                       truncated, timed_out)


def _commit(manager, path, name, text):
    def run(*args, input=None):
        data = input.encode() if input is not None else None
        return manager._git(path, *args, input=data).decode("utf-8", "replace")
    file = Path(path) / name
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(text)
    run("add", "--all")
    tree = run("write-tree").strip()
    parent = run("rev-parse", "HEAD").strip()
    sha = run("commit-tree", tree, "-p", parent, input="test change\n").strip()
    run("update-ref", "HEAD", sha, parent)
    return sha


class Base(unittest.TestCase):
    BASE_FILES = ()

    @classmethod
    def setUpClass(cls):
        # TESTFIX2: build the project repo once per class; every test copies it into its own temp dir.
        template = tempfile.TemporaryDirectory(dir=os.environ.get("TEMP"),
                                               ignore_cleanup_errors=True)
        cls.addClassCleanup(template.cleanup)
        manager = StageManager(Path(template.name) / "stages")
        cls._template = manager.create_repo(Path(template.name) / "project")
        for name, text in cls.BASE_FILES:
            _commit(manager, cls._template, name, text)

    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=os.environ.get("TEMP"),
                                           ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.ticks = 0
        self.manager = StageManager(self.home / "stages")
        self.repo = self.home / "project"
        shutil.copytree(self._template, self.repo)
        self.db = self.home / "work.db"
        self.check_outputs = ["Ran 3 tests in 0.1s\n\nOK\n"] * 8
        self.check_effect = None
        self.exported = []
        self.hashed = []
        self.diffs = []
        self.ports = self.build()
        self.step = WorkStep(RUN, step_key(RUN, 1, "one"), 1, "one", StepState.PENDING,
                             self.clock())

    def clock(self):
        self.ticks += 1
        return T0 + timedelta(seconds=self.ticks)

    def git(self, cwd, *args, input=None):
        data = input.encode() if input is not None else None
        return self.manager._git(cwd, *args, input=data).decode("utf-8", "replace")

    def build(self, targets=None, run_id=RUN, lease_target="project/", **more):
        def fake_run_check(argv, *, stage, jarvis_repo):
            allowed = stage / "allowed.txt"
            self.exported.append((stage, (stage / ".git").exists(),
                                  allowed.read_text() if allowed.exists() else None))
            if self.check_effect:
                self.check_effect(stage)
            return _check(self.check_outputs.pop(0))

        def fixture_hash(directory):
            allowed = directory / "allowed.txt"
            self.hashed.append((directory, (directory / ".git").exists(),
                                allowed.read_text() if allowed.exists() else None))
            return "a" * 64

        def review(stage, diff):
            self.diffs.append(diff)
            return ACCEPTED

        given = dict(
            store=SQLiteMemoryStore(self.db), manager=self.manager, target=self.repo,
            lease_target=lease_target, run_id=run_id, boot_id="boot-1", clock=self.clock,
            lease=timedelta(minutes=5), targets=targets or {"allowed.txt": "file"},
            jarvis_repo=False, checks=[("python", "-m", "unittest")],
            base_result=TestResult(3, frozenset()), locked_fixture_hash="a" * 64,
            fixture_hash=fixture_hash, review=review, plan_hash="p" * 64, worker=None,
            route=None, task=None, budget_exhausted=None, needs_input=None, verify_cwd=None,
            link_rescan=None, run_check=fake_run_check)
        return build_ports(**{**given, **more})

    def commit_in(self, path, name, text):
        return _commit(self.manager, path, name, text)

    def based_stage(self):
        if not self.BASE_FILES:
            self.commit_in(self.repo, "keep.txt", "keep\n")
            self.commit_in(self.repo, "sub/x.txt", "x\n")
        return self.ports.stage_create(self.step)

    def jarvis_repo(self, stage):
        return self.manager.root.parent / (self.manager.root.name + "-repos") / RUN

    def pin_ref(self, stage):
        return f"refs/jarvis/judged/{RUN}/{self.step.key}"

    def pinned(self, stage):
        return stage_git.run(self.jarvis_repo(stage), "for-each-ref", "--format=%(objectname)",
                             self.pin_ref(stage)).decode("ascii").strip()

    def common_dir(self, stage):
        common = Path(self.git(stage.path, "rev-parse", "--git-common-dir").strip())
        return common if common.is_absolute() else stage.path / common

    def ref_file(self, stage):
        return self.common_dir(stage) / "refs" / "heads" / stage.branch

    def later_results(self, stage):
        results = self.ports.run_checks(stage)
        verdict = self.ports.regress(results)
        findings = self.ports.review(stage)
        receipt = self.ports.evidence(self.step, stage, results, verdict)
        return (verdict.passed, findings, receipt.diff_sha, receipt.verdict,
                self.ports.tree_hash(stage))


class ScopeTests(Base):
    def test_scope_is_judged_from_the_jarvis_repo(self):
        stage = self.based_stage()
        tip = self.commit_in(stage.path, "allowed.txt", "ok\n")
        (stage.path / "uncommitted.txt").write_text("never judged\n")
        self.assertEqual(self.ports.scope_check(stage), [])
        self.assertEqual(self.pinned(stage), tip)
        repo = self.jarvis_repo(stage)
        self.assertEqual(stage_git.run(repo, "cat-file", "-t", tip).strip(), b"commit")
        self.assertEqual(_changes(repo, stage.base, tip)[0]["path"], "allowed.txt")

    def test_out_of_scope_commit_is_refused_and_pinned_for_later_rejection(self):
        stage = self.based_stage()
        tip = self.commit_in(stage.path, "other.txt", "no\n")
        self.assertEqual([r.code for r in self.ports.scope_check(stage)], ["out_of_scope"])
        self.assertEqual(self.pinned(stage), tip)

    def test_change_dicts_cover_status_mode_size_and_binary(self):
        stage = self.based_stage()
        (stage.path / "keep.txt").unlink()
        (stage.path / "sub" / "x.txt").write_bytes(b"changed\n")
        (stage.path / "blob.bin").write_bytes(b"\0\1\2\3")
        tip = self.commit_in(stage.path, "new.txt", "new\n")
        self.ports.scope_check(stage)
        changes = {c["path"]: c for c in _changes(self.jarvis_repo(stage), stage.base, tip)}
        self.assertEqual(sorted(changes), ["blob.bin", "keep.txt", "new.txt", "sub/x.txt"])
        self.assertEqual(changes["keep.txt"]["status"], "D")
        self.assertEqual(changes["keep.txt"]["new_mode"], "000000")
        self.assertEqual(changes["keep.txt"]["size"], 0)
        self.assertEqual(changes["sub/x.txt"]["status"], "M")
        self.assertEqual(changes["sub/x.txt"]["size"], 8)
        self.assertEqual(changes["new.txt"]["status"], "A")
        self.assertEqual(changes["new.txt"]["old_mode"], "000000")
        self.assertIs(changes["new.txt"]["binary"], False)
        self.assertIs(changes["blob.bin"]["binary"], True)
        self.assertIsNone(changes["new.txt"]["old_path"])
        self.assertIs(changes["new.txt"]["reparse"], False)

    def test_symlink_mode_is_a_reparse_change(self):
        stage = self.based_stage()
        blob = self.git(stage.path, "hash-object", "-w", "--stdin", input="target").strip()
        tree = self.git(stage.path, "mktree",
                        input=f"120000 blob {blob}\tlink\n").strip()
        tip = self.git(stage.path, "commit-tree", tree, "-p", stage.base,
                       input="link\n").strip()
        self.git(stage.path, "update-ref", "HEAD", tip)
        self.ports = self.build(targets={"link": "file", "keep.txt": "file", "sub/x.txt": "file"})
        self.assertIn("symlink", [r.code for r in self.ports.scope_check(stage)])
        change = [c for c in _changes(self.jarvis_repo(stage), stage.base, tip)
                  if c["path"] == "link"][0]
        self.assertIs(change["reparse"], True)

    def test_each_attempt_earns_its_own_pin_and_a_refusal_leaves_none(self):
        stage = self.based_stage()
        first = self.commit_in(stage.path, "allowed.txt", "one\n")
        self.ports.scope_check(stage)
        self.assertEqual(self.pinned(stage), first)
        second = self.commit_in(stage.path, "allowed.txt", "two\n")
        self.ports.scope_check(stage)
        self.assertEqual(self.pinned(stage), second)
        self.ref_file(stage).write_text("not a commit\n")
        with self.assertRaises(StageError):
            self.ports.scope_check(stage)
        self.assertEqual(self.pinned(stage), "")
        with self.assertRaises(StageError):
            self.ports.tree_hash(stage)

    def test_str_enum_run_id_refused(self):
        slug = Enum("Slug", {"ONE": RUN}, type=str)  # formats as "Slug.ONE" in ref and file names
        with self.assertRaisesRegex(StageError, "invalid run or slice identifier"):
            self.build(run_id=slug.ONE)

    def test_worker_git_config_in_the_stage_never_runs(self):
        stage = self.based_stage()
        marker = self.home / "marker"
        script = self.home / "evil.cmd"
        script.write_text(f"@echo x>{marker}\r\n")
        self.git(stage.path, "config", "core.fsmonitor", str(script))
        self.git(stage.path, "config", "core.sshCommand", str(script))
        self.commit_in(stage.path, "allowed.txt", "ok\n")
        marker.unlink(missing_ok=True)
        self.assertEqual(self.ports.scope_check(stage), [])
        self.later_results(stage)
        self.assertFalse(marker.exists())


class StageRefTests(Base):
    def assert_refused_without_pin(self, stage):
        with self.assertRaises(StageError):
            self.ports.scope_check(stage)
        self.assertEqual(self.pinned(stage), "")

    def test_packed_ref_is_read(self):
        stage = self.based_stage()
        tip = self.commit_in(stage.path, "allowed.txt", "ok\n")
        self.ref_file(stage).unlink()
        (self.common_dir(stage) / "packed-refs").write_text(
            f"# pack-refs with: peeled fully-peeled sorted\n{tip} refs/heads/{stage.branch}\n")
        self.assertEqual(self.ports.scope_check(stage), [])
        self.assertEqual(self.pinned(stage), tip)

    def test_unparseable_ref_is_refused(self):
        stage = self.based_stage()
        self.commit_in(stage.path, "allowed.txt", "ok\n")
        self.ref_file(stage).write_text("garbage\n")
        self.assert_refused_without_pin(stage)

    def test_symbolic_ref_is_refused(self):
        stage = self.based_stage()
        self.commit_in(stage.path, "allowed.txt", "ok\n")
        self.ref_file(stage).write_text("ref: refs/heads/main\n")
        self.assert_refused_without_pin(stage)

    def test_missing_ref_is_refused(self):
        stage = self.based_stage()
        self.ref_file(stage).unlink()
        self.assert_refused_without_pin(stage)

    def test_claim_of_absent_object_is_refused(self):
        stage = self.based_stage()
        self.ref_file(stage).write_text("1" * 40 + "\n")
        self.assert_refused_without_pin(stage)

    def test_none_stage_path_or_target_refuses(self):
        # A ledger null reaches _identity; Path(None) raised TypeError, not the refusal.
        good = {"target": self.repo, "path": self.manager.root / RUN / "one",
                "branch": f"jarvis/{RUN}/one", "base": "a" * 40}
        self.assertEqual(work_ports._identity(self.manager, Stage(**good)), (RUN, "one"))
        for field in ("path", "target"):
            with self.subTest(field=field):
                with self.assertRaisesRegex(StageError, "identity mismatch"):
                    self.ports.undo(Stage(**{**good, field: None}), "key")


class PinTests(Base):
    def judged_stage(self, text="ok\n"):
        stage = self.based_stage()
        self.commit_in(stage.path, "allowed.txt", text)
        self.assertEqual(self.ports.scope_check(stage), [])
        return stage

    def destroy_stage_objects(self, stage):
        for file in (self.common_dir(stage) / "objects").rglob("*"):
            if file.is_file():
                file.chmod(stat.S_IWRITE)
                file.unlink()

    def test_replacing_the_stage_tip_and_objects_changes_no_later_port(self):
        stage = self.judged_stage()
        pinned = self.pinned(stage)
        before = self.later_results(stage)
        self.commit_in(stage.path, "allowed.txt", "replaced\n")
        self.commit_in(stage.path, "other.txt", "planted\n")
        self.assertEqual(self.later_results(stage), before)
        self.destroy_stage_objects(stage)
        self.assertEqual(self.later_results(stage), before)
        self.assertEqual(self.pinned(stage), pinned)
        self.assertEqual(self.exported[-1][2], "ok\n")
        self.assertEqual(self.diffs[-1], self.diffs[0])
        self.assertIn("+ok", self.diffs[0])

    def test_a_garbage_stage_ref_after_the_pin_changes_nothing(self):
        stage = self.judged_stage()
        before = self.later_results(stage)
        self.ref_file(stage).write_text("garbage\n")
        self.assertEqual(self.later_results(stage), before)

    def test_only_scope_check_touches_the_stage(self):
        stage = self.based_stage()
        self.commit_in(stage.path, "allowed.txt", "ok\n")
        with mock.patch.object(stage_git, "import_commit",
                               wraps=stage_git.import_commit) as imported, \
                mock.patch.object(self.manager, "_claim",
                                  wraps=self.manager._claim) as claimed:
            self.ports.scope_check(stage)
            self.assertEqual((imported.call_count, claimed.call_count), (1, 1))
            with mock.patch.object(stage_git, "run", wraps=stage_git.run) as git_run, \
                    mock.patch.object(self.manager, "_git", wraps=self.manager._git) as stage_side:
                self.later_results(stage)
            self.assertEqual((imported.call_count, claimed.call_count), (1, 1))
            self.assertGreater(git_run.call_count, 0)
            self.assertEqual({Path(c.args[0]) for c in git_run.call_args_list},
                             {self.jarvis_repo(stage)})
            self.assertEqual(stage_side.call_count, 0)

    def test_regression_refuses_a_crash_after_a_clean_summary_and_truncated_output(self):
        stage = self.based_stage()
        self.commit_in(stage.path, "allowed.txt", "ok\n")
        self.ports.scope_check(stage)
        self.ports.run_checks(stage)
        clean = "Ran 3 tests in 0.1s\n\nOK\n"
        self.assertIs(self.ports.regress([_check(clean)]).passed, True)
        self.assertIs(self.ports.regress([_check(clean, exit_code=1)]).passed, False)
        self.assertIs(self.ports.regress([_check(clean, truncated=True)]).passed, False)

    def test_every_later_port_refuses_a_missing_pin(self):
        stage = self.based_stage()
        self.commit_in(stage.path, "allowed.txt", "ok\n")
        verdict = types.SimpleNamespace(passed=True)
        for call in (lambda: self.ports.run_checks(stage),
                     lambda: self.ports.review(stage),
                     lambda: self.ports.evidence(self.step, stage, [_check("x")], verdict),
                     lambda: self.ports.tree_hash(stage)):
            with self.assertRaises(StageError):
                call()
        self.assertEqual((self.exported, self.diffs), ([], []))

    def test_regression_refuses_a_pin_that_vanished_after_the_checks(self):
        stage = self.judged_stage()
        results = self.ports.run_checks(stage)
        stage_git.run(self.jarvis_repo(stage), "update-ref", "--no-deref", "--stdin",
                      input=f"delete {self.pin_ref(stage)}\n".encode())
        with self.assertRaises(StageError):
            self.ports.regress(results)


class ExportTests(Base):
    def judged_stage(self):
        stage = self.based_stage()
        self.commit_in(stage.path, "allowed.txt", "ok\n")
        self.assertEqual(self.ports.scope_check(stage), [])
        (stage.path / "allowed.txt").write_text("edited after the pin\n")
        return stage

    def test_checks_run_on_a_git_free_export(self):
        stage = self.judged_stage()
        self.ports.run_checks(stage)
        directory, has_git, text = self.exported[0]
        self.assertNotEqual(directory, stage.path)
        self.assertFalse(has_git)
        self.assertEqual(text, "ok\n")
        self.assertFalse(directory.exists())

    def test_fixture_hash_is_over_a_fresh_export(self):
        stage = self.judged_stage()
        self.check_effect = lambda tree: (tree / "allowed.txt").write_text("rewritten by a test\n")
        verdict = self.ports.regress(self.ports.run_checks(stage))
        directory, has_git, text = self.hashed[0]
        self.assertIs(verdict.passed, True)
        self.assertNotEqual(directory, stage.path)
        self.assertNotEqual(directory, self.exported[0][0])
        self.assertFalse(has_git)
        self.assertEqual(text, "ok\n")
        self.assertFalse(directory.exists())

    def test_regression_reads_the_check_output(self):
        stage = self.judged_stage()
        self.check_outputs = ["FAIL: test_x (m.T.test_x)\n\nRan 3 tests in 0.1s\n\n"
                              "FAILED (failures=1)\n"]
        self.assertIs(self.ports.regress(self.ports.run_checks(stage)).passed, False)


class SpendTests(Base):
    """PROJLIVE1: one model call is counted and spent as one act, before its program starts."""

    def counted(self, cap, **more):
        """Ports with a cap whose worker only notes its start in ``self.started``."""
        self.started = getattr(self, "started", [])
        fake = types.SimpleNamespace(start=lambda task: self.started.append(task) or task)
        given = {"model_call_cap": cap, "worker": lambda _name: fake, "budget_exhausted": lambda: False, **more}
        return self.build(**given)

    def count(self):
        return work_ports.model_calls(SQLiteMemoryStore(self.db), RUN)

    def two_at_once(self, cap, later):
        """The first start is held between its count and its row, and the second runs right there."""
        second = self.counted(cap, clock=lambda: T0 + later)
        waiting = [lambda: second.worker("w").start("second")]

        def clock():
            while waiting:
                waiting.pop()()
            return T0
        self.counted(cap, clock=clock).worker("w").start("first")

    def test_neg_two_starts_at_once_spend_one_call_each_and_never_pass_the_limit(self):
        for later in (timedelta(0), timedelta(seconds=1)):  # the two rows alike, and different
            with self.subTest(later=later):
                self.db = self.home / f"at-once-{later.seconds}.db"
                self.started = []
                with self.assertRaisesRegex(StageError, work_ports.CALLS_USED_UP):
                    self.two_at_once(1, later)
                self.assertEqual((self.started, self.count()), (["second"], 1))
                self.db = self.home / f"at-once-two-{later.seconds}.db"
                self.started = []
                self.two_at_once(2, later)
                self.assertEqual((self.started, self.count()), (["second", "first"], 2))
                with self.assertRaisesRegex(StageError, work_ports.CALLS_USED_UP):
                    self.counted(2).worker("w").start("third")
                self.assertEqual((self.started, self.count()), (["second", "first"], 2))
        # PROJRESUME3: the second enters right after the first has counted. A first that read its number only then
        # would take the next free one, and both would start.
        self.db, self.started = self.home / "at-once-counted.db", []
        second, real, waiting = self.counted(1), work_ports.model_calls, [True]

        def model_calls(*given):
            seen = real(*given)
            while waiting:
                waiting.pop()
                second.worker("w").start("second")
            return seen
        with mock.patch.object(work_ports, "model_calls", model_calls), \
                self.assertRaisesRegex(StageError, work_ports.CALLS_USED_UP):
            self.counted(1).worker("w").start("first")
        self.assertEqual((self.started, self.count()), (["second"], 1))

    def test_neg_a_call_that_never_gets_its_row_is_not_started(self):
        ports = self.counted(5)
        for lost in ({"return_value": False}, {"side_effect": WorkLedgerError("seq taken")}):
            with self.subTest(lost=lost), mock.patch.object(SQLiteMemoryStore, "append_work_event", **lost) as add:
                with self.assertRaisesRegex(StageError, "could not be counted"):
                    ports.worker("w").start("t")
                self.assertEqual(add.call_count, work_ports._SPEND_TRIES)
        self.assertEqual((self.started, self.count()), ([], 0))

    def test_neg_a_row_that_names_its_gate_twice_makes_the_count_unknown(self):
        def read(text):
            rows = [types.SimpleNamespace(payload_json=text)]
            return work_ports.model_calls(types.SimpleNamespace(work_events=lambda _run: rows), RUN)
        self.assertEqual(read('{"gate":"model_call","who":"writer"}'), 1)
        for text in ('{"gate":"model_call","gate":"other"}', '{"gate":"other","gate":"model_call"}',
                     '{"gate":"model_call","gate":"model_call"}', '{"gate":"scope","x":{"a":1,"a":2}}'):
            with self.subTest(text=text):
                self.assertIsNone(read(text))

    def judged(self, cap, **more):
        """Capped ports and a stage whose diff was judged; ``self.diffs`` holds what the review read."""
        self.ports = self.counted(cap, **more)
        stage = self.based_stage()
        self.commit_in(stage.path, "allowed.txt", "ok\n")
        self.assertEqual(self.ports.scope_check(stage), [])
        return stage

    def assert_no_call(self, found):
        self.assertEqual([f["severity"] for f in found], ["BLOCKER"])
        self.assertTrue(found[0]["detail"].startswith("blocked:budget:"), found)

    def test_neg_a_review_at_the_limit_is_told_as_budget_before_the_review_runs(self):
        reserved = []
        stage = self.judged(0, reserve_review=reserved.append)
        self.assert_no_call(self.ports.review(stage))
        self.assertEqual((reserved, self.diffs, self.count()), ([], [], 0))

    def test_a_review_with_no_place_to_reserve_is_counted_before_it_runs(self):
        seen = []

        def review(_stage, _diff):
            seen.append(self.count())
            return ACCEPTED
        stage = self.judged(1, review=review)
        self.assertEqual(self.ports.review(stage), [])
        self.assertEqual(seen, [1])
        self.assert_no_call(self.ports.review(stage))
        self.assertEqual((seen, self.count()), ([1], 1))

    def test_neg_a_review_that_loses_the_last_call_at_its_start_is_told_as_budget(self):
        kept = []

        def review(_stage, _diff):
            other.worker("w").start("other")  # takes the last call after the review began
            try:
                kept[-1]()
            except StageError:
                pass  # a review port turns its own refusal into words; the budget must still be told
            return ACCEPTED
        stage = self.judged(1, review=review, reserve_review=kept.append)
        other = self.counted(1)
        self.assert_no_call(self.ports.review(stage))
        self.assertEqual((self.started, self.count()), (["other"], 1))

    def test_neg_a_review_refused_before_its_start_costs_no_call_and_keeps_its_own_error(self):
        kept = []

        def review(_stage, _diff):
            raise StageError("the review's own refusal")
        stage = self.judged(2, review=review, reserve_review=kept.append)
        with self.assertRaisesRegex(StageError, "own refusal"):
            self.ports.review(stage)
        self.assertEqual((len(kept), self.count()), (1, 0))


class BudgetEndTests(unittest.TestCase):
    """PROJLIVE1: a last revision whose review got no call ends as budget, a rejected one as failed."""

    def end(self, detail, *, resumed=False, others=()):
        found = [{"severity": "BLOCKER", "detail": d} for d in (detail, *others)]
        ports = FakePorts({"a": [WorkerResult("completed", "done", ("a.py",), ())]}, review=[found])
        last = work_driver.MAX_REVISIONS + 1  # the attempt of the last revision
        step = WorkStep(DRIVEN, KEY_A, 1, "a", StepState.PENDING, DRIVEN_AT, attempt=last)
        if resumed:
            step = replace(step, state=StepState.BLOCKED_BY_GATE)
            ports.append_event(EventKind.STEP_STATE, KEY_A, {"state": "accepting", "attempt": last})
            ports.append_event(EventKind.PROGRESS, KEY_A, {
                "gate": "review", "passed": False, "findings": [f"BLOCKER:{f['detail']}" for f in found]})
        run, (after,) = work_driver.drive(WorkRun(DRIVEN, RunState.BUILDING, DRIVEN_AT, DRIVEN_AT), (step,), ports)
        self.assertEqual(len(ports.workers["a"].tasks), 0 if resumed else 1)
        return run.state, after.state

    def test_neg_a_budget_end_on_the_last_revision_is_told_as_budget(self):
        for resumed in (False, True):
            with self.subTest(resumed=resumed):
                run, step = self.end("blocked:budget:used up", resumed=resumed)
                self.assertIs(run, RunState.BLOCKED_BUDGET)
                self.assertIsNot(step, StepState.FAILED_AFTER_CAP)

    def test_neg_a_rejected_last_revision_still_ends_as_failed(self):
        for resumed in (False, True):
            for detail, others in (("the diff is wrong", ()), ("not blocked:budget:x", ()),
                                   ("blocked:budget:used up", ("the diff is wrong",))):
                with self.subTest(resumed=resumed, detail=detail, others=others):
                    run, step = self.end(detail, resumed=resumed, others=others)
                    self.assertIs(step, StepState.FAILED_AFTER_CAP)
                    self.assertIsNot(run, RunState.BLOCKED_BUDGET)

    def test_neg_another_gate_with_the_same_words_is_no_budget_end(self):
        words = "BLOCKER:blocked:budget:used up"
        self.assertTrue(work_driver._budget_end(({"gate": "review", "detail": words},)))
        for found in (None, (), ({"gate": "worker", "detail": words},)):
            with self.subTest(found=found):
                self.assertFalse(work_driver._budget_end(found))


class WiringTests(Base):
    def test_notify_takes_the_fixed_number_of_the_finish_step(self):
        free = len(SQLiteMemoryStore(self.db).work_events(RUN)) + 1
        self.assertIs(self.ports.notify("done", "k1", self.step.key, free), True)
        self.assertIs(self.ports.notify("done", "k2", self.step.key, None), True)
        self.assertIs(self.ports.notify("done", "k3", self.step.key), True)
        self.assertIs(self.ports.notify("done", "k1", self.step.key, free), False)  # said once
        self.assertEqual([event.seq for event in SQLiteMemoryStore(self.db).work_events(RUN)][-3:],
                         [free, free + 1, free + 2])
        with self.assertRaises(Exception):  # a number that is taken is not moved on
            self.ports.notify("done", "k4", self.step.key, free)

    def test_driver_runs_scope_before_any_other_judgement(self):
        body = inspect.getsource(work_driver._slice_body)
        self.assertLess(body.index("_scope(stage, ports)"), body.index("_accept(step, stage, ports)"))
        scope = inspect.getsource(work_driver._scope)
        self.assertIn("ports.scope_check", scope)
        accept = inspect.getsource(work_driver._accept)
        self.assertNotIn("scope_check", accept)
        self.assertIn("ports.run_checks", accept)

    def test_apply_needs_an_intent_and_a_fresh_stage_has_no_effect(self):
        stage = self.based_stage()
        self.commit_in(stage.path, "allowed.txt", "allowed\n")
        self.assertEqual(self.ports.scope_check(stage), [])
        with self.assertRaisesRegex(StageError, "no apply intent"):
            self.ports.apply(stage, None)
        self.assertIs(self.ports.applied(stage, "key"), False)
        self.assertIsNone(self.ports.undo(stage, "key"))

    def test_ports_never_reach_git_except_through_stage_git(self):
        source = inspect.getsource(work_ports)
        for banned in ("manager._git", "subprocess", "zlib", "manager.apply", "manager.undo",
                       "_integration"):
            self.assertNotIn(banned, source)

    def test_a_restart_reattaches_to_the_recorded_stage(self):
        stage = self.based_stage()
        again = self.build().stage_create(self.step)
        self.assertEqual(again, stage)
        store = SQLiteMemoryStore(self.db)
        gates = [e for e in store.work_events(RUN) if '"gate":"stage"' in e.payload_json
                 or '"gate": "stage"' in e.payload_json]
        self.assertEqual(len(gates), 1)

    # PROJRESUME1FIX: the stage of a cut slice is set aside, never reused and never deleted.
    def cut(self, key=None):
        store = SQLiteMemoryStore(self.db)
        seq = store.work_events(RUN)[-1].seq + 1
        store.append_work_event(WorkEvent(RUN, seq, EventKind.PROGRESS, self.clock(), key or self.step.key,
                                          event_payload_json({work_proc.RESUMED_CUT: True})))
        return seq

    def stage_rows(self):
        rows = [json.loads(e.payload_json) for e in SQLiteMemoryStore(self.db).work_events(RUN)
                if e.step_key == self.step.key]
        return [row for row in rows if row.get("gate") == "stage"]

    def beside(self, stage):
        return sorted(p.name for p in stage.path.parent.iterdir() if p != stage.path)

    def test_the_marker_is_the_one_the_resume_writes(self):
        self.assertEqual(work_ports._RESUMED_CUT, work_proc.RESUMED_CUT)

    def test_a_cut_slice_gets_a_fresh_stage_from_the_run_branch(self):
        old = self.based_stage()
        left = self.commit_in(old.path, "allowed.txt", "half written\n")
        branch = self.git(self.repo, "rev-parse", f"refs/heads/jarvis/{RUN}/main").strip()
        seq = self.cut()
        fresh = self.build().stage_create(self.step)
        self.assertEqual((fresh.path, fresh.branch, fresh.target), (old.path, old.branch, old.target))
        self.assertEqual(fresh.base, branch)
        self.assertEqual(self.git(fresh.path, "rev-parse", "HEAD").strip(), branch)
        self.assertFalse((fresh.path / "allowed.txt").exists())
        rows = self.stage_rows()
        self.assertEqual(len(rows), 2)  # the ledger row names the new one
        self.assertEqual((rows[-1]["path"], rows[-1]["base"]), (str(fresh.path), fresh.base))
        self.assertEqual(self.beside(fresh), [f"{self.step.key}.cut-{seq}"])
        # A restart after the resume reattaches to the fresh stage; nothing is set aside twice.
        self.assertEqual(self.build().stage_create(self.step), fresh)
        self.assertEqual(len(self.stage_rows()), 2)
        self.assertEqual(self.beside(fresh), [f"{self.step.key}.cut-{seq}"])
        self.assertNotEqual(left, branch)

    def test_neg_the_old_stage_is_not_read_not_merged_and_not_removed(self):
        old = self.based_stage()
        left = self.commit_in(old.path, "allowed.txt", "half written\n")
        (old.path / ".git" / "HEAD").write_bytes(b"\x00 not a ref \xff")  # reading it as a repo would fail
        (old.path / "loose.bin").write_bytes(b"\x00\x01 kept as it is")
        branch = self.git(self.repo, "rev-parse", f"refs/heads/jarvis/{RUN}/main").strip()
        seq = self.cut()
        with mock.patch.object(StageManager, "cleanup", side_effect=AssertionError("never deleted")), \
                mock.patch.object(StageManager, "_remove", side_effect=AssertionError("never deleted")):
            fresh = self.build().stage_create(self.step)
        aside = old.path.parent / f"{self.step.key}.cut-{seq}"
        self.assertEqual((aside / ".git" / "HEAD").read_bytes(), b"\x00 not a ref \xff")
        self.assertEqual((aside / "loose.bin").read_bytes(), b"\x00\x01 kept as it is")
        self.assertEqual((aside / "allowed.txt").read_text(), "half written\n")
        self.assertEqual(self.git(self.repo, "rev-parse", f"refs/heads/jarvis/{RUN}/main").strip(), branch)
        for repo in (self.repo, fresh.path):  # the commit of the cut session went nowhere
            with self.assertRaises(StageError):
                self.git(repo, "cat-file", "-e", left)
        self.assertFalse((fresh.path / "loose.bin").exists())

    def test_neg_a_stage_that_cannot_be_set_aside_ends_with_a_sentence_and_nothing_runs(self):
        old = self.based_stage()
        self.commit_in(old.path, "allowed.txt", "half written\n")
        self.cut()
        before = len(SQLiteMemoryStore(self.db).work_events(RUN))
        with mock.patch.object(work_ports.os, "rename", side_effect=PermissionError("in use")), \
                mock.patch.object(StageManager, "create", side_effect=AssertionError("nothing runs")):
            with self.assertRaisesRegex(StageError, "stage of the cut slice cannot be set aside; operator"):
                self.build().stage_create(self.step)
        self.assertEqual(len(SQLiteMemoryStore(self.db).work_events(RUN)), before)
        self.assertEqual(self.beside(old), [])
        self.assertEqual((old.path / "allowed.txt").read_text(), "half written\n")

    def test_neg_a_name_that_is_taken_is_never_written_over(self):
        old = self.based_stage()
        seq = self.cut()
        taken = old.path.parent / f"{self.step.key}.cut-{seq}"
        taken.mkdir()
        (taken / "earlier.txt").write_text("earlier\n")
        before = len(SQLiteMemoryStore(self.db).work_events(RUN))
        # No move is tried at all: where a move onto an empty folder succeeds it would write over it.
        with mock.patch.object(work_ports.os, "rename") as move, \
                self.assertRaisesRegex(StageError, "cannot be set aside"):
            self.build().stage_create(self.step)
        move.assert_not_called()
        self.assertEqual((taken / "earlier.txt").read_text(), "earlier\n")
        self.assertTrue((old.path / ".git").exists())
        self.assertEqual(len(SQLiteMemoryStore(self.db).work_events(RUN)), before)

    def test_a_stage_already_moved_before_the_cut_is_not_moved_again(self):
        old = self.based_stage()
        seq = self.cut()
        aside = old.path.parent / f"{self.step.key}.cut-{seq}"
        os.rename(old.path, aside)  # the process died between the move and the new row
        fresh = self.build().stage_create(self.step)
        self.assertEqual(self.beside(fresh), [aside.name])
        self.assertEqual(len(self.stage_rows()), 2)

    def test_neg_the_cut_of_another_slice_moves_nothing(self):
        stage = self.based_stage()
        self.cut(step_key(RUN, 2, "two"))
        self.assertEqual(self.build().stage_create(self.step), stage)
        self.assertEqual((self.beside(stage), len(self.stage_rows())), ([], 1))

    def test_lease_is_held_and_released_under_the_run(self):
        self.assertTrue(self.ports.lease_claim(self.step))
        self.ports.lease_release(self.step)
        self.assertTrue(self.ports.lease_claim(self.step))

    # PM26W1FIX2 F2: every permitted target is leased per step, all or none.
    def foreign_claim(self, name):
        store = SQLiteMemoryStore(self.db)
        return store.claim_work_lease(name, "other-run", "boot-1", now=self.clock(), lease=timedelta(minutes=5))

    def test_every_lease_target_is_held_and_released(self):
        ports = self.build(lease_target=("a.txt", "b/"))
        self.assertEqual(len(ports.lease_claim(self.step)), 2)
        for name in ("a.txt", "b/"):
            with self.assertRaises(WorkLedgerError):
                self.foreign_claim(name)
        ports.lease_release(self.step)
        for name in ("a.txt", "b/"):
            self.assertTrue(self.foreign_claim(name))

    def test_a_refused_target_releases_the_ones_already_taken(self):
        self.foreign_claim("b/")
        ports = self.build(lease_target=("a.txt", "b/"))
        with self.assertRaises(WorkLedgerError):
            ports.lease_claim(self.step)
        self.assertTrue(self.foreign_claim("a.txt"))

    def test_no_lease_target_is_refused(self):
        with self.assertRaises(StageError):
            self.build(lease_target=())

    # DRIVERLEASE1: core.drive_project_step passes no lease_dir; the default ports stay as before.
    def test_default_build_takes_no_driver_lease(self):
        self.assertIsNone(inspect.signature(build_ports).parameters["lease_dir"].default)
        self.assertFalse(hasattr(self.ports, "lease_fenced"))
        self.assertFalse(hasattr(self.ports, "lease_check"))
        before = sorted(p.name for p in self.home.iterdir())
        claim = self.ports.lease_claim(self.step)
        self.assertNotIsInstance(claim, n6_lease.Lease)
        self.assertEqual((claim["run_id"], claim["boot_id"]), (RUN, "boot-1"))  # the work_lease row
        self.ports.lease_release(self.step)
        self.assertEqual(sorted(p.name for p in self.home.iterdir()), before)  # no lease file

    # AC2CHILD1: work_proc holds the driver lease and lends it to the ports.
    def lend(self, clock, **over):
        return build_ports(**{
            "store": mock.Mock(), "manager": self.manager, "target": self.repo, "lease_target": "project/",
            "run_id": RUN, "boot_id": "boot-1", "clock": clock, "lease": timedelta(minutes=5),
            "targets": {"allowed.txt": "file"}, "jarvis_repo": False, "checks": [("python", "-m", "unittest")],
            "base_result": TestResult(3, frozenset()), "locked_fixture_hash": "a" * 64, "plan_hash": "p" * 64,
            "lease_dir": self.home} | dict.fromkeys(("fixture_hash", "review", "worker", "route", "task",
                                                     "budget_exhausted", "needs_input", "verify_cwd",
                                                     "link_rescan")) | over)

    def test_a_taken_over_lent_lease_is_fenced_and_never_claimed_again(self):
        path, now = self.home / f"{RUN}.json", [T0]
        lent = n6_lease.acquire(path, "boot-1", RUN, 60.0, T0.timestamp())
        ports = self.lend(lambda: now[0], held_lease=lent)
        now[0] = T0 + timedelta(seconds=61)
        other = n6_lease.acquire(path, "boot-2", RUN, 60.0, now[0].timestamp())
        with mock.patch.object(n6_lease, "acquire", side_effect=AssertionError("a second claim")):
            for _ in range(2):
                with self.assertRaises(n6_lease.Fenced):
                    ports.lease_claim(self.step)
            wrote = []
            self.assertFalse(ports.lease_fenced(lent, lambda: wrote.append(1)))
        self.assertEqual(wrote, [])
        self.assertTrue(n6_lease.check(path, other, now[0].timestamp()))

    def test_a_lent_lease_is_renewed_and_left_with_its_holder(self):
        path, now = self.home / f"{RUN}.json", [T0]
        lent = n6_lease.acquire(path, "boot-1", RUN, 60.0, T0.timestamp())
        ports = self.lend(lambda: now[0], held_lease=lent)
        claim = ports.lease_claim(self.step)
        self.assertEqual((claim.epoch, claim.owner), (lent.epoch, "boot-1"))
        now[0] = T0 + timedelta(seconds=61)  # past the lent expiry: nobody takes the run over
        self.assertIsNone(n6_lease.acquire(path, "boot-2", RUN, 60.0, now[0].timestamp()))
        ports.lease_release(self.step)
        self.assertTrue(n6_lease.release(path, lent, now[0].timestamp()))

    # AC2LIVEWIRE1RLFIX F1: the row of a target ends sooner than the driver lease, so both are renewed.
    def rows(self, names=("project/",), **over):
        """Ports with a real store, five minutes per row, and the hands of their clock."""
        now, store = [T0], SQLiteMemoryStore(self.db)
        lent = n6_lease.acquire(self.home / f"{RUN}.json", "boot-1", RUN, 1800.0, T0.timestamp())
        ports = self.lend(lambda: now[0], store=store, held_lease=lent, lease_target=names, **over)
        return ports, store, now

    def test_the_rows_are_renewed_around_each_port_call(self):
        ports, store, now = self.rows(("Project/A.txt", "other/"), task=lambda *_a: "task")
        ports.lease_claim(self.step)
        for _ in range(4):
            now[0] += timedelta(minutes=4)
            self.assertEqual("task", ports.task(self.step))
        for key in ("project/a.txt", "other/"):
            self.assertEqual(now[0] + timedelta(minutes=5), store.work_leases(key)[-1]["expires_at"])
        ports.lease_release(self.step)  # sixteen minutes later, and nothing is lost

    def test_a_call_longer_than_the_row_gets_it_back(self):
        for name, key in (("Project\\Sub/A.txt", "project/sub/a.txt"), ("project/", "project/")):
            with self.subTest(name):
                ports, store, now = self.rows(
                    (name,), task=lambda *_a: now.__setitem__(0, now[0] + timedelta(minutes=20)))
                ports.lease_claim(self.step)
                ports.task(self.step)
                self.assertEqual(now[0] + timedelta(minutes=5), store.work_leases(key)[-1]["expires_at"])
                ports.lease_release(self.step)
                (self.home / f"{RUN}.json").unlink()

    def test_neg_a_row_of_another_run_is_never_taken_back(self):
        def long(*_a):
            now[0] += timedelta(minutes=20)
            store.claim_work_lease("project/", "other-run", "boot-1", now=now[0], lease=timedelta(minutes=5))
        ports, store, now = self.rows(task=long)
        ports.lease_claim(self.step)
        ports.task(self.step)
        self.assertEqual("other-run", store.work_leases("project/")[-1]["run_id"])
        with self.assertRaises(WorkLedgerError):
            ports.lease_release(self.step)

    def test_neg_a_row_that_another_run_had_in_between_is_not_taken_back(self):
        def long(*_a):
            now[0] += timedelta(minutes=20)
            store.claim_work_lease("project/", "other-run", "boot-1", now=now[0], lease=timedelta(minutes=5))
            now[0] += timedelta(minutes=6)
        ports, store, now = self.rows(task=long)
        ports.lease_claim(self.step)
        ports.task(self.step)
        self.assertEqual("other-run", store.work_leases("project/")[-1]["run_id"])

    def anew(self):
        """An empty store and no driver lease for the next form."""
        (self.home / f"{RUN}.json").unlink()
        self.db = Path(self.db).with_name(f"next-{Path(self.db).name}")

    def lost(self, ports, store, claim, key, there=False):
        """The row counts as lost: no new row of ours, and the next fenced write is refused before it is made."""
        rows, wrote = len(store.work_leases(key)), []
        self.assertIs(ports.lease_fenced(claim, lambda: wrote.append(1)), False)
        self.assertEqual(([], rows), (wrote, len(store.work_leases(key))))
        if not there:  # the ledger says so too
            with self.assertRaises(WorkLedgerError):
                ports.lease_release(self.step)

    def test_neg_an_overlapping_target_another_run_had_in_between_loses_the_row(self):
        for name, key, theirs in (("project/", "project/", "project/a.txt"),
                                  ("Project/Sub/a.txt", "project/sub/a.txt", "project/sub/")):
            for back in (True, False):
                def long(*_a):
                    now[0] += timedelta(minutes=20)
                    store.claim_work_lease(theirs, "other-run", "boot-1", now=now[0], lease=timedelta(minutes=5))
                    if back:
                        store.release_work_lease(theirs, "other-run", "boot-1", now=now[0])
                with self.subTest(theirs=theirs, given_back=back):
                    ports, store, now = self.rows((name,), task=long)
                    claim = ports.lease_claim(self.step)
                    ports.task(self.step)
                    self.assertEqual(2, len(store.work_leases(key)))  # the claim, and once before the call
                    self.lost(ports, store, claim, key)
                self.anew()

    def test_neg_a_claim_and_release_of_another_run_right_before_ours_is_seen(self):
        ports, store, now = self.rows(task=lambda *_a: now.__setitem__(0, now[0] + timedelta(minutes=20)))
        claim, real = ports.lease_claim(self.step), SQLiteMemoryStore._work_write

        def between(this):  # the last moment before the write lock is ours
            if now[0] == T0:  # our row is live still
                return real(this)
            with mock.patch.object(SQLiteMemoryStore, "_work_write", real):
                store.claim_work_lease("project/a.txt", "other-run", "boot-1", now=now[0], lease=timedelta(minutes=5))
                store.release_work_lease("project/a.txt", "other-run", "boot-1", now=now[0])
            return real(this)
        with mock.patch.object(SQLiteMemoryStore, "_work_write", between):
            ports.task(self.step)
        self.assertEqual(2, len(store.work_leases("project/")))
        self.assertEqual(2, len(store.work_leases("project/a.txt")))
        self.lost(ports, store, claim, "project/")

    def test_a_busy_store_is_waited_for_only_while_the_last_row_is_live(self):
        for minutes, live in ((4, True), (5, False), (20, False)):
            with self.subTest(minutes=minutes):
                ports, store, now = self.rows(
                    task=lambda *_a: now.__setitem__(0, now[0] + timedelta(minutes=minutes)))
                claim = ports.lease_claim(self.step)
                with mock.patch.object(SQLiteMemoryStore, "keep_work_lease",
                                       side_effect=sqlite3.OperationalError("database is locked")):
                    ports.task(self.step)
                if live:
                    self.assertIs(ports.lease_fenced(claim, lambda: None), True)
                    ports.lease_release(self.step)
                else:
                    self.lost(ports, store, claim, "project/")
            self.anew()

    # AC2LIVEWIRE1RLFIX3: a held lock of the driver lease, which is still ours, skips no row.
    def test_a_busy_driver_lock_still_renews_the_row(self):
        for minutes in (4, 20):  # before the row ran out, and after: nobody else had it
            with self.subTest(minutes=minutes):
                ports, store, now = self.rows(
                    task=lambda *_a: now.__setitem__(0, now[0] + timedelta(minutes=minutes)))
                claim = ports.lease_claim(self.step)
                with mock.patch.object(n6_lease, "renew", return_value=None), \
                        mock.patch.object(work_ports.time, "sleep"):
                    ports.task(self.step)
                self.assertEqual(now[0] + timedelta(minutes=5), store.work_leases("project/")[-1]["expires_at"])
                self.assertIs(ports.lease_fenced(claim, lambda: None), True)
                ports.lease_release(self.step)
            self.anew()

    def test_neg_a_busy_driver_lock_hides_no_lost_row(self):
        def long(*_a):
            now[0] += timedelta(minutes=20)
            store.claim_work_lease("project/", "other-run", "boot-1", now=now[0], lease=timedelta(minutes=5))
        ports, store, now = self.rows(task=long)
        claim = ports.lease_claim(self.step)
        with mock.patch.object(n6_lease, "renew", return_value=None), mock.patch.object(work_ports.time, "sleep"):
            ports.task(self.step)
        self.lost(ports, store, claim, "project/")

    def test_neg_a_row_that_runs_out_during_the_wait_for_the_store_is_lost(self):
        called = []
        ports, store, now = self.rows(task=lambda *_a: called.append(1))
        claim = ports.lease_claim(self.step)

        def waited(*_a, **_k):
            if called:  # the row is live when the last wait begins, not when it ends
                now[0] += timedelta(minutes=5)
            raise sqlite3.OperationalError("database is locked")
        with mock.patch.object(SQLiteMemoryStore, "keep_work_lease", waited):
            ports.task(self.step)
        self.lost(ports, store, claim, "project/")

    def test_neg_a_store_that_cannot_even_be_read_loses_the_row(self):
        ports, store, _now = self.rows(task=lambda *_a: None)
        claim, locked = ports.lease_claim(self.step), sqlite3.OperationalError("database is locked")
        with mock.patch.object(SQLiteMemoryStore, "keep_work_lease", side_effect=locked), \
                mock.patch.object(SQLiteMemoryStore, "work_leases", side_effect=locked):
            ports.task(self.step)
        self.lost(ports, store, claim, "project/", there=True)

    def test_neg_a_released_row_is_not_taken_back(self):
        ports, store, now = self.rows(task=lambda *_a: None)
        ports.task(self.step)  # before the claim
        self.assertEqual([], store.work_leases("project/"))
        ports.lease_claim(self.step)
        store.release_work_lease("project/", RUN, "boot-1", now=now[0])  # by hand, the ports do not know it
        ports.task(self.step)
        self.assertEqual(2, len(store.work_leases("project/")))
        with self.assertRaises(WorkLedgerError):
            ports.lease_release(self.step)
        ports.task(self.step)
        self.assertEqual(2, len(store.work_leases("project/")))

    def test_neg_no_row_is_renewed_without_the_driver_lease(self):
        ports, store, now = self.rows(task=lambda *_a: None)
        ports.lease_claim(self.step)
        later = (T0 + timedelta(seconds=1801)).timestamp()
        self.assertIsNotNone(n6_lease.acquire(self.home / f"{RUN}.json", "boot-2", RUN, 1800.0, later))
        now[0] += timedelta(minutes=1)
        ports.task(self.step)
        self.assertEqual(1, len(store.work_leases("project/")))

    def test_a_lent_lease_must_be_the_one_of_this_run(self):
        good = n6_lease.Lease("boot-1", RUN, 1, T0.timestamp() + 60)
        self.lend(self.clock, held_lease=good)
        for over in ({"held_lease": "x"}, {"held_lease": good, "lease_dir": None},
                     {"held_lease": n6_lease.Lease("boot-2", RUN, 1, good.expires)},
                     {"held_lease": n6_lease.Lease("boot-1", "run2", 1, good.expires)}):
            with self.subTest(over=over), self.assertRaisesRegex(StageError, "held_lease"):
                self.lend(self.clock, **over)

    # AC2LIVEWIRE1: what the reviewer has to see is held around the two check ports.
    def test_the_wraps_get_the_finished_check_ports_and_replace_them(self):
        got = []

        def wrap(port):
            got.append(port)
            return lambda *args: ("wrapped", args)
        ports = self.lend(self.clock, lease_dir=None, wrap_checks=wrap, wrap_regress=wrap)
        self.assertEqual([port.__name__ for port in got], ["run_checks", "regress"])
        self.assertEqual((ports.run_checks(1), ports.regress(2)), (("wrapped", (1,)), ("wrapped", (2,))))

    def test_one_wrap_alone_is_refused(self):
        for name in ("wrap_checks", "wrap_regress"):
            with self.subTest(name=name), self.assertRaisesRegex(StageError, "belong together"):
                self.lend(self.clock, **{name: lambda port: port})

    def test_apply_intent_reports_key_and_receipt(self):
        self.assertIsNone(self.ports.apply_intent(self.step))
        self.ports.append_event(EventKind.PROGRESS, self.step.key,
                                {"gate": "apply_intent", "idempotency_key": "k"})
        self.assertEqual(self.ports.apply_intent(self.step), ("k", False))
        self.ports.append_event(EventKind.PROGRESS, self.step.key,
                                {"gate": "apply", "passed": True, "idempotency_key": "k"})
        self.assertEqual(self.ports.apply_intent(self.step), ("k", True))


REF = f"refs/heads/jarvis/{RUN}/main"
OTHER = "refs/heads/other"


def _put(path, text):
    Path(path).write_bytes(text.encode())  # no CRLF translation: git reads these bytes


class ApplyBase(Base):
    BASE_FILES = (("keep.txt", "keep\n"), ("sub/x.txt", "x\n"))

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        fixture = cls()
        cls.addClassCleanup(fixture.doCleanups)
        Base.setUp(fixture)
        stage = fixture.based_stage()
        fixture.commit_in(stage.path, "allowed.txt", "allowed\n")
        cls._scope_result = fixture.ports.scope_check(stage)
        cls._base, cls._judged = stage.base, fixture.pinned(stage)
        cls._head = fixture.commit_in(fixture.repo, "z.txt", "z\n")
        # These repositories are independent. Copy their objects, refs and index
        # so each test can mutate them freely, including deliberately corrupting refs.
        cls._template = fixture.repo
        cls._stage_template = stage.path
        cls._run_template = fixture.jarvis_repo(stage)
        cls._stage_relative = stage.path.relative_to(fixture.manager.root)
        cls._branch = stage.branch

    def setUp(self):
        super().setUp()
        path = self.manager.root / self._stage_relative
        shutil.copytree(self._stage_template, path)
        self.stage = Stage(self.repo, path, self._branch, self._base)
        shutil.copytree(self._run_template, self.jarvis_repo(self.stage))
        # Record the stage with this test's paths and clock in its own ledger.
        self.ports.append_event(EventKind.PROGRESS, self.step.key, {
            "gate": "stage", "target": str(self.stage.target), "path": str(self.stage.path),
            "branch": self.stage.branch, "base": self.stage.base})
        self.assertEqual(self._scope_result, [])
        self.B, self.C, self.X = self._base, self._judged, self._head
        self.intent()

    def intent(self, key="k"):
        self.ports.append_event(EventKind.PROGRESS, self.step.key,
                                {"gate": "apply_intent", "idempotency_key": key}, idempotency_key=key)

    def ref(self, name=REF):
        return self.git(self.repo, "for-each-ref", "--format=%(objectname)", name).strip() or None

    def symref(self):
        return self.git(self.repo, "for-each-ref", "--format=%(symref)", REF).strip()

    def record(self, which, key="k"):
        return f"refs/jarvis/applied/{RUN}/{hashlib.sha256(key.encode()).hexdigest()}/{which}"

    def state(self, key="k"):
        return self.ref(), self.ref(self.record("old", key)), self.ref(self.record("new", key))

    def set_state(self, ref, old, new):
        self.git(self.repo, "update-ref", REF, ref)
        for which, oid in (("old", old), ("new", new)):
            if oid:
                self.git(self.repo, "update-ref", self.record(which), oid)
            elif self.ref(self.record(which)):
                self.git(self.repo, "update-ref", "-d", self.record(which))

    def import_c(self):
        stage_git.import_commit(self.jarvis_repo(self.stage), self.repo, self.C, self.B)

    def linked(self):
        self.git(self.repo, "worktree", "add", "--detach", str(self.home / "wt"))
        return Path(self.repo) / ".git" / "worktrees" / "wt"

    def racing(self, *commands):
        """Run git commands after every pre-check, immediately before the transaction."""
        real = work_ports._transact

        def race(repo, *lines):
            for command in commands:
                self.git(self.repo, *command)
            real(repo, *lines)
        return mock.patch.object(work_ports, "_transact", race)


class ApplyTests(ApplyBase):
    def test_good_apply_moves_the_ref_and_writes_both_records(self):
        self.assertEqual(self.state(), (self.B, None, None))
        self.assertEqual(self.ports.apply(self.stage, None), self.C)
        self.assertEqual(self.state(), (self.C, self.B, self.C))
        self.assertIs(self.ports.applied(self.stage, "k"), True)

    def test_same_tree_commit_is_nothing_to_apply(self):
        self.git(self.stage.path, "read-tree", "-u", "--reset", self.B)
        tree = self.git(self.stage.path, "rev-parse", f"{self.B}^{{tree}}").strip()
        empty = self.git(self.stage.path, "commit-tree", tree, "-p", self.B, input="empty\n").strip()
        self.git(self.stage.path, "update-ref", "HEAD", empty)
        self.assertEqual(self.ports.scope_check(self.stage), [])
        self.assertEqual(self.pinned(self.stage), empty)
        self.assertNotEqual(empty, self.B)
        with self.assertRaisesRegex(StageError, "nothing to apply"):
            self.ports.apply(self.stage, None)
        self.assertEqual(self.state(), (self.B, None, None))

    def second_after_verified_receipt(self):
        self.assertEqual(self.ports.apply(self.stage, None), self.C)
        work_driver._receipt(self.step, "k", "verified", self.ports)
        return WorkStep(RUN, step_key(RUN, 2, "two"), 2, "two", StepState.PENDING, self.clock())

    def test_resumed_receipt_is_checked_against_the_apply_record(self):
        second = self.second_after_verified_receipt()
        self.assertEqual(self.ports.stage_create(second).base, self.C)

    def test_resumed_receipt_refuses_a_moved_ref(self):
        second = self.second_after_verified_receipt()
        self.git(self.repo, "update-ref", REF, self.B)
        with self.assertRaisesRegex(StageError, "does not match the ledger"):
            self.ports.stage_create(second)

    def test_resumed_receipt_refuses_a_missing_record(self):
        second = self.second_after_verified_receipt()
        self.git(self.repo, "update-ref", "-d", self.record("new"))
        with self.assertRaisesRegex(StageError, "does not match the ledger"):
            self.ports.stage_create(second)

    def test_resumed_receipt_refuses_a_missing_ref_and_record(self):
        second = self.second_after_verified_receipt()
        self.git(self.repo, "update-ref", "-d", self.record("new"))
        self.git(self.repo, "update-ref", "-d", REF)
        with self.assertRaisesRegex(StageError, "does not match the ledger"):
            self.ports.stage_create(second)
        self.assertEqual(self.ref(), None)

    def test_ref_not_at_base_is_refused_with_no_record(self):
        self.git(self.repo, "update-ref", REF, self.X)
        with self.assertRaisesRegex(StageError, "re-run"):
            self.ports.apply(self.stage, None)
        self.assertEqual(self.state(), (self.X, None, None))

    def test_stale_old_refuses_all_with_no_record(self):
        with self.racing(("update-ref", REF, self.X)), self.assertRaises(StageError):
            self.ports.apply(self.stage, None)
        self.assertEqual(self.state(), (self.X, None, None))

    def test_stale_new_refuses_undo_and_keeps_the_records(self):
        self.ports.apply(self.stage, None)
        with self.racing(("update-ref", REF, self.X)), self.assertRaises(StageError):
            self.ports.undo(self.stage, "k")
        self.assertEqual(self.state(), (self.X, self.B, self.C))

    def test_no_deref_replaces_a_late_symref_and_leaves_its_referent(self):
        with self.racing(("update-ref", OTHER, self.B), ("symbolic-ref", REF, OTHER)):
            self.ports.apply(self.stage, None)
        self.assertEqual(self.ref(OTHER), self.B)
        self.assertEqual(self.symref(), "")
        self.assertEqual(self.state(), (self.C, self.B, self.C))

    def test_replay_is_refused(self):
        self.ports.apply(self.stage, None)
        with self.assertRaises(StageError):
            self.ports.apply(self.stage, None)
        self.assertEqual(self.state(), (self.C, self.B, self.C))
        self.git(self.repo, "update-ref", REF, self.B)
        with self.assertRaises(StageError):
            self.ports.apply(self.stage, None)
        self.assertEqual(self.state(), (self.B, self.B, self.C))

    def test_undo_restores_recorded_old_and_removes_records(self):
        self.ports.apply(self.stage, None)
        self.ports.undo(self.stage, "k")
        self.assertEqual(self.state(), (self.B, None, None))
        self.assertIs(self.ports.applied(self.stage, "k"), False)

    def test_undo_with_no_record_is_a_noop_only_at_base(self):
        self.assertIsNone(self.ports.undo(self.stage, "k"))
        self.assertEqual(self.state(), (self.B, None, None))
        self.import_c()
        for moved in (self.X, self.C):
            self.git(self.repo, "update-ref", REF, moved)
            with self.assertRaisesRegex(StageError, "not at the stage base"):
                self.ports.undo(self.stage, "k")
            self.assertEqual(self.state(), (moved, None, None))

    def test_apply_refused_when_main_worktree_has_the_ref_checked_out(self):
        self.git(self.repo, "symbolic-ref", "HEAD", REF)
        with (mock.patch.object(stage_git, "import_commit") as imported,
              self.assertRaisesRegex(StageError, "checked out")):
            self.ports.apply(self.stage, None)
        imported.assert_not_called()  # refused before any object reaches the target
        self.assertEqual(self.state(), (self.B, None, None))

    def test_undo_refused_when_main_worktree_has_the_ref_checked_out(self):
        self.ports.apply(self.stage, None)
        self.git(self.repo, "symbolic-ref", "HEAD", REF)
        with self.assertRaisesRegex(StageError, "checked out"):
            self.ports.undo(self.stage, "k")
        self.assertEqual(self.state(), (self.C, self.B, self.C))

    def test_linked_worktree_checkout_refuses_apply_and_undo(self):
        wt = self.linked()
        _put(wt / "HEAD", f"ref: {REF}\n")
        with self.assertRaisesRegex(StageError, "checked out"):
            self.ports.apply(self.stage, None)
        self.assertEqual(self.state(), (self.B, None, None))
        _put(wt / "HEAD", self.B + "\n")
        self.ports.apply(self.stage, None)
        _put(wt / "HEAD", f"ref: {REF}\n")
        with self.assertRaisesRegex(StageError, "checked out"):
            self.ports.undo(self.stage, "k")
        self.assertEqual(self.state(), (self.C, self.B, self.C))

    # Each unreadable worktree HEAD must refuse apply and undo with nothing moved.
    def linked_refused(self, corrupt, pattern):
        wt = self.linked()
        head, gitdir = (wt / "HEAD").read_bytes(), (wt / "gitdir").read_bytes()
        corrupt(wt)
        with self.assertRaisesRegex(StageError, pattern):
            self.ports.apply(self.stage, None)
        self.assertEqual(self.state(), (self.B, None, None))
        if (wt / "HEAD").is_dir():
            (wt / "HEAD").rmdir()
        (wt / "HEAD").write_bytes(head)
        (wt / "gitdir").write_bytes(gitdir)
        self.ports.apply(self.stage, None)
        corrupt(wt)
        with self.assertRaisesRegex(StageError, pattern):
            self.ports.undo(self.stage, "k")
        self.assertEqual(self.state(), (self.C, self.B, self.C))

    def test_garbage_worktree_head_fails_closed(self):
        self.linked_refused(lambda wt: _put(wt / "HEAD", "not a ref\n"), "unreadable worktree HEAD")

    def test_directory_worktree_head_fails_closed(self):
        def corrupt(wt):
            (wt / "HEAD").unlink()
            (wt / "HEAD").mkdir()
        self.linked_refused(corrupt, "unreadable worktree HEAD")

    def test_missing_worktree_head_fails_closed(self):
        self.linked_refused(lambda wt: (wt / "HEAD").unlink(), "unreadable worktree HEAD")

    def test_over_deep_symref_chain_fails_closed(self):
        heads = Path(self.repo) / ".git" / "refs" / "heads"

        def corrupt(wt):
            for link in range(8):
                _put(heads / f"c{link}", f"ref: refs/heads/c{link + 1}\n")
            _put(heads / "c8", self.B + "\n")
            _put(wt / "HEAD", "ref: refs/heads/c0\n")
        self.linked_refused(corrupt, "unreadable worktree HEAD")

    def test_unborn_zero_worktree_head_fails_closed(self):
        self.linked_refused(lambda wt: _put(wt / "HEAD", "ref: refs/heads/nowhere\n"), "unreadable worktree HEAD")

    def test_unlisted_worktree_record_fails_closed(self):
        self.linked_refused(lambda wt: (wt / "gitdir").unlink(), "do not match")

    def test_case_variant_checked_out_name_is_refused(self):
        variant = REF.replace("jarvis", "JARVIS").replace(RUN, RUN.upper()).replace("main", "MAIN")
        loose = Path(self.repo) / ".git" / variant

        def corrupt(wt):
            if not loose.exists():  # a case-sensitive filesystem needs the variant made
                loose.parent.mkdir(parents=True, exist_ok=True)
                _put(loose, self.ref() + "\n")
            _put(wt / "HEAD", f"ref: {variant}\n")
        self.linked_refused(corrupt, "checked out")

    def test_symbolic_integration_ref_fails_closed_in_apply(self):
        self.git(self.repo, "update-ref", OTHER, self.B)
        self.git(self.repo, "symbolic-ref", REF, OTHER)
        with self.assertRaisesRegex(StageError, "symbolic"):
            self.ports.apply(self.stage, None)
        self.assertEqual(self.symref(), OTHER)
        self.assertEqual(self.state(), (self.B, None, None))

    def test_symbolic_integration_ref_fails_closed_in_undo_and_applied(self):
        self.ports.apply(self.stage, None)
        self.git(self.repo, "update-ref", OTHER, self.C)
        self.git(self.repo, "symbolic-ref", REF, OTHER)
        for call in (self.ports.undo, self.ports.applied):
            with self.assertRaisesRegex(StageError, "symbolic"):
                call(self.stage, "k")
        self.assertEqual(self.symref(), OTHER)
        self.assertEqual(self.ref(OTHER), self.C)
        self.assertEqual(self.state(), (self.C, self.B, self.C))

    def test_dangling_symbolic_ref_fails_closed(self):
        self.git(self.repo, "symbolic-ref", REF, "refs/heads/nowhere")
        for call in (lambda: self.ports.apply(self.stage, None),
                     lambda: self.ports.undo(self.stage, "k"),
                     lambda: self.ports.applied(self.stage, "k")):
            with self.assertRaises(StageError):
                call()

    def test_each_partial_or_mismatched_combination_raises(self):
        self.import_c()
        B, C, X = self.B, self.C, self.X
        for combo in ((B, B, None), (B, None, C), (C, B, None), (C, None, C), (B, B, C),
                      (C, None, None), (X, B, C), (C, X, C)):
            with self.subTest(combo=[oid and oid[:6] for oid in combo]):
                self.set_state(*combo)
                for call in (self.ports.applied, self.ports.undo):
                    with self.assertRaises(StageError):
                        call(self.stage, "k")
                self.assertEqual(self.state(), combo)

    def test_c_reachable_with_no_record_is_not_applied(self):
        self.import_c()
        self.git(self.repo, "update-ref", OTHER, self.C)
        self.assertIs(self.ports.applied(self.stage, "k"), False)

    def test_commit_without_its_objects_in_the_target_is_refused(self):
        # The object transfer "succeeds" but delivers only the commit: its tree is missing.
        def commit_only(*args, **kwargs):
            raw = self.manager._git(self.jarvis_repo(self.stage), "cat-file", "commit", self.C)
            self.manager._git(self.repo, "hash-object", "-t", "commit", "-w", "--stdin", input=raw)

        with mock.patch.object(stage_git, "_pipe", commit_only), self.assertRaises(StageError):
            self.ports.apply(self.stage, None)
        self.assertEqual(self.state(), (self.B, None, None))


class ResumeTests(ApplyBase):
    def drive(self):
        ports = self.build()
        ports.route, ports.worker = (lambda step: "w"), (lambda name: None)
        ports.budget_exhausted = lambda: True
        ports.apply = mock.Mock(side_effect=AssertionError("a resume never applies"))
        step = WorkStep(RUN, self.step.key, 1, "one", StepState.ACCEPTING, self.clock())
        _, steps = work_driver.drive(WorkRun(RUN, RunState.BUILDING, T0, T0), (step,), booted(ports))
        return steps[0]

    def gates(self, name):
        payloads = [json.loads(e.payload_json) for e in SQLiteMemoryStore(self.db).work_events(RUN)]
        return [p for p in payloads if p.get("gate") == name]

    def assert_resume_raises(self):
        with self.assertRaises(StageError):
            self.drive()
        self.assertEqual(self.gates("apply"), [])

    def test_crash_before_commit_is_a_recorded_failed_attempt(self):
        step = self.drive()
        self.assertIsNot(step.state, StepState.ACCEPTED)
        self.assertEqual([g["findings"] for g in self.gates("apply")], [["resume:not_applied"]])
        self.assertEqual(self.state(), (self.B, None, None))

    def test_crash_after_commit_before_receipt_verifies_without_a_second_apply(self):
        self.ports.apply(self.stage, None)
        step = self.drive()
        self.assertIs(step.state, StepState.ACCEPTED)
        self.assertEqual([g["ref"] for g in self.gates("apply")], ["verified"])
        self.assertEqual(self.state(), (self.C, self.B, self.C))

    def test_crash_with_a_partial_record_raises(self):
        self.ports.apply(self.stage, None)
        self.set_state(self.C, self.B, None)
        self.assert_resume_raises()
        self.assertEqual(self.state(), (self.C, self.B, None))

    def test_torn_undo_ref_moved_records_left_raises(self):
        self.ports.apply(self.stage, None)
        self.set_state(self.B, self.B, self.C)
        self.assert_resume_raises()
        self.assertEqual(self.state(), (self.B, self.B, self.C))

    def test_torn_undo_records_removed_ref_not_moved_raises(self):
        self.ports.apply(self.stage, None)
        self.set_state(self.C, None, None)
        self.assert_resume_raises()
        self.assertEqual(self.state(), (self.C, None, None))

    def test_accept_path_applies_and_receipts(self):
        findings, ok = work_driver._accept(self.step, self.stage, self.ports)
        self.assertEqual((findings, ok), ((), True))
        key, receipted = self.ports.apply_intent(self.step)
        self.assertIs(receipted, True)
        self.assertEqual(self.state(key), (self.C, self.B, self.C))
        self.assertEqual([g["ref"] for g in self.gates("apply")], [self.C])

    def test_apply_refused_for_a_moved_ref_stops_for_the_operator(self):
        self.git(self.repo, "update-ref", REF, self.X)
        with self.assertRaises(StageError):
            work_driver._accept(self.step, self.stage, self.ports)
        key, receipted = self.ports.apply_intent(self.step)
        self.assertIs(receipted, False)
        self.assertEqual(self.state(key), (self.X, None, None))
        with self.assertRaises(StageError):
            self.ports.applied(self.stage, key)

    def test_apply_refused_at_base_is_a_failed_attempt(self):
        _put(self.linked() / "HEAD", "not a ref\n")
        findings, ok = work_driver._accept(self.step, self.stage, self.ports)
        self.assertIs(ok, False)
        self.assertEqual(findings[0]["detail"], "gate_error:StageError")
        key, _ = self.ports.apply_intent(self.step)
        self.assertEqual(self.state(key), (self.B, None, None))


BROKEN = {"garbage": "garbage\n", "empty": "", "short": "abcdef0123\n", "zero": "0" * 40 + "\n",
          "dangling": "ref: refs/heads/nowhere\n"}


class ApplyFixTests(ApplyBase):
    def test_commit_equal_to_base_applies_nothing(self):
        self.git(self.jarvis_repo(self.stage), "update-ref", self.pin_ref(self.stage), self.B)
        with (mock.patch.object(work_ports, "_transact") as transact,
              mock.patch.object(stage_git, "import_commit") as imported,
              self.assertRaisesRegex(StageError, "nothing to apply")):
            self.ports.apply(self.stage, None)
        transact.assert_not_called()
        imported.assert_not_called()
        self.assertEqual(self.state(), (self.B, None, None))

    def test_checkout_during_import_refuses_before_the_transaction(self):
        real = stage_git.import_commit

        def checkout_then_import(*args, **kwargs):
            self.git(self.repo, "symbolic-ref", "HEAD", REF)
            return real(*args, **kwargs)
        with (mock.patch.object(stage_git, "import_commit", checkout_then_import),
              self.assertRaisesRegex(StageError, "checked out")):
            self.ports.apply(self.stage, None)
        self.assertEqual(self.state(), (self.B, None, None))

    def test_absent_ref_and_absent_new_is_not_applied(self):
        self.git(self.repo, "update-ref", self.record("old"), self.B)
        self.git(self.repo, "update-ref", "-d", REF)
        with self.assertRaisesRegex(StageError, "does not match"):
            self.ports.applied(self.stage, "k")
        with self.assertRaisesRegex(StageError, "partial"):
            self.ports.undo(self.stage, "k")
        self.assertEqual(self.state(), (None, self.B, None))

    def test_absent_ref_with_no_records_is_not_at_base(self):
        self.git(self.repo, "update-ref", "-d", REF)
        with self.assertRaisesRegex(StageError, "does not match"):
            self.ports.applied(self.stage, "k")
        with self.assertRaisesRegex(StageError, "not at the stage base"):
            self.ports.undo(self.stage, "k")

    def test_absent_ref_with_both_records_is_not_applied(self):
        self.import_c()
        self.git(self.repo, "update-ref", self.record("old"), self.B)
        self.git(self.repo, "update-ref", self.record("new"), self.C)
        self.git(self.repo, "update-ref", "-d", REF)
        for call in (self.ports.applied, self.ports.undo):
            with self.assertRaisesRegex(StageError, "does not match"):
                call(self.stage, "k")
        self.assertEqual(self.state(), (None, self.B, self.C))


class BrokenRefTests(ApplyBase):
    def calls(self):
        return (lambda: self.ports.applied(self.stage, "k"),
                lambda: self.ports.undo(self.stage, "k"))

    def assert_refused(self, ref, *calls):
        path = Path(self.repo) / ".git" / ref
        original = path.read_bytes() if path.exists() else None
        path.parent.mkdir(parents=True, exist_ok=True)
        for shape, text in BROKEN.items():
            with self.subTest(ref=ref, shape=shape):
                _put(path, text)
                before = path.read_bytes()
                for call in calls:
                    with self.assertRaisesRegex(StageError, "broken ref refused"):
                        call()
                    self.assertEqual(path.read_bytes(), before)
        if original is None:
            path.unlink()
        else:
            path.write_bytes(original)

    def test_broken_integration_ref_before_apply(self):
        self.assert_refused(REF, lambda: self.ports.apply(self.stage, None), *self.calls())
        self.assertEqual(self.state(), (self.B, None, None))

    def test_broken_integration_ref_after_apply(self):
        self.ports.apply(self.stage, None)
        self.assert_refused(REF, *self.calls())
        self.assertEqual(self.state(), (self.C, self.B, self.C))

    def test_broken_lone_record_is_not_absent(self):
        for which in ("old", "new"):
            self.assert_refused(self.record(which), *self.calls())
        self.assertEqual(self.state(), (self.B, None, None))

    def test_broken_record_after_apply(self):
        self.ports.apply(self.stage, None)
        for which in ("old", "new"):
            self.assert_refused(self.record(which), *self.calls())
        self.assertEqual(self.state(), (self.C, self.B, self.C))

    def test_broken_record_stops_apply_moving_the_ref(self):
        path = Path(self.repo) / ".git" / self.record("old")
        path.parent.mkdir(parents=True, exist_ok=True)
        for shape in ("garbage", "empty", "short", "dangling"):
            with self.subTest(shape=shape):
                _put(path, BROKEN[shape])
                with self.assertRaises(StageError):
                    self.ports.apply(self.stage, None)
                self.assertEqual(self.ref(), self.B)

    def test_packed_garbage_line_refuses(self):
        packed = Path(self.repo) / ".git" / "packed-refs"
        self.assertFalse(packed.exists())
        _put(packed, f"# pack-refs with: peeled fully-peeled sorted \nzzzz {self.record('old')}\n")
        for call in self.calls():
            with self.assertRaisesRegex(StageError, "broken ref refused"):
                call()
        packed.unlink()

    def test_absent_record_with_a_stale_lock_is_not_proven_absent(self):
        lock = Path(self.repo) / ".git" / (self.record("old") + ".lock")
        lock.parent.mkdir(parents=True, exist_ok=True)
        _put(lock, "")
        with self.assertRaisesRegex(StageError, "broken ref refused"):
            self.ports.applied(self.stage, "k")
        lock.unlink()
        self.assertIs(self.ports.applied(self.stage, "k"), False)

    def test_record_that_is_a_directory_with_a_child_refuses(self):
        self.git(self.repo, "update-ref", self.record("old") + "/child", self.B)
        with self.assertRaisesRegex(StageError, "unexpected ref listing"):
            self.ports.applied(self.stage, "k")

    def test_empty_directory_at_a_record_is_absent(self):
        (Path(self.repo) / ".git" / self.record("old")).mkdir(parents=True)
        self.assertIs(self.ports.applied(self.stage, "k"), False)


class SliceChainTests(Base):
    BASE_FILES = (("keep.txt", "keep\n"),)

    def rig(self, count, after_first=None):
        head = self.git(self.repo, "rev-parse", "HEAD").strip()
        self.check_outputs *= count
        ports = self.build(targets={f"s{n}.txt": "file" for n in range(1, count + 1)})
        tips, stages = [], []

        def start(task):
            step, stage = task
            stages.append(stage)
            tips.append(self.commit_in(stage.path, f"s{step.ordinal}.txt", "s\n"))
            if step.ordinal == 1 and after_first:
                after_first()
            return "id"
        fake = types.SimpleNamespace(
            start=start, stop=lambda run_id: None,
            collect=lambda run_id: WorkerResult("completed", "s", (), ()))
        ports.route = lambda step: "w"
        ports.worker = lambda name: fake
        ports.task = lambda step, stage, findings: (step, stage)
        ports.budget_exhausted = lambda: False
        ports.needs_input = lambda result: False
        ports.verify_cwd = lambda stage: None
        ports.link_rescan = lambda stage: ()
        steps = [WorkStep(RUN, step_key(RUN, n, f"s{n}"), n, f"s{n}", StepState.PENDING, self.clock())
                 for n in range(1, count + 1)]
        return head, ports, steps, tips, stages

    def chain(self, count, after_first=None):
        head, ports, steps, tips, stages = self.rig(count, after_first)
        _, done = work_driver.drive(WorkRun(RUN, RunState.BUILDING, T0, T0), steps, booted(ports))
        self.assertEqual([step.state for step in done], [StepState.ACCEPTED] * count)
        self.assertEqual(len(stages), count)
        return head, ports, done, tips, stages

    def tip(self):
        return work_ports._ref(self.repo, REF)

    def test_second_slice_applies_on_the_integration_tip_and_undoes(self):
        head, ports, done, tips, stages = self.chain(2)
        self.assertEqual(stages[0].base, head)
        self.assertEqual(stages[1].base, tips[0])
        self.assertEqual(self.tip(), tips[1])
        key, receipted = ports.apply_intent(done[1])
        self.assertIs(receipted, True)
        self.assertIs(ports.applied(stages[1], key), True)
        ports.undo(stages[1], key)
        self.assertEqual(self.tip(), tips[0])
        self.assertIs(ports.applied(stages[1], key), False)
        first, _ = ports.apply_intent(done[0])
        self.assertIs(ports.applied(stages[0], first), True)

    def test_third_slice_builds_on_the_second(self):
        _, _, _, tips, stages = self.chain(3)
        self.assertEqual(stages[2].base, tips[1])
        self.assertEqual(self.tip(), tips[2])

    def test_head_moving_between_slices_does_not_change_the_base(self):
        _, _, _, tips, stages = self.chain(
            2, after_first=lambda: self.commit_in(self.repo, "z.txt", "z\n"))
        self.assertEqual(stages[1].base, tips[0])
        self.assertEqual(self.tip(), tips[1])

    def test_reattach_keeps_the_recorded_base(self):
        _, ports, done, tips, stages = self.chain(2)
        again = ports.stage_create(done[1])
        self.assertEqual((again.base, again.branch), (tips[0], stages[1].branch))

    def assert_move_between_slices_fails_closed(self, move):
        head, ports, steps, tips, stages = self.rig(2)
        real, seen = ports.stage_create, {}

        def stage_create(step):
            if step.ordinal == 2:
                move(head, tips[0])
                seen["refs"] = self.git(self.repo, "for-each-ref")
                seen["stages"] = sorted(p.name for p in stages[0].path.parent.iterdir())
            return real(step)
        ports.stage_create = stage_create
        with self.assertRaisesRegex(StageError, "does not match the ledger"):
            work_driver.drive(WorkRun(RUN, RunState.BUILDING, T0, T0), steps, booted(ports))
        self.assertEqual(len(stages), 1)  # slice 2's worker never started
        self.assertEqual(self.git(self.repo, "for-each-ref"), seen["refs"])
        self.assertEqual(sorted(p.name for p in stages[0].path.parent.iterdir()), seen["stages"])

    def test_ref_rewound_between_slices_fails_closed(self):
        self.assert_move_between_slices_fails_closed(
            lambda head, tip: self.git(self.repo, "update-ref", REF, head))

    def test_ref_deleted_between_slices_fails_closed(self):
        self.assert_move_between_slices_fails_closed(
            lambda head, tip: self.git(self.repo, "update-ref", "-d", REF))

    def test_ref_deleted_and_head_moved_between_slices_fails_closed(self):
        def move(head, tip):
            self.git(self.repo, "update-ref", "-d", REF)
            self.commit_in(self.repo, "z.txt", "z\n")
        self.assert_move_between_slices_fails_closed(move)

    def test_foreign_commit_on_the_tip_between_slices_fails_closed(self):
        def move(head, tip):
            tree = self.git(self.repo, "rev-parse", f"{tip}^{{tree}}").strip()
            foreign = self.git(self.repo, "commit-tree", tree, "-p", tip, input="foreign\n").strip()
            self.git(self.repo, "update-ref", REF, foreign)
        self.assert_move_between_slices_fails_closed(move)

    def test_first_slice_refuses_a_ref_the_ledger_never_recorded(self):
        head = self.git(self.repo, "rev-parse", "HEAD").strip()
        self.git(self.repo, "update-ref", REF, head)
        before = self.git(self.repo, "for-each-ref")
        with self.assertRaisesRegex(StageError, "does not match the ledger"):
            self.ports.stage_create(self.step)
        self.assertEqual(self.git(self.repo, "for-each-ref"), before)

    def test_without_a_receipt_the_ref_must_stay_at_the_recorded_start(self):
        head = self.git(self.repo, "rev-parse", "HEAD").strip()
        self.ports.stage_create(self.step)
        # A failed apply gate is not a receipt.
        self.ports.append_event(EventKind.PROGRESS, self.step.key,
                                {"gate": "apply", "passed": False, "findings": ["x"]})
        second = WorkStep(RUN, step_key(RUN, 2, "two"), 2, "two", StepState.PENDING, self.clock())
        third = WorkStep(RUN, step_key(RUN, 3, "three"), 3, "three", StepState.PENDING, self.clock())
        self.assertEqual(self.ports.stage_create(second).base, head)
        self.git(self.repo, "update-ref", "-d", REF)
        with self.assertRaisesRegex(StageError, "does not match the ledger"):
            self.ports.stage_create(third)
        self.assertEqual(self.git(self.repo, "for-each-ref", REF), "")

    def test_broken_or_symbolic_integration_ref_stops_stage_create(self):
        head = self.git(self.repo, "rev-parse", "HEAD").strip()
        path = Path(self.repo) / ".git" / REF
        path.parent.mkdir(parents=True, exist_ok=True)
        for shape, text in BROKEN.items():
            with self.subTest(shape=shape):
                _put(path, text)
                before = path.read_bytes()
                with self.assertRaisesRegex(StageError, "broken ref refused"):
                    self.ports.stage_create(self.step)
                self.assertEqual(path.read_bytes(), before)
        path.unlink()
        self.git(self.repo, "update-ref", OTHER, head)
        self.git(self.repo, "symbolic-ref", REF, OTHER)
        with self.assertRaisesRegex(StageError, "symbolic"):
            self.ports.stage_create(self.step)


class RunIdTests(Base):
    def test_bad_run_id_fails_before_any_target_write(self):
        head = self.git(self.repo, "rev-parse", "HEAD").strip()
        victim = "refs/heads/victim"
        injected = f"run1/main\nupdate {victim} {head}\nprepare\ncommit\n"
        before = self.git(self.repo, "for-each-ref")
        words = ("HEAD", "FETCH_HEAD", "ORIG_HEAD", "MERGE_HEAD", "refs", "main", "update", "start",
                 "delete", "prepare", "commit", "verify", "create", "option", "CON", "PRN", "AUX", "NUL",
                 *(f"COM{n}" for n in range(1, 10)), *(f"LPT{n}" for n in range(1, 10)))
        for run_id in (injected, "run1\n", "", 7, None, "run/1", "-run", "r" * 65,
                       "run 1", " run1", "run1\t", "run\x01", "run\x1b", "run\x00", "run\x7f",
                       "r\u00fcn", "\u0130", "\u0663", "run\u200b1", "\ufeffrun",
                       *words, *(w.lower() for w in words), *(w.upper() for w in words),
                       "Head", "Main", "cOn", "Lpt9"):
            with self.subTest(run_id=run_id):
                with self.assertRaisesRegex(StageError, "invalid run"):
                    self.build(run_id=run_id)
                self.assertEqual(self.git(self.repo, "for-each-ref", victim), "")
                self.assertEqual(self.git(self.repo, "for-each-ref"), before)

    def test_longest_run_id_builds(self):
        self.build(run_id="r" * 64)

    def test_near_misses_of_reserved_words_build(self):
        for run_id in ("COM10", "LPT10", "console", "HEADER", "mainline", "run-main"):
            with self.subTest(run_id=run_id):
                self.build(run_id=run_id)


class RefExactTests(Base):
    VARIANT = REF.replace("jarvis", "JARVIS")

    def head(self):
        return self.git(self.repo, "rev-parse", "HEAD").strip()

    def put(self, ref, text):
        path = Path(self.repo) / ".git" / ref
        path.parent.mkdir(parents=True, exist_ok=True)
        _put(path, text)

    def test_valid_ref_under_a_case_variant_directory_is_its_value(self):
        self.put(self.VARIANT, self.head() + "\n")
        self.assertEqual(work_ports._ref(self.repo, REF), self.head())

    def test_broken_shapes_under_a_case_variant_directory_refuse(self):
        for shape, text in BROKEN.items():
            with self.subTest(shape=shape):
                self.put(self.VARIANT, text)
                with self.assertRaisesRegex(StageError, "broken ref refused"):
                    work_ports._ref(self.repo, REF)

    def test_symbolic_ref_under_a_case_variant_directory_refuses(self):
        self.git(self.repo, "update-ref", OTHER, self.head())
        self.put(self.VARIANT, f"ref: {OTHER}\n")
        with self.assertRaisesRegex(StageError, "ref refused"):
            work_ports._ref(self.repo, REF)

    def test_case_variant_only_in_packed_refs_is_absent(self):
        _put(Path(self.repo) / ".git" / "packed-refs",
             f"# pack-refs with: peeled fully-peeled sorted \n{self.head()} {self.VARIANT}\n")
        self.assertIsNone(work_ports._ref(self.repo, REF))

    def test_tag_named_like_an_absent_ref_is_absent(self):
        self.git(self.repo, "update-ref", f"refs/tags/{REF}", self.head())
        self.assertIsNone(work_ports._ref(self.repo, REF))
        self.assertEqual(self.ports.stage_create(self.step).base, self.head())

    def test_tag_named_like_a_broken_ref_does_not_hide_it(self):
        self.git(self.repo, "update-ref", f"refs/tags/{REF}", self.head())
        for shape, text in BROKEN.items():
            with self.subTest(shape=shape):
                self.put(REF, text)
                with self.assertRaisesRegex(StageError, "broken ref refused"):
                    work_ports._ref(self.repo, REF)


class RebaseTests(ApplyBase):
    def assert_refused(self, gitdir, state, name, call):
        pause = gitdir / state
        pause.mkdir()
        _put(pause / "head-name", name + "\n")
        before = self.state()
        with self.assertRaisesRegex(StageError, "checked out"):
            call()
        self.assertEqual(self.state(), before)
        shutil.rmtree(pause)

    def test_paused_rebase_of_the_ref_refuses_apply_and_undo(self):
        main, linked = Path(self.repo) / ".git", self.linked()
        for call, setup in ((lambda: self.ports.apply(self.stage, None), None),
                            (lambda: self.ports.undo(self.stage, "k"),
                             lambda: self.ports.apply(self.stage, None))):
            if setup:
                setup()
            for gitdir in (main, linked):
                for state in ("rebase-merge", "rebase-apply"):
                    with self.subTest(gitdir=gitdir.name, state=state):
                        self.assert_refused(gitdir, state, REF, call)

    def test_case_variant_name_refuses(self):
        self.assert_refused(Path(self.repo) / ".git", "rebase-merge", REF.upper(),
                            lambda: self.ports.apply(self.stage, None))

    def test_paused_rebase_of_another_ref_does_not_refuse(self):
        pause = Path(self.repo) / ".git" / "rebase-merge"
        pause.mkdir()
        _put(pause / "head-name", OTHER + "\n")
        self.assertEqual(self.ports.apply(self.stage, None), self.C)
        self.ports.undo(self.stage, "k")
        self.assertEqual(self.ref(), self.B)

    def test_real_paused_rebase_in_a_linked_worktree_refuses(self):
        wt = self.home / "wt"
        # The short name: a full refname would make git detach instead of checking the branch out.
        self.git(self.repo, "worktree", "add", str(wt), REF.removeprefix("refs/heads/"))
        self.commit_in(wt, "clash.txt", "ours\n")
        onto = self.commit_in(self.repo, "clash.txt", "theirs\n")
        rebase = subprocess.run(
            ["git", "-C", str(wt), "-c", "user.name=t", "-c", "user.email=t@t", "rebase", onto],
            capture_output=True)
        self.assertNotEqual(rebase.returncode, 0)
        self.assertNotIn(REF, self.git(self.repo, "worktree", "list", "--porcelain"))
        with self.assertRaisesRegex(StageError, "checked out"):
            work_ports._refuse_checked_out(self.repo, REF)


class PrecheckPortTests(unittest.TestCase):
    """N6 G06: the default precheck port runs slice_precheck in-process on two fixture slices."""

    SPEC = ("@jarvis lane=FIX1 base=" + "a" * 40 + "\n"
            "Owned files: tests/test_x.py, scripts/test_durations.d/FIX1.json (new). Anything else is a STOP.\n"
            "Run: python -m unittest tests.test_x\n")
    DUR = "scripts/test_durations.d/FIX1.json"

    def run_port(self, with_durations=True, slice_id="FIX1", spec=SPEC):
        changes = [("A", "tests/test_x.py")]
        texts = {"tests/test_x.py": "import unittest\n"}
        if with_durations:
            changes.append(("A", self.DUR))
            texts[self.DUR] = '{"version": 1, "classes": {"tests.test_x.T": 1.0}}'
        facts = {"parent": "a" * 40, "head_files": [], "sources": {
            "scripts/conveyor.py": 'PROTECTED_DIRS = ("data/",)\nPROTECTED_FILES = ("uv.lock",)\n'}}
        report = "STATUS: PASS\nCOMMIT: " + "b" * 40 + "\nRUNS: 1 tests, 0 failures, exit 0\n"
        return work_ports.precheck(slice_id, spec, changes, texts=texts, report=report, facts=facts)

    def test_clean_slice_is_ok_and_hands_off(self):
        from jarvis.work_checks import Handoff, PrecheckResult, precheck_gate
        self.assertEqual(self.run_port(), PrecheckResult(True, ()))
        port = lambda s, t, c: self.run_port()  # noqa: E731
        self.assertEqual(precheck_gate(port, "FIX1", self.SPEC, []), Handoff("FIX1"))

    def test_missing_durations_file_fails_by_name_and_is_not_handed_off(self):
        from jarvis.work_checks import CheckRefused, PrecheckResult, precheck_gate
        self.assertEqual(self.run_port(with_durations=False), PrecheckResult(False, ("DURATION",)))
        out = precheck_gate(lambda s, t, c: self.run_port(with_durations=False), "FIX1", self.SPEC, [])
        self.assertIsInstance(out, CheckRefused)
        self.assertEqual((out.code, out.detail), ("precheck", "DURATION"))

    def test_junk_spec_or_other_lane_fails_spec(self):
        from tests.adversarial import HOSTILE_TEXT, each
        each(self, [None, "", "no header", *HOSTILE_TEXT],
             lambda spec: self.assertEqual(self.run_port(spec=spec).names, ("SPEC",)))
        self.assertEqual(self.run_port(slice_id="OTHER").names, ("SPEC",))

    def test_missing_report_and_facts_fail_closed(self):
        from jarvis.work_checks import precheck_gate
        facts = {"parent": "a" * 40, "head_files": [], "sources": {
            "scripts/conveyor.py": 'PROTECTED_DIRS = ("data/",)\nPROTECTED_FILES = ("uv.lock",)\n'}}
        out = work_ports.precheck("FIX1", self.SPEC, [("A", "tests/test_x.py")], facts=facts)
        self.assertFalse(out.ok)
        self.assertIn("REPORT", out.names)
        # No git facts: the checker answers CHECKER_ERROR, so the port gives None -> precheck_error.
        self.assertIsNone(work_ports.precheck("FIX1", self.SPEC, [("A", "tests/test_x.py")]))
        out = precheck_gate(lambda s, t, c: work_ports.precheck(s, t, c), "FIX1", self.SPEC, [("A", "tests/test_x.py")])
        self.assertEqual(out.code, "precheck_error")

    def checked(self, answer):
        import scripts.slice_precheck as checker
        with mock.patch.object(checker, "check", return_value=answer):
            return self.run_port()

    def test_non_list_checker_answer_is_none(self):
        class Items(list):
            pass
        for answer in ("", {}, (), None, set(), iter([]), Items()):
            self.assertIsNone(self.checked(answer), repr(answer))

    def test_checker_error_or_codeless_finding_is_none(self):
        from types import SimpleNamespace as F
        for answer in ([F(code="CHECKER_ERROR")], [F(code="SCOPE"), F(code="CHECKER_ERROR")],
                       [object()], [F(code=1)]):
            self.assertIsNone(self.checked(answer), repr(answer))
        self.assertEqual(self.checked([F(code="SCOPE")]).names, ("SCOPE",))

    def test_str_subclass_code_is_none_in_any_order(self):
        # A set used to dedupe S("SCOPE") into an earlier plain "SCOPE", so the
        # type check depended on finding order; every code is checked now.
        from types import SimpleNamespace as F

        class S(str):
            pass
        for answer in ([F(code="SCOPE"), F(code=S("SCOPE"))], [F(code=S("SCOPE")), F(code="SCOPE")],
                       [F(code="SCOPE"), F(code=None)], [F(code="SCOPE"), object()]):
            self.assertIsNone(self.checked(answer), repr(answer))
        self.assertEqual(self.checked([F(code="SCOPE"), F(code="SCOPE")]).names, ("SCOPE",))

    def test_checker_error_reaches_gate_as_precheck_error(self):
        from types import SimpleNamespace as F

        from jarvis.work_checks import precheck_gate
        out = precheck_gate(lambda s, t, c: self.checked([F(code="CHECKER_ERROR")]), "FIX1", self.SPEC, [])
        self.assertEqual(out.code, "precheck_error")

    def test_unloadable_checker_is_none(self):
        with mock.patch.object(work_ports.importlib, "import_module", side_effect=ImportError("gone")):
            self.assertIsNone(self.run_port())

    def test_port_module_imports_no_process_spawner(self):
        import ast
        tree = ast.parse(inspect.getsource(work_ports))
        mods = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        mods |= {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        self.assertFalse({"subprocess", "multiprocessing", "os.system"} & mods)
