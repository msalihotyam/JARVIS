"""Offline worker-port tests: repositories under TEMP, a fake runner and a fake clock; no program is started."""

import json
import math
import os
import shutil
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from jarvis import stage_git, work_live_writer
from jarvis.stage_commit import Refused, commit_stage
from jarvis.work_live_writer import MAX_POLL_S, MAX_RENEW_S, MAX_TIME_LIMIT_S, LiveClaudeWriter
from jarvis.workers.base import AgentProfile
from jarvis.workers.claude import WorkerRefused
from jarvis.write_stage import Stage, StageManager

PROFILE = AgentProfile(name="coder", tools=frozenset({"Edit", "Write"}), paths=frozenset({"a.txt"}),
                       network=False, max_turns=12, budget_sessions=2)


def payload(**changes):
    row = {"type": "result", "subtype": "success", "is_error": False, "result": "done", **changes}
    return "log line\n" + json.dumps(row)


class FakeRunner:
    """A program that ends by itself after ``polls`` polls (None: never), then ``edit`` has run."""

    def __init__(self, polls=0, edit=None):
        self.polls, self.edit = polls, edit
        self.text, self.exit_code = payload(), 0
        self.started, self.cwds, self.kills = [], [], []
        self.deaf_kills = 0  # So many kills do nothing.
        self.poll_error = None
        self.codes = {}

    def start(self, argv, cwd, env, stdin, verify_cwd):
        verify_cwd()
        self.started.append(argv)
        self.cwds.append(cwd)
        handle = len(self.started)
        self.codes[handle] = None
        if self.polls == 0:
            self.finish(handle)
        return handle

    def finish(self, handle):
        if self.edit:
            self.edit()
        self.codes[handle] = self.exit_code

    def poll(self, handle):
        if self.poll_error:
            raise self.poll_error
        if self.codes[handle] is None and self.polls is not None:
            self.polls -= 1
            if self.polls <= 0:
                self.finish(handle)
        return self.codes[handle]

    def kill(self, handle):
        self.kills.append(handle)
        if len(self.kills) > self.deaf_kills:
            self.codes[handle] = 1

    def output(self, handle):
        if isinstance(self.text, Exception):
            raise self.text
        return self.text


class _Case(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory(dir=os.environ["TEMP"])
        cls.addClassCleanup(tmp.cleanup)
        home = Path(tmp.name).resolve()
        manager = StageManager(home / "stages")
        cls.template = manager.create_repo(home / "project")
        (cls.template / "a.txt").write_bytes(b"one\n")
        (cls.template / "crlf.txt").write_bytes(b"x\r\ny\r\n")
        manager._git(cls.template, "add", "-A")
        manager._git(cls.template, "commit", "-q", "-m", "base")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=os.environ["TEMP"])
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.scratch = self.root / "scratch"
        self.home = self.root / "home"
        self.jarvis = self.root / "jarvis"
        for folder in (self.scratch, self.home, self.jarvis):
            folder.mkdir()
        patcher = patch.object(tempfile, "tempdir", str(self.scratch))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.manager = StageManager(self.root / "stages")
        self.repo = shutil.copytree(self.template, self.root / "project")
        self.stage = self.manager.create(self.repo, "run1", "slice1")
        self.runner = FakeRunner(edit=self.edit)
        self.now = 1000.0
        self.sleeps = []
        self.renewals = []
        self.commits = []
        real = commit_stage

        def spy(*args, **kw):
            self.commits.append((self.now, len(self.renewals)))
            return real(*args, **kw)
        patcher = patch.object(work_live_writer, "commit_stage", spy)
        patcher.start()
        self.addCleanup(patcher.stop)

    def edit(self):
        (self.stage.path / "a.txt").write_bytes(b"two\n")

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def renew(self):
        self.renewals.append(self.now)
        return True

    def options(self, **changes):
        return {
            "manager": self.manager, "runner": self.runner, "command": str(self.root / "claude-not-run.exe"),
            "max_budget_usd": 1.0, "jarvis_repo": self.jarvis, "home": self.home, "environ": {"PATH": ""},
            "time_limit_s": 60.0, "stop_requested": lambda: False, "renew_lease": self.renew,
            "clock": lambda: self.now, "sleep": self.sleep, **changes,
        }

    def writer(self, profile=PROFILE, **changes):
        return LiveClaudeWriter(profile, **self.options(**changes))

    def begin(self, **changes):
        writer = self.writer(**changes)
        writer.verify_cwd(self.stage)
        return writer, writer.start("edit a.txt")

    def tip(self):
        return self.manager._claim(self.stage)

    def refused(self, code, call, *args, **kw):
        with self.assertRaises(WorkerRefused) as caught:
            call(*args, **kw)
        self.assertEqual(caught.exception.code, code)

    def assertEnded(self):
        """No program left, no run folder left, nothing committed."""
        self.assertNotIn(None, self.runner.codes.values())
        self.assertEqual(os.listdir(self.scratch), [])
        self.assertEqual(self.commits, [])
        self.assertEqual(self.tip(), self.stage.base)


class LiveWriterContractTests(_Case):
    """The tests the contract names."""

    def test_start_without_verified_stage_refused(self):
        writer = self.writer()
        self.refused("stage_not_verified", writer.start, "edit")
        writer.verify_cwd(self.stage)
        writer.start("edit")
        self.refused("stage_not_verified", writer.start, "again")  # One check serves one start.
        writer.verify_cwd(self.stage)
        self.refused("stage_missing", writer.verify_cwd, replace(self.stage, path=self.root / "gone"))
        self.refused("stage_not_verified", writer.start, "again")  # A failed check takes the old one away.
        self.assertEqual(len(self.runner.started), 1)

    def test_stop_mark_ends_program(self):
        for answer in (True, None, 0, "", OSError("x")):
            with self.subTest(repr(answer)):
                self.runner = FakeRunner(polls=None, edit=self.edit)

                def mark(answer=answer):
                    if self.now < 1003:
                        return False
                    if isinstance(answer, Exception):
                        raise answer
                    return answer
                self.now = 1000.0
                writer, run = self.begin(stop_requested=mark)
                self.refused("stopped", writer.collect, run)
                self.assertEqual(self.runner.kills, [1])
                self.assertEqual(self.now, 1003)
                self.assertEnded()

    def test_time_limit_ends_program(self):
        self.runner.polls = None
        writer, run = self.begin(time_limit_s=2.5)
        result = writer.collect(run)
        self.assertEqual((result.status, result.evidence), ("timeout", ("time_limit",)))
        self.assertEqual(self.sleeps, [1.0, 1.0, 0.5])
        self.assertEqual(self.runner.kills, [1])
        self.assertEnded()
        self.assertIs(writer.collect(run), result)

    def test_lost_lease_ends_program(self):
        for answer in (False, None, 1, OSError("x")):
            with self.subTest(repr(answer)):
                self.runner = FakeRunner(polls=None)
                self.now = 1000.0
                calls = []

                def renew(answer=answer, calls=calls):
                    calls.append(self.now)
                    if len(calls) < 3:
                        return True
                    if isinstance(answer, Exception):
                        raise answer
                    return answer
                writer, run = self.begin(renew_lease=renew, renew_s=5)
                self.refused("lease_lost", writer.collect, run)
                self.assertEqual(calls, [1000, 1005, 1010])
                self.assertEqual(self.runner.kills, [1])
                self.assertEnded()

    def test_no_commit_after_stop_or_error(self):
        writer, run = self.begin()  # The program has ended well, and then the stop comes.
        writer.stop(run)
        self.refused("stopped", writer.collect, run)
        self.assertEnded()
        for changes, code, status in (({"is_error": True}, 0, "failed"), ({}, 3, "failed"),
                                      ({"subtype": "error_max_turns"}, 0, "partial")):
            with self.subTest(changes, code=code):
                self.runner = FakeRunner(edit=self.edit)
                self.runner.text, self.runner.exit_code = payload(**changes), code
                writer, run = self.begin()
                self.assertEqual(writer.collect(run).status, status)
                self.assertEnded()

    def test_no_program_is_worker_refused(self):
        for command in (None, "", "  ", 5, b"C:\\x.exe"):
            with self.subTest(repr(command)):
                self.refused("no_program", self.writer, command=command)
        self.refused("command_not_absolute", self.writer, command="claude.exe")

    def test_jarvis_repo_is_a_denied_root(self):
        writer = self.writer(jarvis_repo=self.stage.path.parent)
        writer.verify_cwd(self.stage)
        self.refused("stage_in_denied_root", writer.start, "edit")
        self.assertEqual(self.runner.started, [])
        for repo in (None, "", ".", "jarvis", self.root / "gone", b"C:\\", 5, "C:\\\0"):
            with self.subTest(repr(repo)):
                self.refused("jarvis_repo_invalid", self.writer, jarvis_repo=repo)
        self.runner.polls = 0
        self.begin()
        self.assertIn(self.jarvis.name, " ".join(self.runner.started[0]))

    def test_finished_worker_is_committed_once(self):
        self.runner.polls = 4
        writer, run = self.begin()
        result = writer.collect(run)
        self.assertEqual(result.status, "completed")
        self.assertNotEqual(self.tip(), self.stage.base)
        self.assertEqual(result.evidence[-3:],
                         (f"commit={self.tip()}", "changed=True", "line_ends_only_files=0/1"))
        self.assertIn(b"+two", self.manager.diff(self.stage))
        self.assertIs(writer.collect(run), result)
        writer.stop(run)
        self.assertIs(writer.collect(run), result)
        self.assertEqual(len(self.commits), 1)
        self.assertEqual(self.runner.kills, [])
        self.assertEqual(self.runner.cwds, [str(self.stage.path)])
        self.assertEqual(os.listdir(self.scratch), [])


class LiveWriterCommitTests(_Case):
    def test_lease_is_renewed_before_the_commit(self):
        writer, run = self.begin()
        writer.collect(run)
        self.assertEqual(self.commits, [(1000.0, 2)])  # Before the start and before the commit.

    def test_no_commit_when_lease_or_stop_changes_after_the_end(self):
        for word, name, bad in (("lease_lost", "renew_lease", False), ("stopped", "stop_requested", True)):
            with self.subTest(word):
                answers = [not bad]  # Read once before the start; the program ends at once.
                writer, run = self.begin(**{name: lambda bad=bad, answers=answers: answers.pop() if answers else bad})
                self.refused(word, writer.collect, run)
                self.assertEnded()

    def test_stop_mark_set_while_renewing_wins(self):
        marks = []

        def renew():
            self.renewals.append(1)
            if len(self.renewals) == 2:
                marks.append(1)
            return True
        writer, run = self.begin(renew_lease=renew, stop_requested=lambda: bool(marks))
        self.refused("stopped", writer.collect, run)
        self.assertEnded()

    def test_nothing_starts_on_stop_mark_or_lost_lease(self):
        for word, changes in (("stopped", {"stop_requested": lambda: True}), ("lease_lost", {"renew_lease": lambda: None})):
            with self.subTest(word):
                self.refused(word, self.begin, **changes)
                self.assertEqual(self.runner.started, [])

    def test_time_limit_does_not_count_the_commit(self):
        self.runner.polls = 3

        def renew():
            self.now += 500  # Far over the limit once the program has ended.
            return True
        writer, run = self.begin(renew_lease=renew, time_limit_s=10)
        self.assertEqual(writer.collect(run).status, "completed")

    def test_refused_commit_is_never_done(self):
        writer, run = self.begin()
        with patch.object(work_live_writer, "commit_stage", lambda *args: Refused("mode", "x")):
            self.refused("commit_refused_mode", writer.collect, run)
        self.refused("commit_refused_mode", writer.collect, run)
        self.assertEqual(self.commits, [])

    def test_second_run_in_a_committed_stage_is_refused(self):
        writer, run = self.begin()
        writer.collect(run)
        tip = self.tip()
        self.runner.edit = lambda: (self.stage.path / "a.txt").write_bytes(b"three\n")
        writer.verify_cwd(self.stage)
        self.refused("commit_refused_tip_moved", writer.collect, writer.start("revise"))
        self.assertEqual(self.tip(), tip)

    def judge(self):
        """What the driver's scope check does with the tip: import it and pin it as the judged commit."""
        repo = self.manager.root.parent / (self.manager.root.name + "-repos") / "run1"
        stage_git.import_commit(self.stage.path, repo, self.tip(), self.stage.base)
        self.manager._git(repo, "update-ref", "refs/jarvis/judged/run1/slice1", self.tip())
        return repo

    def test_revision_commits_on_top_of_the_judged_commit(self):
        writer, run = self.begin()
        writer.collect(run)
        first, repo = self.tip(), self.judge()
        self.runner.edit = lambda: (self.stage.path / "a.txt").write_bytes(b"three\n")
        writer.verify_cwd(self.stage)
        result = writer.collect(writer.start("revise"))
        self.assertIn(f"commit={self.tip()}", result.evidence)
        self.judge()
        self.assertEqual(self.manager._git(repo, "rev-list", f"{self.stage.base}..{self.tip()}").decode().split(),
                         [self.tip(), first])
        self.assertEqual(self.manager._git(repo, "show", f"{self.tip()}:a.txt"), b"three\n")

    def test_revision_on_a_tip_of_someone_else_is_refused(self):
        for judged in (False, True):  # The foreign commit alone, and judged as well: neither is this writer's.
            with self.subTest(judged=judged):
                self.stage = self.manager.create(self.repo, "run2", f"slice{judged:d}")
                self.runner = FakeRunner(edit=self.edit)
                writer, run = self.begin()
                writer.collect(run)
                repo = self.manager.root.parent / (self.manager.root.name + "-repos") / "run2"
                ref = f"refs/jarvis/judged/run2/slice{judged:d}"
                stage_git.import_commit(self.stage.path, repo, self.tip(), self.stage.base)
                self.manager._git(repo, "update-ref", ref, self.tip())
                git = self.manager._git
                other = git(self.stage.path, "commit-tree", f"{self.tip()}^{{tree}}", "-p", self.tip(),
                            "-m", "other").decode().strip()
                git(self.stage.path, "update-ref", f"refs/heads/{self.stage.branch}", other)
                if judged:
                    stage_git.import_commit(self.stage.path, repo, other, self.stage.base)
                    git(repo, "update-ref", ref, other)
                self.runner.edit = lambda: (self.stage.path / "a.txt").write_bytes(b"three\n")
                writer.verify_cwd(self.stage)
                self.refused("commit_refused_tip_moved", writer.collect, writer.start("revise"))
                self.assertEqual(self.tip(), other)

    def refused_revision(self, *judged):
        """A revision while the judged ref of the slice is not on the commit this writer made."""
        writer, run = self.begin()
        writer.collect(run)
        first, repo = self.tip(), self.judge()
        self.manager._git(repo, "update-ref", *judged)
        self.runner.edit = lambda: (self.stage.path / "a.txt").write_bytes(b"three\n")
        writer.verify_cwd(self.stage)
        self.refused("commit_refused_tip_moved", writer.collect, writer.start("revise"))
        self.assertEqual(self.tip(), first)

    def test_revision_while_another_commit_is_judged_is_refused(self):
        self.refused_revision("refs/jarvis/judged/run1/slice1", self.stage.base)

    def test_revision_without_a_judged_commit_is_refused(self):
        self.refused_revision("-d", "refs/jarvis/judged/run1/slice1")

    def test_a_revision_goes_on_after_a_restart(self):
        writer, run = self.begin()
        writer.collect(run)
        first, repo = self.tip(), self.judge()
        self.runner.edit = lambda: (self.stage.path / "a.txt").write_bytes(b"three\n")
        again, run = self.begin()  # A new writer knows nothing of the first one.
        self.assertIsNot(again, writer)
        evidence = again.collect(run).evidence
        self.assertIn(f"commit={self.tip()}", evidence)
        self.judge()
        self.assertEqual(self.manager._git(repo, "rev-list", f"{self.stage.base}..{self.tip()}").decode().split(),
                         [self.tip(), first])
        self.assertEqual(self.manager._git(repo, "show", f"{self.tip()}:a.txt"), b"three\n")

    def test_neg_an_unknown_tip_after_a_restart_is_refused(self):
        writer, run = self.begin()
        writer.collect(run)
        first, repo = self.tip(), self.judge()
        git = self.manager._git
        other = git(self.stage.path, "commit-tree", f"{first}^{{tree}}", "-p", first, "-m", "other").decode().strip()
        self.runner.edit = lambda: (self.stage.path / "a.txt").write_bytes(b"three\n")
        ref = "refs/jarvis/judged/run1/slice1"
        for name, tip, judged in (("unjudged", first, ("-d", ref)), ("other_judged", first, (ref, self.stage.base)),
                                  ("moved_on", other, (ref, first))):
            with self.subTest(name):
                git(self.stage.path, "update-ref", f"refs/heads/{self.stage.branch}", tip)
                git(repo, "update-ref", *judged)
                again, run = self.begin()
                self.refused("commit_refused_tip_moved", again.collect, run)
                self.assertEqual(self.tip(), tip)

    def test_unedited_stage_is_reported_unchanged(self):
        self.runner.edit = None
        writer, run = self.begin()
        self.assertEqual(writer.collect(run).evidence[-2:], (f"commit={self.stage.base}", "changed=False"))

    def test_line_ends_alone_are_reported(self):
        (self.repo / ".gitattributes").write_bytes(b"crlf.txt text eol=crlf\n")
        self.manager._git(self.repo, "add", ".gitattributes")
        self.manager._git(self.repo, "commit", "-q", "-m", "rule")
        for name, edit, count in (("s2", None, "1/1"), ("s3", self.edit, "1/2")):
            with self.subTest(name):
                self.stage = self.manager.create(self.repo, "run2", name)
                self.runner = FakeRunner(edit=edit)
                writer, run = self.begin()
                self.assertEqual(writer.collect(run).evidence[-2:], ("changed=True", f"line_ends_only_files={count}"))

    def test_unreadable_line_ends_are_unknown(self):
        def broken(*args):
            raise stage_git.StageGitError("x")
        for answer in (broken, lambda *args: b"odd\0"):
            with self.subTest(answer.__name__), patch.object(stage_git, "run", answer):
                self.assertEqual(work_live_writer._line_end_files(self.stage, self.stage.base), "unknown")

    def test_added_empty_file_is_not_a_line_end_change(self):
        self.runner.edit = lambda: (self.stage.path / "new\t.txt" if os.name != "nt"
                                    else self.stage.path / "new.txt").write_bytes(b"")
        writer, run = self.begin()
        self.assertEqual(writer.collect(run).evidence[-1], "line_ends_only_files=0/1")


class LiveWriterGuardTests(_Case):
    def test_program_that_does_not_end_is_named(self):
        self.runner.polls, self.runner.deaf_kills = None, 1
        writer, run = self.begin(time_limit_s=1)
        self.assertEqual(writer.collect(run).status, "timeout")  # The second kill worked.
        self.assertEqual(self.runner.kills, [1, 1])
        self.runner = FakeRunner(polls=None)
        self.runner.deaf_kills = 99
        writer, run = self.begin(time_limit_s=1)
        self.refused("program_still_running", writer.collect, run)
        self.refused("program_still_running", writer.stop, run)
        self.assertEqual(self.commits, [])

    def test_unknown_program_state_is_refused(self):
        self.runner.polls = None
        writer, run = self.begin()
        self.runner.poll_error = OSError("x")
        self.refused("program_state_unknown", writer.status, run)
        self.refused("program_still_running", writer.collect, run)
        self.assertEqual(self.commits, [])

    def test_unreadable_output_is_refused(self):
        self.runner.text = OSError("output still open")
        writer, run = self.begin()
        self.refused("output_unreadable", writer.collect, run)
        self.assertEnded()  # Its run folder is gone too.
        self.refused("output_unreadable", writer.collect, run)

    def test_unreadable_output_of_a_stopped_program_leaves_no_folder(self):
        self.runner.polls, self.runner.text = None, OSError("output still open")
        writer, run = self.begin()
        writer.stop(run)
        self.refused("stopped", writer.collect, run)
        self.assertEnded()

    def test_output_that_breaks_the_parser_leaves_no_folder(self):
        hostile = '{"a": ' + "[" * 200_000
        for stopped, code in ((False, "output_unreadable"), (True, "stopped")):
            with self.subTest(stopped=stopped):
                self.runner = FakeRunner(polls=None if stopped else 0)
                self.runner.text = hostile
                writer, run = self.begin()
                if stopped:
                    writer.stop(run)
                self.refused(code, writer.collect, run)
                self.assertEnded()

    def test_exit_code_that_is_no_int_is_a_failure(self):
        for code in (False, 0.0, "0"):
            with self.subTest(repr(code)):
                self.runner = FakeRunner(edit=self.edit)
                self.runner.exit_code = code
                writer, run = self.begin()
                self.assertEqual(writer.collect(run).status, "failed")
                self.assertEnded()

    def test_second_collect_while_the_first_commits_is_told_running(self):
        writer, run = self.begin()
        real, inside, go = work_live_writer.commit_stage, threading.Event(), threading.Event()

        def commit(*args):
            inside.set()
            self.assertTrue(go.wait(60))
            return real(*args)
        results = []
        with patch.object(work_live_writer, "commit_stage", commit):
            first = threading.Thread(target=lambda: results.append(writer.collect(run)))
            first.start()
            try:
                self.assertTrue(inside.wait(60))
                self.refused("running", writer.collect, run)
                self.refused("running", writer.collect, run)
            finally:
                go.set()
                first.join(60)
        self.assertEqual([r.status for r in results], ["completed"])
        self.assertIs(writer.collect(run), results[0])
        self.assertEqual(len(self.commits), 1)

    def test_neg_a_second_collect_never_overwrites_the_first_outcome(self):
        def refuse(*args):
            return Refused("tip_moved", "x")
        for name, commit, status in (("done", work_live_writer.commit_stage, "completed"), ("refused", refuse, None)):
            with self.subTest(name):
                self.runner = FakeRunner(edit=self.edit)
                writer, run = self.begin()
                inside, go, results = threading.Event(), threading.Event(), []

                def gated(*args, commit=commit, inside=inside, go=go):
                    inside.set()
                    self.assertTrue(go.wait(60))
                    return commit(*args)

                def first(writer=writer, run=run, results=results):
                    try:
                        results.append(writer.collect(run))
                    except WorkerRefused as exc:
                        results.append(exc.code)
                with patch.object(work_live_writer, "commit_stage", gated):
                    thread = threading.Thread(target=first)
                    thread.start()
                    try:
                        self.assertTrue(inside.wait(60))
                        self.refused("running", writer.collect, run)
                        self.refused("commit_started", writer.stop, run)
                        self.assertIsNone(writer._runs[run].outcome)  # Neither of the two left a word.
                    finally:
                        go.set()
                        thread.join(60)
                self.assertEqual(len(results), 1)
                if status is None:
                    self.assertEqual(results[0], "commit_refused_tip_moved")
                    self.refused(results[0], writer.collect, run)
                else:
                    self.assertEqual(results[0].status, status)
                    self.assertIs(writer.collect(run), results[0])
                    self.assertEqual(len(self.commits), 1)

    def test_the_run_folder_goes_on_every_way_out(self):
        hostile = '{"a": ' + "[" * 200_000
        for name, polls, text, code in (
                ("done", 0, payload(), None), ("failed", 0, payload(is_error=True), None),
                ("time limit", None, payload(), None), ("stopped", None, payload(), "stopped"),
                ("output raises", 0, OSError("x"), "output_unreadable"),
                ("parser raises", 0, hostile, "output_unreadable"),
                ("stopped and parser raises", None, hostile, "stopped")):
            with self.subTest(name):
                self.runner = FakeRunner(polls=polls)
                self.runner.text = text
                writer, run = self.begin(time_limit_s=1)
                self.assertNotEqual(os.listdir(self.scratch), [])
                if code == "stopped":
                    writer.stop(run)
                if code is None:
                    writer.collect(run)
                else:
                    self.refused(code, writer.collect, run)
                self.assertEqual(os.listdir(self.scratch), [])
                self.assertNotIn(None, self.runner.codes.values())

    def test_an_interrupted_start_leaves_no_program_and_no_folder(self):
        real = work_live_writer._Kept.start

        def begun(kept, *args):
            real(kept, *args)
            raise KeyboardInterrupt
        for name, target, attribute, value in (
                ("program begun", work_live_writer._Kept, "start", begun),
                ("not registered", work_live_writer, "_Live", Mock(side_effect=KeyboardInterrupt))):
            with self.subTest(name):
                self.runner = FakeRunner(polls=None)
                writer = self.writer()
                writer.verify_cwd(self.stage)
                with patch.object(target, attribute, value), self.assertRaises(KeyboardInterrupt):
                    writer.start("edit")
                self.assertEqual(self.runner.kills, [1])
                self.assertEnded()
                # It was a session and may have edited the stage: neither its slot nor its stage is free again.
                writer.verify_cwd(self.stage)
                self.refused("stage_busy", writer.start, "edit")
                writer.verify_cwd(self.manager.create(self.repo, "run1", "other-" + name.split()[0]))
                writer.stop(writer.start("edit"))
                writer.verify_cwd(self.stage)
                self.refused("budget_sessions_exhausted", writer.start, "edit")

    def test_a_start_interrupted_after_the_run_is_known_leaves_no_run(self):
        class Slots(list):
            after, cut = False, True

            def remove(self, item):
                cut, self.cut = self.cut, False
                if not cut or self.after:
                    super().remove(item)
                if cut:
                    raise KeyboardInterrupt

        for name in ("_starting", "_launching"):
            for after in (False, True):
                with self.subTest(name, after=after):
                    self.runner = FakeRunner(polls=None)
                    writer = self.writer()
                    writer.verify_cwd(self.stage)
                    slots = Slots()
                    slots.after = after
                    setattr(writer, name, slots)
                    with self.assertRaises(KeyboardInterrupt):
                        writer.start("edit")
                    self.assertFalse(slots.cut)
                    self.assertEqual((writer._runs, self.runner.kills, writer.busy()), ({}, [1], False))
                    self.assertEnded()
                    # One slot is used, not two and not none.
                    self.assertEqual((len(writer._starting), len(writer._launching)), (1, 1))
                    writer.verify_cwd(self.stage)
                    self.refused("stage_busy", writer.start, "edit")
                    writer.verify_cwd(self.manager.create(self.repo, "run1", f"other{name}-{int(after)}"))
                    writer.stop(writer.start("edit"))
                    writer.verify_cwd(self.stage)
                    self.refused("budget_sessions_exhausted", writer.start, "edit")

    def test_busy_from_the_launch_to_the_proven_end(self):
        asked, during = [], []
        writer = self.writer(session=asked.append)
        self.runner.polls = None
        self.assertFalse(writer.busy())
        writer.verify_cwd(self.stage)
        real = self.runner.start
        with patch.object(self.runner, "start", side_effect=lambda *a: during.append(asked[0]()) or real(*a)):
            run = writer.start("edit")
        self.assertEqual((during, writer.busy()), ([True], True))
        self.runner.codes[1] = 0  # ended, but not collected: its work is not committed yet
        self.assertTrue(writer.busy())
        writer.collect(run)
        self.assertFalse(writer.busy())

    def test_neg_an_interrupted_start_is_busy_while_its_program_runs(self):
        self.runner.polls, self.runner.deaf_kills = None, 99
        writer = self.writer()
        writer.verify_cwd(self.stage)
        with patch.object(work_live_writer, "_Live", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            writer.start("edit")
        self.assertTrue(writer.busy())
        self.runner.codes[1] = 1
        self.assertFalse(writer.busy())

    def test_neg_a_start_interrupted_before_the_handle_came_stays_busy(self):
        self.runner.polls = None
        writer = self.writer()
        writer.verify_cwd(self.stage)
        real = self.runner.start

        def cut(*args):
            real(*args)  # The program runs, and nobody holds its handle.
            raise KeyboardInterrupt
        with patch.object(self.runner, "start", cut), self.assertRaises(KeyboardInterrupt):
            writer.start("edit")
        self.assertTrue(writer.busy())
        writer.verify_cwd(self.stage)
        self.refused("stage_busy", writer.start, "edit")

    def test_a_runner_that_refuses_leaves_nothing_busy(self):
        writer = self.writer()
        writer.verify_cwd(self.stage)
        with patch.object(self.runner, "start", side_effect=OSError("x")), self.assertRaises(Exception):
            writer.start("edit")
        self.assertFalse(writer.busy())
        writer.verify_cwd(self.stage)
        writer.collect(writer.start("edit"))

    def test_a_second_interrupt_leaves_the_writer_busy_only_until_the_program_ended(self):
        class Cut(list):
            def remove(self, item):
                raise KeyboardInterrupt

        for name in ("not registered", "registered"):
            with self.subTest(name):
                self.runner = FakeRunner(polls=None)
                writer = self.writer()
                writer.verify_cwd(self.stage)
                if name == "registered":
                    writer._launching = Cut()
                    first = patch.object(self.runner, "text", self.runner.text)
                else:
                    first = patch.object(work_live_writer, "_Live", side_effect=KeyboardInterrupt)
                with first, patch.object(self.runner, "kill", side_effect=KeyboardInterrupt), \
                        self.assertRaises(KeyboardInterrupt):
                    writer.start("edit")
                self.assertEqual(len(writer._runs), int(name == "registered"))
                self.assertTrue(writer.busy())
                self.runner.codes[1] = 1
                self.assertFalse(writer.busy())

    def test_neg_a_refused_session_starts_nothing_and_gives_the_slot_back(self):
        answers = [WorkerRefused("other_slice_running")] * 3 + [None]
        writer = self.writer(session=Mock(side_effect=answers))
        for _ in range(3):  # more often than there are slots
            writer.verify_cwd(self.stage)
            self.refused("other_slice_running", writer.start, "edit")
            self.assertEqual((writer.busy(), self.runner.started), (False, []))
        writer.verify_cwd(self.stage)
        writer.collect(writer.start("edit"))
        self.refused("callback_invalid", self.writer, session=1)

    def test_neg_a_program_that_still_runs_keeps_its_folder(self):
        self.runner.polls, self.runner.deaf_kills = None, 99
        with patch.object(work_live_writer, "_Live", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            self.begin()
        self.assertEqual((self.runner.kills, len(os.listdir(self.scratch))), ([1], 1))

    def test_an_interrupted_stop_is_cleared_by_the_next_call(self):
        self.runner.polls = None
        writer, run = self.begin()
        with patch.object(self.runner, "kill", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            writer.stop(run)
        self.assertNotEqual(os.listdir(self.scratch), [])
        self.refused("stopped", writer.collect, run)
        self.assertEnded()

    def test_kill_is_tried_when_the_program_cannot_be_asked(self):
        self.runner.polls = None
        writer, run = self.begin()
        self.runner.poll_error = OSError("x")
        self.refused("program_still_running", writer.stop, run)
        self.assertEqual(self.runner.codes, {1: 1})
        self.runner.poll_error = None
        self.refused("stopped", writer.collect, run)
        self.assertEnded()

    def test_start_slot_is_taken_before_the_launch(self):
        other = self.manager.create(self.repo, "run1", "slice2")
        for budget, stage, code in ((1, other, "budget_sessions_exhausted"), (2, self.stage, "stage_busy")):
            with self.subTest(code):
                self.runner = FakeRunner(polls=None)
                writer = self.writer(replace(PROFILE, budget_sessions=budget))
                real, seen = self.runner.start, []

                def start(*args, writer=writer, stage=stage, code=code, real=real, seen=seen):
                    writer.verify_cwd(stage)  # A second start while this launch is under way.
                    self.refused(code, writer.start, "second")
                    seen.append(code)
                    return real(*args)
                writer.verify_cwd(self.stage)
                with patch.object(self.runner, "start", start):
                    writer.stop(writer.start("first"))
                self.assertEqual((seen, len(self.runner.started)), ([code], 1))

    def test_failed_start_gives_its_slot_back(self):
        writer = self.writer(replace(PROFILE, budget_sessions=1))
        writer.verify_cwd(self.stage)
        with patch.object(self.runner, "start", side_effect=OSError("x")):
            self.refused("program_start_failed", writer.start, "edit")
        writer.verify_cwd(self.stage)
        self.assertEqual(writer.collect(writer.start("edit")).status, "completed")

    def test_bad_clock_ends_program(self):
        for bad in (999.0, math.nan, math.inf, None, True, 10 ** 400, "2000", OSError("x")):
            with self.subTest(repr(bad)[:20]):
                self.runner = FakeRunner(polls=None)
                values = [1000.0]

                def clock(bad=bad, values=values):
                    if values:
                        return values.pop()
                    if isinstance(bad, Exception):
                        raise bad
                    return bad
                writer, run = self.begin(clock=clock)
                self.refused("clock_invalid", writer.collect, run)
                self.assertEqual(self.runner.kills, [1])
                self.assertEnded()

    def test_failing_sleep_and_interrupt_end_program(self):
        def broken(seconds):
            raise OSError("x")

        def interrupt(seconds):
            raise KeyboardInterrupt
        self.runner.polls = None
        writer, run = self.begin(sleep=broken)
        self.refused("clock_invalid", writer.collect, run)
        self.assertEnded()
        for deaf in (0, 99):
            with self.subTest(deaf=deaf):
                self.runner = FakeRunner(polls=None)
                self.runner.deaf_kills = deaf
                writer, run = self.begin(sleep=interrupt)
                with self.assertRaises(KeyboardInterrupt):
                    writer.collect(run)
                self.assertTrue(self.runner.kills)
                self.refused("stopped", writer.collect, run)
                self.assertEqual(self.commits, [])

    def test_stop_during_the_wait_keeps_its_word(self):
        self.runner.polls = None
        writer, run = self.begin(sleep=lambda seconds: writer.stop(run), time_limit_s=60)
        self.assertEqual(writer.status(run), "running")
        self.refused("stopped", writer.collect, run)
        self.assertEqual(self.runner.kills, [1])
        self.assertEnded()

    def test_stop_during_the_commit_checks_keeps_its_word(self):
        self.runner.text = payload(is_error=True)
        writer, run = self.begin()
        real = self.runner.output

        def output(handle):
            if writer._runs[run].outcome is None:
                writer.stop(run)
            return real(handle)
        self.runner.output = output
        self.refused("stopped", writer.collect, run)

    def test_sessions_are_counted_over_all_starts(self):
        writer = self.writer()
        for _ in range(PROFILE.budget_sessions):
            writer.verify_cwd(self.stage)
            writer.stop(writer.start("edit"))
        writer.verify_cwd(self.stage)
        self.refused("budget_sessions_exhausted", writer.start, "edit")
        self.assertEqual(len(self.runner.started), PROFILE.budget_sessions)

    def test_start_errors_are_typed(self):
        writer = self.writer()
        writer.verify_cwd(self.stage)
        self.refused("task_empty", writer.start, "")
        for changes in ({"model": 5}, {}):
            with self.subTest(changes), patch.object(self.runner, "start", side_effect=OSError("x")):
                self.refused("program_start_failed", self.begin, **changes)
        self.assertEqual(os.listdir(self.scratch), [])

    def test_unknown_run_is_refused(self):
        writer, _ = self.begin()
        for run in ("live-writer-9", "", None, 1, ["live-writer-1"]):
            for call in (writer.status, writer.stop, writer.collect):
                with self.subTest(repr(run), call=call.__name__):
                    self.refused("run_unknown", call, run)

    def test_bad_stage_is_refused(self):
        writer = self.writer()
        for stage in (None, self.stage.path, Stage(self.stage.target, str(self.stage.path), "b", "c")):
            with self.subTest(type(stage).__name__):
                self.refused("stage_invalid", writer.verify_cwd, stage)

    def test_stage_path_that_is_not_a_plain_drive_path_is_refused(self):
        path = str(self.stage.path)
        share = f"localhost\\{path[0]}$\\{path[3:]}"
        forms = ("\\\\?\\" + path, "\\\\" + share, "\\\\?\\UNC\\" + share,  # The three the review names.
                 "\\\\.\\" + path, "//?/" + path.replace("\\", "/"), "\\\\?\\GLOBALROOT\\DosDevices\\" + path,
                 "\\\\.\\UNC\\" + share, "\\??\\" + path, path[2:], "stages", "")
        for form in forms:
            for changes in ({"jarvis_repo": self.root}, {"home": self.stage.path}, {}):
                with self.subTest(form[:16], changes=list(changes)), \
                        patch.object(work_live_writer, "stage_directory", side_effect=AssertionError("opened")):
                    writer = self.writer(**changes)
                    self.refused("stage_not_drive_path", writer.verify_cwd, replace(self.stage, path=Path(form)))
                    self.refused("stage_not_verified", writer.start, "edit")
        writer = self.writer()
        writer.verify_cwd(replace(self.stage, path=Path(path[0].swapcase() + path[1:])))  # Case is not a form.
        self.assertEqual(self.runner.started, [])

    def test_stage_of_an_extended_manager_never_starts(self):
        root = Path("\\\\?\\" + str(self.jarvis / "stages"))
        stage = StageManager(root).create(self.repo, "run3", "s1")
        self.assertTrue(str(stage.path).startswith("\\\\?\\"))
        writer = self.writer(manager=StageManager(root))
        self.refused("stage_not_drive_path", writer.verify_cwd, stage)

    def test_plain_stage_that_holds_the_home_is_refused(self):
        writer = self.writer(home=self.stage.path)
        writer.verify_cwd(self.stage)
        self.refused("stage_contains_home", writer.start, "edit")
        self.assertEqual(self.runner.started, [])

    def test_stop_during_the_commit_is_refused_and_the_result_stays(self):
        writer, run = self.begin()
        real, seen = work_live_writer.commit_stage, []

        def stop():
            try:
                writer.stop(run)
                seen.append(None)
            except WorkerRefused as exc:
                seen.append(exc.code)

        def commit(*args):
            for late in (False, True):  # Before the tip moves and after it.
                thread = threading.Thread(target=stop)
                thread.start()
                thread.join()
                stop()  # And from the same thread, as a signal handler would.
                if not late:
                    done = real(*args)
            return done
        with patch.object(work_live_writer, "commit_stage", commit):
            result = writer.collect(run)
        self.assertEqual(seen, ["commit_started"] * 4)
        self.assertEqual(result.status, "completed")
        self.assertNotEqual(self.tip(), self.stage.base)
        writer.stop(run)  # With the result there, a stop changes nothing.
        self.assertIs(writer.collect(run), result)

    def test_stop_right_before_the_commit_wins(self):
        writer, run = self.begin()
        real = writer._blocked

        def blocked():
            word = real()
            writer.stop(run)
            return word
        with patch.object(writer, "_blocked", blocked):
            self.refused("stopped", writer.collect, run)
        self.assertEnded()

    def test_interrupted_commit_is_not_called_stopped(self):
        writer, run = self.begin()
        real = work_live_writer.commit_stage

        def commit(*args):
            real(*args)
            raise KeyboardInterrupt
        with patch.object(work_live_writer, "commit_stage", commit), self.assertRaises(KeyboardInterrupt):
            writer.collect(run)
        self.refused("commit_interrupted", writer.collect, run)
        self.assertEqual(len(self.commits), 1)

    def test_stage_with_an_open_run_takes_no_second_start(self):
        self.runner.polls = None
        writer, first = self.begin()
        for path in (self.stage.path, Path(str(self.stage.path).swapcase()), Path(str(self.stage.path) + ".")):
            with self.subTest(path.name):
                writer.verify_cwd(replace(self.stage, path=path))
                self.refused("stage_busy", writer.start, "again")
        self.runner.codes[1] = 0  # It has ended, but nothing has collected its edits.
        writer.verify_cwd(self.stage)
        self.refused("stage_busy", writer.start, "again")
        self.assertEqual(len(self.runner.started), 1)
        self.assertEqual(writer.collect(first).status, "completed")
        writer.verify_cwd(self.stage)
        writer.start("revise")
        self.assertEqual(len(self.runner.started), 2)

    def test_stage_with_a_program_that_did_not_end_stays_busy(self):
        self.runner.polls, self.runner.deaf_kills = None, 99
        writer, run = self.begin()
        self.refused("program_still_running", writer.stop, run)
        self.refused("stopped", writer.collect, run)  # An outcome alone does not free the stage.
        kills = list(self.runner.kills)
        writer.verify_cwd(self.stage)
        self.refused("stage_busy", writer.start, "again")
        self.assertEqual(self.runner.kills, kills)
        self.runner.poll_error = OSError("x")
        writer.verify_cwd(self.stage)
        self.refused("stage_busy", writer.start, "again")
        self.assertEqual(len(self.runner.started), 1)

    def test_other_stage_is_not_busy(self):
        self.runner.polls = None
        writer, _ = self.begin()
        writer.verify_cwd(self.manager.create(self.repo, "run1", "slice2"))
        writer.start("edit")
        self.assertEqual(len(self.runner.started), 2)

    def test_bad_options_are_refused(self):
        numbers = (0, -1, True, None, "1", math.nan, math.inf)
        cases = [("manager_invalid", "manager", (None, StageManager)),
                 ("runner_invalid", "runner", (None, object())),
                 ("environ_invalid", "environ", (None, [("PATH", "")])),
                 ("home_invalid", "home", (None, ".", self.root / "gone")),
                 ("time_limit_invalid", "time_limit_s", (*numbers, MAX_TIME_LIMIT_S + 1)),
                 ("poll_invalid", "poll_s", (*numbers, MAX_POLL_S + 1)),
                 ("renew_invalid", "renew_s", (*numbers, MAX_RENEW_S + 1))]
        cases += [("callback_invalid", name, (None, 1)) for name in ("stop_requested", "renew_lease", "clock", "sleep")]
        for code, name, values in cases:
            for value in values:
                with self.subTest(name, value=repr(value)[:40]):
                    self.refused(code, self.writer, **{name: value})
        for profile in (None, "coder", replace(PROFILE, budget_sessions=2.5)):
            with self.subTest(repr(profile)[:20]):
                self.refused("profile_invalid", self.writer, profile)

    def test_parent_profile_still_limits_the_writer(self):
        parent = replace(PROFILE, tools=frozenset({"Edit"}))
        with self.assertRaises(WorkerRefused) as caught:
            self.begin(parent=parent)
        self.assertTrue(caught.exception.code.startswith("parent_"), caught.exception.code)
        self.assertEqual(self.runner.started, [])


class LiveWriterTimeTests(_Case):
    def test_neg_no_session_starts_with_no_time_left(self):
        def broken():
            raise OSError("x")
        for name, left in (("none", lambda: 0.0), ("below", lambda: 59.9), ("nan", lambda: float("nan")),
                           ("bool", lambda: True), ("text", lambda: "900"), ("nothing", lambda: None),
                           ("broken", broken), ("too large", lambda: 10 ** 400)):
            with self.subTest(name):
                self.refused("no_time_left", self.begin, time_limit_s=1, time_left=left)
                self.assertEqual(self.runner.started, [])

    def test_neg_time_that_cannot_be_asked_is_refused(self):
        self.refused("callback_invalid", self.writer, time_left=900.0)

    def test_limit_is_the_smaller_of_its_own_and_the_time_left(self):
        for own, left, limit in ((600, 60, 60), (600, 90.5, 90.5), (30, 90, 30), (30, float("inf"), 30)):
            with self.subTest(own=own, left=left):
                self.runner = FakeRunner(polls=None)
                writer, run = self.begin(time_limit_s=own, time_left=lambda left=left: left)
                before = self.now
                self.assertEqual(writer.collect(run).status, "timeout")
                self.assertGreaterEqual(self.now - before, limit)
                self.assertLess(self.now - before, limit + 2)  # The injected clock: one poll more at most.


class LiveWriterThreadTests(_Case):
    @staticmethod
    def aside(call, *args):
        """``call`` in a thread of its own: its result, or the code of its refusal."""
        found = []

        def run():
            try:
                found.append(call(*args))
            except WorkerRefused as exc:
                found.append(str(exc))
        thread = threading.Thread(target=run)
        thread.start()
        thread.join()
        return found[0]

    def test_two_stages_keep_their_own_check(self):
        other = self.manager.create(self.repo, "run1", "slice2")
        writer = self.writer()

        def second():
            writer.verify_cwd(other)
            return writer.start("two")
        writer.verify_cwd(self.stage)
        two = self.aside(second)  # Between the check and the start of the first stage.
        one = writer.start("one")
        self.assertEqual([writer._runs[run].stage for run in (one, two)], [self.stage, other])

    def test_neg_a_check_is_good_for_its_own_thread_only(self):
        writer = self.writer()
        writer.verify_cwd(self.stage)
        self.assertIn("stage_not_verified", self.aside(writer.start, "task"))
        self.assertEqual(self.runner.started, [])
        writer.start("task")  # And the other thread did not use it up.


if __name__ == "__main__":
    unittest.main()
