"""Offline stage-commit tests: every repository lives beneath TEMP, every worker is a fake."""

import os
import re
import shutil
import stat
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from jarvis import stage_commit, stage_git
from jarvis.stage_commit import Committed, Refused, commit_stage
from jarvis.trusted_exec import TrustedExecutable, TrustedExecutableError
from jarvis.workers.base import Worker
from jarvis.write_stage import StageManager


class FakeWorker(Worker):
    def __init__(self, status="exited"):
        self.answer = status

    def start(self, task):
        raise AssertionError("not started here")

    def status(self, run_id):
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    def stop(self, run_id):
        raise AssertionError("not stopped here")

    def collect(self, run_id):
        raise AssertionError("not collected here")


class StageCommitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory(dir=os.environ["TEMP"])
        cls.addClassCleanup(tmp.cleanup)
        home = Path(tmp.name).resolve()
        manager = StageManager(home / "stages")
        cls.template = manager.create_repo(home / "project")
        for name, data in (("a.txt", b"one\n"), ("gone.txt", b"bye\n"), ("run.sh", b"#!/bin/sh\n"),
                           ("sub/keep.bin", bytes(range(256)))):
            (cls.template / name).parent.mkdir(exist_ok=True)
            (cls.template / name).write_bytes(data)
        manager._git(cls.template, "add", "-A")
        manager._git(cls.template, "update-index", "--chmod=+x", "run.sh")
        if os.name != "nt":
            (cls.template / "run.sh").chmod(0o755)
        manager._git(cls.template, "commit", "-q", "-m", "base")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=os.environ["TEMP"])
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        self.scratch = self.home / "scratch"
        self.scratch.mkdir()
        patcher = patch.object(tempfile, "tempdir", str(self.scratch))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.marker = self.home / "marker"
        self.manager = StageManager(self.home / "stages")
        self.repo = shutil.copytree(self.template, self.home / "project")
        self.stage = self.manager.create(self.repo, "run1", "slice1")

    def commit(self, stage=None, worker=None, run_id="r1", **kw):
        return commit_stage(self.manager, stage or self.stage, worker or FakeWorker(), run_id, **kw)

    def tip(self):
        return self.manager._claim(self.stage)

    def plain(self, repo, *args, check=True):
        """Ordinary Git without any pin: the firing control."""
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        return subprocess.run([self.manager.git.argv0(workspace=(repo,)), "-C", str(repo), *args],
                              env=env, capture_output=True, check=check).stdout

    def assertRefused(self, result, reason, text=""):
        """A typed refusal that left the stage tip on its base and no scratch files."""
        self.assertIsInstance(result, Refused, str(result)[:80])
        self.assertEqual(result.reason, reason, result.detail[:80])
        self.assertIn(text, result.detail)
        self.assertEqual(self.tip(), self.stage.base)
        self.assertEqual(os.listdir(self.scratch), [])

    def test_refuses_while_worker_runs(self):
        (self.stage.path / "a.txt").write_bytes(b"two\n")
        for status in ("running", "stopped", "", "EXITED", None, 0, KeyError("r1"), OSError("x")):
            with self.subTest(repr(status)):
                self.assertRefused(self.commit(worker=FakeWorker(status)), "worker")
        self.assertTrue(self.commit().changed)

    def test_refuses_status_that_only_equals_exited(self):
        class Odd(str):
            pass
        (self.stage.path / "a.txt").write_bytes(b"two\n")
        self.assertRefused(self.commit(worker=FakeWorker(Odd("exited"))), "worker", "no status")

    def test_refuses_bad_input(self):
        (self.stage.path / "a.txt").write_bytes(b"two\n")
        bad = [
            (None, self.stage, FakeWorker(), "r1", {}),
            (self.manager, None, FakeWorker(), "r1", {}),
            (self.manager, self.stage, object(), "r1", {}),
            (self.manager, self.stage, FakeWorker(), 7, {}),
        ]
        bad += [(self.manager, replace(self.stage, **{field: value}), FakeWorker(), "r1", {})
                for field, value in (("path", str(self.stage.path)), ("target", str(self.repo)),
                                     ("branch", b"jarvis/run1/slice1"), ("base", None), ("base", "HEAD"),
                                     ("base", self.stage.base + "\n"), ("base", self.stage.base[:39]))]
        bad += [(self.manager, self.stage, FakeWorker(), "r1", {"max_bytes": value})
                for value in (0, -1, True, 1e9, None)]
        for index, (manager, stage, worker, run_id, kw) in enumerate(bad):
            with self.subTest(index):
                self.assertRefused(commit_stage(manager, stage, worker, run_id, **kw), "input")

    def test_refuses_bad_timeout(self):
        (self.stage.path / "a.txt").write_bytes(b"two\n")
        good = self.manager.timeout
        for value in (10**1000, 10**400, 1e300, float("inf"), float("nan"), 3601, 0, -1, "30", None, True):
            with self.subTest(str(type(value)) + str(value)[:9] if type(value) is not int else value.bit_length()):
                self.manager.timeout = value
                result = self.commit()
                self.manager.timeout = good
                self.assertRefused(result, "input", "timeout")
        self.manager.timeout = 3600
        self.assertTrue(self.commit().changed)

    def test_refuses_stage_of_another_identity(self):
        (self.stage.path / "a.txt").write_bytes(b"two\n")
        # A full copy outside the stage root has the right branch, base and edits.
        copy = shutil.copytree(self.stage.path, self.home / "copy")
        for change in ({"path": copy}, {"branch": "jarvis/run1/other"}, {"branch": "main"}, {"branch": "jarvis/\0/x"},
                       {"path": self.repo}, {"path": self.home / "\0"}):
            with self.subTest(str(change)[:60]):
                self.assertRefused(self.commit(replace(self.stage, **change)), "stage")

    def test_refuses_link_in_stage(self):
        outside = self.home / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_bytes(b"secret\n")
        link = self.stage.path / "sub" / "link"
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(outside), str(link))
        else:
            link.symlink_to(outside, target_is_directory=True)
        self.assertRefused(self.commit(), "link", "symbolic link or junction")
        os.unlink(link)
        os.link(outside / "secret.txt", link)
        self.assertRefused(self.commit(), "link", "hard-linked file")

    def test_refuses_special_file(self):
        target = self.stage.path / "a.txt"
        real = os.lstat

        def lstat(path, **kw):
            info = real(path, **kw)
            if Path(path) != target:
                return info
            return SimpleNamespace(st_mode=stat.S_IFIFO | 0o644, st_nlink=1, st_size=0)
        with patch.object(os, "lstat", lstat):
            self.assertRefused(self.commit(), "link", "not a regular file")

    def test_refuses_nested_git(self):
        for name in ("sub/.git", "sub/.GIT"):
            with self.subTest(name):
                nested = self.stage.path / name
                nested.write_bytes(b"gitdir: elsewhere\n")
                self.assertRefused(self.commit(), "nested_git")
                nested.unlink()

    def test_refuses_oversize_stage(self):
        (self.stage.path / "big.bin").write_bytes(b"x" * 50_000)
        self.assertRefused(self.commit(max_bytes=50_000), "too_large")
        (self.stage.path / "big.bin").unlink()
        for index in range(60):
            (self.stage.path / f"empty{index}").touch()
        self.assertRefused(self.commit(max_bytes=50_000), "too_large")

    def plant(self):
        """What a worker could write into the stage's .git to run a command; each writes the marker."""
        write = f"echo x >> '{self.marker.as_posix()}'"
        hooks = self.home / "hooks"
        for directory in (hooks, self.stage.path / ".git" / "hooks"):
            directory.mkdir(exist_ok=True)
            for hook in ("reference-transaction", "pre-commit", "post-commit", "post-index-change",
                         "commit-msg", "fsmonitor-watchman"):
                (directory / hook).write_bytes(f"#!/bin/sh\n{write}\n".encode())
                (directory / hook).chmod(0o755)
        return write, hooks

    def test_stage_hook_never_runs(self):
        write, hooks = self.plant()
        for key, value in (("core.hooksPath", hooks.as_posix()), ("hook.evil.command", write),
                           ("hook.evil.event", "reference-transaction"),
                           ("core.fsmonitor", (hooks / "fsmonitor-watchman").as_posix())):
            self.plain(self.stage.path, "config", key, value)
        (self.stage.path / "a.txt").write_bytes(b"two\n")
        self.marker.unlink(missing_ok=True)
        result = self.commit()
        self.assertTrue(result.changed)
        self.assertFalse(self.marker.exists())
        # Control: the same ref update by ordinary Git does run a planted hook.
        self.plain(self.stage.path, "update-ref", "refs/heads/control", result.commit)
        self.assertTrue(self.marker.exists())

    def test_stage_filter_and_config_ignored(self):
        write, _ = self.plant()
        for key, value in (("filter.x.clean", write), ("filter.x.process", write), ("filter.x.required", "true"),
                           ("diff.external", write), ("diff.x.textconv", write), ("gpg.program", write),
                           ("commit.gpgSign", "true"), ("user.name", "Mallory"), ("core.autocrlf", "true"),
                           ("core.worktree", self.home.as_posix()), ("core.bare", "false")):
            self.plain(self.stage.path, "config", key, value)
        (self.stage.path / ".git" / "info").mkdir(exist_ok=True)
        (self.stage.path / ".git" / "info" / "attributes").write_bytes(b"* filter=x diff=x\n")
        (self.stage.path / ".git" / "info" / "exclude").write_bytes(b"*\n")
        (self.stage.path / ".gitattributes").write_bytes(b"* filter=x diff=x\n")
        (self.stage.path / "a.txt").write_bytes(b"two\r\n")
        (self.stage.path / "new.txt").write_bytes(b"new\n")
        result = self.commit()
        self.assertIsInstance(result, Committed, str(result)[:80])
        self.assertFalse(self.marker.exists())

        def show(spec):
            return stage_git.run(self.stage.path, "cat-file", "-p", f"{result.commit}{spec}")
        self.assertEqual(show(":a.txt"), b"two\r\n")
        self.assertEqual(show(":new.txt"), b"new\n")
        self.assertIn(b"author JARVIS <jarvis@localhost>", show(""))
        self.assertNotIn(b"gpgsig", show(""))
        # Control: ordinary Git does run the planted filter on the same file (and fails on its answer).
        self.plain(self.stage.path, f"--work-tree={self.stage.path}", "hash-object", "--path=a.txt",
                   str(self.stage.path / "a.txt"), check=False)
        self.assertTrue(self.marker.exists())

    def rebase(self, run_id, files):
        """A new stage on a base that also has ``files``."""
        for name, data in files.items():
            (self.repo / name).write_bytes(data)
        self.manager._git(self.repo, "add", "-A")
        self.manager._git(self.repo, "commit", "-q", "-m", run_id)
        self.stage = self.manager.create(self.repo, run_id, "slice1")

    def blob(self, commit, name):
        return stage_git.run(self.stage.path, "cat-file", "-p", f"{commit}:{name}")

    def test_only_line_ends_follow_the_attributes(self):
        for index, (name, rule) in enumerate(((".gitattributes", b"* text\n"), (".gitattributes", b"* text=auto\n"),
                                              ("sub/.gitattributes", b"new.txt text eol=lf\n"))):
            with self.subTest(rule):
                self.stage = self.manager.create(self.repo, "run-text", f"slice{index}")
                (self.stage.path / name).write_bytes(rule)
                (self.stage.path / "sub" / "new.txt").write_bytes(b"new\r\nline\r\n")
                result = self.commit()
                self.assertIsInstance(result, Committed, str(result)[:80])
                self.assertEqual(self.blob(result.commit, "sub/new.txt"), b"new\nline\n")

    def test_line_ends_alone_are_no_change(self):
        self.rebase("run-lf", {".gitattributes": b"a.txt text eol=lf\n"})
        (self.stage.path / "a.txt").write_bytes(b"one\r\n")
        self.assertEqual(self.commit(), Committed(self.stage.base, False))
        # The checkout itself writes CRLF here; nobody edited anything.
        self.rebase("run-crlf", {".gitattributes": b"a.txt text eol=crlf\n"})
        self.assertEqual((self.stage.path / "a.txt").read_bytes(), b"one\r\n")
        self.assertEqual(self.commit(), Committed(self.stage.base, False))

    def test_ident_and_encoding_do_not_change_the_content(self):
        ident, wide = b"$Id: hidden payload $\n", "hidden \u011f\n".encode("utf-16")
        rule = b"[attr]odd ident\na.txt odd\nw.txt text working-tree-encoding=UTF-16\n"
        for where in ("worker", "base"):
            with self.subTest(where):
                if where == "base":
                    self.rebase("run-base", {".gitattributes": rule})
                (self.stage.path / ".gitattributes").write_bytes(rule)
                (self.stage.path / "a.txt").write_bytes(ident)
                (self.stage.path / "w.txt").write_bytes(wide)
                result = self.commit()
                self.assertIsInstance(result, Committed, str(result)[:80])
                self.assertEqual(self.blob(result.commit, "a.txt"), ident)
                self.assertEqual(self.blob(result.commit, "w.txt"), wide)

    def test_filter_never_runs_even_when_configured(self):
        write, _ = self.plant()
        real = StageManager._git

        def configured(manager, cwd, *args, **kw):
            return real(manager, cwd, *(("-c", f"filter.x.clean={write}") if "add" in args else ()), *args, **kw)
        (self.stage.path / ".gitattributes").write_bytes(b"* filter=x\n")
        (self.stage.path / "a.txt").write_bytes(b"two\n")
        with patch.object(StageManager, "_git", configured):
            result = self.commit()
        self.assertFalse(self.marker.exists())
        self.assertIsInstance(result, Committed, str(result)[:80])
        self.assertEqual(self.blob(result.commit, "a.txt"), b"two\n")

    def test_refuses_content_that_git_changed(self):
        target = self.stage.path / "a.txt"
        real = StageManager._git
        for stored, left in ((b"other\n", b"two\n"), (b"one\n", b"two\n"), (b"two\n", b"one\n"),
                             (b"two\r\n", b"two\n"), (b"two", b"two\r"), (b"a\nb\r\n", b"a\r\nb\r\n")):
            def swap(manager, cwd, *args, **kw):
                target.write_bytes(stored if "add" in args else left)
                try:
                    return real(manager, cwd, *args, **kw)
                finally:
                    target.write_bytes(left)
            with self.subTest(stored=stored, left=left), patch.object(StageManager, "_git", swap):
                self.assertRefused(self.commit(), "stage", "git changed the content of a file")

    def test_refuses_changed_git_dir(self):
        git_dir = self.stage.path / ".git"
        config = (git_dir / "config").read_bytes()
        info = git_dir / "objects" / "info"
        info.mkdir(exist_ok=True)
        head = (git_dir / "HEAD").read_bytes()
        outside = (self.home / "elsewhere").as_posix().encode()
        # No file of the working tree changed: the .git alone must be enough.
        for path, data, undo in (
            (git_dir / "commondir", outside, None), (info / "alternates", outside, None),
            (info / "http-alternates", outside, None),
            (git_dir / "config", config + b"[include]\n\tpath = " + outside + b"\n", config),
            (git_dir / "HEAD", b"ref: refs/heads/main\n", head),
        ):
            with self.subTest(path.name):
                path.write_bytes(data)
                self.assertRefused(self.commit(), "stage")
                path.unlink() if undo is None else path.write_bytes(undo)
        self.assertEqual(self.commit(), Committed(self.stage.base, False))

    def test_refuses_changed_run_repository(self):
        (self.stage.path / "a.txt").write_bytes(b"two\n")
        trusted = self.home / "stages-repos" / "run1" / ".git"
        (trusted / "commondir").write_bytes(b"elsewhere\n")
        self.assertRefused(self.commit(), "stage")

    def test_nothing_changed_makes_no_commit(self):
        before = sorted(path.name for path in (self.stage.path / ".git" / "objects").rglob("*"))
        (self.stage.path / "a.txt").write_bytes(b"one\n")
        self.assertEqual(self.commit(), Committed(self.stage.base, False))
        self.assertEqual(self.tip(), self.stage.base)
        self.assertEqual(sorted(path.name for path in (self.stage.path / ".git" / "objects").rglob("*")), before)
        self.assertEqual(self.manager.diff(self.stage), b"")

    def test_mode_change_refused(self):
        script = self.stage.path / "run.sh"
        script.write_bytes(b"#!/bin/sh\necho\n")
        script.chmod(0o644)
        # Windows files carry no executable bit; asking Git to look shows 755 -> 644 there too.
        with patch.object(stage_commit, "_FILE_MODE", "true"):
            self.assertRefused(self.commit(), "mode", "run.sh")

    def test_unexpected_mode_refused(self):
        # A symbolic link of the base, checked out as a plain file and then deleted.
        blob = self.manager._git(self.repo, "hash-object", "-w", "--stdin", input=b"a.txt").decode().strip()
        self.manager._git(self.repo, "config", "core.symlinks", "false")
        self.manager._git(self.repo, "update-index", "--add", "--cacheinfo", f"120000,{blob},ln")
        self.manager._git(self.repo, "commit", "-q", "-m", "link")
        self.manager._git(self.repo, "checkout-index", "-f", "ln")
        self.stage = self.manager.create(self.repo, "run2", "slice1")
        os.unlink(self.stage.path / "ln")
        self.assertRefused(self.commit(), "mode", "ln")

    def test_new_unexpected_mode_refused(self):
        # A repository that appears only after the files were looked at would become a gitlink.
        shutil.copytree(self.template, self.stage.path / "nested")
        with patch.object(stage_commit, "_files_refusal", return_value=None):
            self.assertRefused(self.commit(), "mode", "nested")

    def test_refuses_moved_tip(self):
        tree = self.manager._git(self.stage.path, "rev-parse", "HEAD^{tree}").decode().strip()
        own = self.manager._git(self.stage.path, "commit-tree", tree, "-p", self.stage.base,
                                input=b"worker\n").decode().strip()
        self.manager._git(self.stage.path, "update-ref", "HEAD", own)
        for data in (b"one\n", b"two\n"):
            (self.stage.path / "a.txt").write_bytes(data)
            self.assertEqual(self.commit(), Refused("tip_moved"))
            self.assertEqual(self.tip(), own)

    def test_refuses_tip_that_moves_before_the_ref_update(self):
        (self.stage.path / "a.txt").write_bytes(b"two\n")
        tree = self.manager._git(self.stage.path, "rev-parse", "HEAD^{tree}").decode().strip()
        own = self.manager._git(self.stage.path, "commit-tree", tree, "-p", self.stage.base,
                                input=b"worker\n").decode().strip()
        real = stage_git.run

        def move(repo, *args, **kw):
            if args[0] == "update-ref":
                self.manager._git(self.stage.path, "update-ref", "HEAD", own)
            return real(repo, *args, **kw)
        with patch.object(stage_git, "run", move):
            result = self.commit()
        self.assertIsInstance(result, Refused, str(result)[:80])
        self.assertEqual(result.reason, "stage")
        self.assertIn("update-ref", result.detail)
        self.assertEqual(self.tip(), own)

    def test_refuses_replaced_git(self):
        (self.stage.path / "a.txt").write_bytes(b"two\n")
        error = TrustedExecutableError("the tool changed identity after it was accepted")
        # stage_git finds its own git and types this error itself; the manager's stored one raises it.
        with (patch.object(stage_git, "run", return_value=b""),
              patch.object(TrustedExecutable, "argv0", side_effect=error)):
            self.assertRefused(self.commit(), "stage", "changed identity")

    def test_file_below_too_long_folder_is_committed(self):
        def long(path):  # The prefix lets Python make these paths on any Windows setting.
            return Path("\\\\?\\" + str(path)) if os.name == "nt" else path
        name = "/".join(["d" * 60] * 5)
        for edit in (None, b"two\n"):  # Alone, and beside an ordinary edit.
            with self.subTest(edit):
                self.stage = self.manager.create(self.repo, "run-long", f"slice{edit is None}")
                folder = long(self.stage.path / name)
                folder.mkdir(parents=True)
                self.addCleanup(shutil.rmtree, long(self.stage.path / ("d" * 60)))
                (folder / "deep.txt").write_bytes(b"deep\n")
                if edit:
                    (self.stage.path / "a.txt").write_bytes(edit)
                try:
                    os.lstat(self.stage.path / name / "deep.txt")
                except OSError:  # Python itself cannot walk it: a refusal, never a silent loss.
                    self.assertRefused(self.commit(), "stage")
                    continue
                result = self.commit()
                self.assertIsInstance(result, Committed, str(result)[:80])
                self.assertTrue(result.changed)
                diff = self.manager.diff(self.stage)
                self.assertIn(b"+deep\n", diff)
                self.assertEqual(diff.count(b"diff --git "), 2 if edit else 1)

    def test_refuses_file_that_git_leaves_out(self):
        new = self.stage.path / "sub" / "new.txt"
        new.write_bytes(b"new\n")
        real = StageManager._git

        def leave_out(manager, cwd, *args, **kw):
            if "add" not in args:
                return real(manager, cwd, *args, **kw)
            aside = new.replace(self.home / "aside")
            try:
                return real(manager, cwd, *args, **kw)
            finally:
                aside.replace(new)
        for data in (b"one\n", b"two\n"):  # Alone it looked like no change, beside an edit like a whole commit.
            with self.subTest(data):
                (self.stage.path / "a.txt").write_bytes(data)
                with patch.object(StageManager, "_git", leave_out):
                    self.assertRefused(self.commit(), "stage", "git changed the content of a file")
        self.assertTrue(self.commit().changed)

    def test_retry_after_crash_gives_the_same_commit(self):
        # An old base: a commit that took its time from a clock could not carry this one.
        body = re.sub(rb"> \d+ ", b"> 1000000000 ", self.manager._git(self.repo, "cat-file", "commit", "HEAD"))
        old = self.manager._git(self.repo, "hash-object", "-t", "commit", "-w", "--stdin", input=body)
        self.manager._git(self.repo, "update-ref", "HEAD", old.decode().strip())
        self.stage = self.manager.create(self.repo, "run-old", "slice1")
        (self.stage.path / "a.txt").write_bytes(b"two\n")
        real = stage_git.run
        tried = []

        def crash(repo, *args, **kw):
            if args[0] == "update-ref":
                tried.append(args[2])
                raise OSError("crash")
            return real(repo, *args, **kw)
        with patch.object(stage_git, "run", crash):
            self.assertRefused(self.commit(), "stage", "crash")
        first = self.commit()
        self.assertEqual(first, Committed(tried[0], True))
        self.assertEqual(stage_git.run(self.stage.path, "cat-file", "commit", first.commit).count(b"> 1000000000 "), 2)
        self.assertEqual(self.commit(), first)
        self.assertEqual(self.tip(), first.commit)

    def test_new_changed_and_deleted_file_reach_stage_diff(self):
        path = self.stage.path
        (path / "a.txt").write_bytes(b"two\n")
        (path / "gone.txt").unlink()
        (path / "new folder").mkdir()
        (path / "new folder" / "ğ.txt").write_bytes(b"new\n")
        (path / ".gitignore").write_bytes(b"*\n")  # Must not hide anything.
        (path / "hidden.txt").write_bytes(b"seen\n")
        self.assertEqual(self.manager.diff(self.stage), b"")
        result = self.commit()
        self.assertEqual(result, Committed(self.tip(), True))
        parents = stage_git.run(path, "rev-list", "--parents", "--max-count=1", result.commit).decode().split()
        self.assertEqual(parents, [result.commit, self.stage.base])
        diff = self.manager.diff(self.stage)
        for text in (b"-one\n+two\n", b"deleted file mode 100644", b"-bye\n", b"+new\n", b"+seen\n"):
            self.assertIn(text, diff)
        self.assertEqual(diff.count(b"diff --git "), 5)
        self.assertNotIn(b"run.sh", diff)
        self.assertEqual(os.listdir(self.scratch), [])


if __name__ == "__main__":
    unittest.main()
