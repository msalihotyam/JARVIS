"""CMDRUN2: run_spec.execute on the silent path; spawn is always faked, temp dirs only."""

import _winapi
import hashlib
import inspect
import json
import os
import tempfile
import threading
import unittest
from unittest import mock

from jarvis import card_grant, cmd_run, run_spec, typed_ops
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_PATH_PARTS, HOSTILE_TEXT, each
from tests.test_cmd_run import FakeChild, FakeSpawn

R = run_spec


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = os.path.realpath(tmp.name)  # TEMP may be an 8.3 short name
        self.wd = os.path.join(self.root, "trial")
        bin_dir = os.path.join(self.root, "bin")
        os.makedirs(self.wd)
        os.makedirs(bin_dir)
        self.py, self.git, self.note = (os.path.join(bin_dir, n) for n in ("python.exe", "git.exe", "notepad.exe"))
        for exe in (self.py, self.git, self.note):
            open(exe, "wb").close()
        self.trusted = {"python": self.py, "git": self.git, "apps": {"notepad": self.note}}

    def run_fake(self, request, child=None, error=None, workdir=..., trusted=..., **kw):
        spawn = FakeSpawn(child, error)
        result = R.execute(request, self.wd if workdir is ... else workdir,
                           self.trusted if trusted is ... else trusted, spawn=spawn, clock=lambda: 0.0, **kw)
        self.assertIs(type(result), R.Result)
        return result, spawn

    def assert_no_spawn(self, result, spawn, status, reason):
        self.assertEqual((result.status, result.reason), (status, reason))
        self.assertEqual(spawn.calls, [])


class RefuseAndCardTests(Base):
    def test_refuse_kind_never_spawns(self):
        result, spawn = self.run_fake(typed_ops.RunScript("notes.txt"))
        self.assert_no_spawn(result, spawn, R.REFUSED, "not_py")

    def test_card_kind_without_grant_is_card_required_no_spawn(self):
        result, spawn = self.run_fake(typed_ops.RunScript("job.py"))
        self.assert_no_spawn(result, spawn, R.CARD_REQUIRED, "script_record")

    def test_card_kind_with_grant_is_still_card_required_no_spawn(self):
        result, spawn = self.run_fake(typed_ops.RunScript("job.py"), grant=object())
        self.assert_no_spawn(result, spawn, R.CARD_REQUIRED, "use_run_card")  # only run_card consumes a grant

    def test_silent_op_with_grant_is_refused_no_spawn(self):
        result, spawn = self.run_fake(typed_ops.GitStatus(), grant="anything")
        self.assert_no_spawn(result, spawn, R.REFUSED, "grant_not_needed")

    def test_runspec_passed_directly_is_refused(self):
        spec = typed_ops.RunSpec(self.py, (self.py, "-c", "print(1)"), self.wd)
        result, spawn = self.run_fake(spec)
        self.assert_no_spawn(result, spawn, R.REFUSED, "not_a_request")
        result, spawn = self.run_fake(typed_ops.Refused("x", typed_ops.CARD))
        self.assert_no_spawn(result, spawn, R.REFUSED, "not_a_request")

    def test_unknown_request_type_is_refused(self):
        for request in (None, "git status", ["git", "status"], object()):
            result, spawn = self.run_fake(request)
            self.assert_no_spawn(result, spawn, R.REFUSED, "unknown_op")


class ResolveTests(Base):
    def junction(self, name, target):
        os.makedirs(target, exist_ok=True)
        link = os.path.join(self.root, name)
        _winapi.CreateJunction(target, link)
        self.addCleanup(os.rmdir, link)  # removes the junction only, never the target
        return link

    def test_resolved_exe_not_the_trusted_value_is_refused(self):
        link = self.junction("binlink", os.path.join(self.root, "elsewhere"))
        trusted = dict(self.trusted, python=os.path.join(link, "python.exe"))
        result, spawn = self.run_fake(typed_ops.ListDir(), trusted=trusted)
        self.assert_no_spawn(result, spawn, R.REFUSED, "exe_mismatch")

    def test_cwd_outside_workdir_after_resolve_is_refused(self):
        link = self.junction("wdlink", os.path.join(self.root, "outside"))
        result, spawn = self.run_fake(typed_ops.GitStatus(), workdir=link)
        self.assert_no_spawn(result, spawn, R.REFUSED, "cwd_outside_workdir")

    def test_realpath_mismatch_is_refused_even_without_links(self):
        real = os.path.realpath

        def moved(p):
            return os.path.join(self.root, "moved", "python.exe") if p.endswith("python.exe") else real(p)
        with mock.patch("jarvis.run_spec.os.path.realpath", side_effect=moved):
            result, spawn = self.run_fake(typed_ops.ListDir())
        self.assert_no_spawn(result, spawn, R.REFUSED, "exe_mismatch")

    def test_exe_compare_is_case_insensitive_and_argv_is_a_list(self):
        trusted = dict(self.trusted, git=self.git.upper())
        result, spawn = self.run_fake(typed_ops.GitStatus(), trusted=trusted)
        self.assertEqual(result.status, R.DONE)
        (argv, cwd), = spawn.calls
        self.assertIs(type(argv), list)
        self.assertEqual(os.path.normcase(argv[0]), os.path.normcase(self.git))
        self.assertEqual(os.path.normcase(cwd), os.path.normcase(self.wd))

    def test_default_spawn_is_the_cmd_run_job_object_spawn(self):
        self.assertIs(inspect.signature(R.execute).parameters["spawn"].default, cmd_run.spawn_owned)


class LinkEscapeTests(Base):
    """CMDRUN2RFIX: request paths are resolved (junctions, links) and re-checked before spawn."""

    def setUp(self):
        super().setUp()
        self.secret = os.path.join(self.root, "secret")
        os.makedirs(self.secret)
        open(os.path.join(self.secret, "token.txt"), "w").close()
        self.link("lnk", self.secret)

    def link(self, name, target):
        os.makedirs(target, exist_ok=True)
        link = os.path.join(self.wd, name)
        os.makedirs(os.path.dirname(link), exist_ok=True)
        _winapi.CreateJunction(target, link)
        self.addCleanup(os.rmdir, link)  # removes the junction only, never the target

    def refused(self, request, reason):
        result, spawn = self.run_fake(request)
        self.assert_no_spawn(result, spawn, R.REFUSED, reason)

    def test_every_path_op_through_a_link_out_is_refused_no_spawn(self):
        record = typed_ops.ScriptRecord(os.path.join(self.wd, "lnk", "job.py"), True)
        variants = {
            "read": typed_ops.ReadFile("lnk\\token.txt"), "write_new_file": typed_ops.WriteFile("lnk\\new.txt", "x"),
            "list": typed_ops.ListDir("lnk"), "search": typed_ops.SearchText("lnk\\token.txt", "t"),
            "copy_src": typed_ops.CopyFile("lnk\\token.txt", "copy.txt"),
            "copy_dst": typed_ops.CopyFile("a.txt", "lnk\\new.txt"),
            "git_log": typed_ops.GitLog(path="lnk"), "git_diff": typed_ops.GitDiff(path="lnk\\token.txt"),
            "git_show": typed_ops.GitShow(path="lnk\\token.txt"), "run_script": typed_ops.RunScript("lnk\\job.py", record),
            "absolute": typed_ops.ReadFile(os.path.join(self.wd, "lnk", "token.txt")),
            "case": typed_ops.ReadFile("LNK\\TOKEN.TXT"), "slash": typed_ops.ReadFile("lnk/token.txt"),
        }
        for name, request in variants.items():
            with self.subTest(name):
                self.refused(request, "link_escape")

    def test_nested_link_out_is_refused(self):
        self.link("a\\b\\deep", self.secret)
        self.refused(typed_ops.ReadFile("a\\b\\deep\\token.txt"), "link_escape")

    def test_link_onto_a_protected_name_inside_is_refused(self):
        self.assertIs(type(typed_ops.build(typed_ops.ReadFile(".ssh\\id"), self.wd, self.trusted)), typed_ops.Refused)
        self.link("keys", os.path.join(self.wd, ".ssh"))
        self.refused(typed_ops.ReadFile("keys\\id"), "resolved:protected")

    def test_write_into_dot_git_through_a_link_is_refused(self):
        self.link("hk", os.path.join(self.wd, ".git", "hooks"))
        self.refused(typed_ops.WriteFile("hk\\pre-commit", "x"), "resolved:write_target")

    def test_dot_git_link_out_refuses_git_ops(self):
        self.link(".git", os.path.join(self.root, "other", ".git"))
        self.refused(typed_ops.GitStatus(), "link_escape")

    def test_git_refuses_a_link_anywhere_in_the_tree_it_walks(self):
        os.makedirs(os.path.join(self.wd, "docs"))
        result, spawn = self.run_fake(typed_ops.GitDiff(path="docs"))  # control: nothing linked below docs
        self.assertEqual(result.status, R.DONE)
        self.link("src\\inner", self.secret)  # below the requested folder, not on its path
        self.refused(typed_ops.GitDiff(path="src"), "link_escape")
        self.refused(typed_ops.GitStatus(), "link_escape")  # "" walks the whole work folder (lnk)
        self.link(".git\\objects", os.path.join(self.root, "other", "objects"))  # a real .git, linked inside
        self.refused(typed_ops.GitLog(path="docs"), "link_escape")

    def test_link_below_fails_closed_on_an_unreadable_folder(self):
        os.makedirs(os.path.join(self.wd, "docs"))
        with mock.patch("jarvis.run_spec.os.scandir", side_effect=PermissionError):
            self.refused(typed_ops.GitDiff(path="docs"), "link_escape")

    def stat_fault(self, name, error):
        """os.stat raises ``error`` for wd\\name only."""
        real, target = os.stat, os.path.normcase(os.path.join(self.wd, name))

        def fake(p, *args, **kw):
            if isinstance(p, str) and os.path.normcase(p) == target:
                raise error
            return real(p, *args, **kw)
        return mock.patch("jarvis.run_spec.os.stat", side_effect=fake)

    def test_folder_that_cannot_be_inspected_counts_as_a_link(self):
        os.makedirs(os.path.join(self.wd, ".git"))
        os.makedirs(os.path.join(self.wd, "docs"))
        open(os.path.join(self.wd, "f.txt"), "w").close()
        self.assertEqual(self.run_fake(typed_ops.GitDiff(path="f.txt"))[0].status, R.DONE)  # control: no fault
        for name, request in ((".git", typed_ops.GitDiff(path="f.txt")), ("docs", typed_ops.GitDiff(path="docs"))):
            for error in (PermissionError(13, "denied"), OSError(22, "I/O"), ValueError("bad path")):
                with self.subTest(name=name, error=error), self.stat_fault(name, error):
                    self.refused(request, "link_escape")

    def test_nothing_below_a_missing_path_or_a_plain_file(self):
        file = os.path.join(self.wd, "f.txt")
        open(file, "w").close()
        self.assertIs(R._link_below(file), False)
        self.assertIs(R._link_below(os.path.join(self.wd, "missing")), False)
        os.makedirs(os.path.join(self.wd, "docs"))
        for error in (FileNotFoundError(2, "gone"), NotADirectoryError(20, "file above")):
            with self.subTest(error=error), self.stat_fault("docs", error):
                self.assertIs(R._link_below(os.path.join(self.wd, "docs")), False)

    def test_folder_on_the_way_that_cannot_be_opened_counts_as_a_link(self):
        inner = os.path.join(self.wd, "docs", "inner")
        os.makedirs(inner)
        real = os.scandir
        for error in (PermissionError(13, "denied"), ValueError("bad path")):
            def fake(p, error=error):
                if os.path.normcase(p) == os.path.normcase(inner):
                    raise error
                return real(p)
            with self.subTest(error=error), mock.patch("jarvis.run_spec.os.scandir", side_effect=fake):
                self.assertIs(R._link_below(os.path.join(self.wd, "docs")), True)

    def test_missing_is_junction_fails_closed(self):
        class Entry:  # a plain file as os.DirEntry shows it on Python 3.11
            name, path = "a.txt", os.path.join(self.wd, "docs", "a.txt")

            def is_symlink(self):
                return False

            def is_dir(self, follow_symlinks=True):
                return False

        class NewEntry(Entry):
            def is_junction(self):
                return False

        os.makedirs(os.path.join(self.wd, "docs"))
        for entry, link in ((NewEntry(), False), (Entry(), True)):
            listing = mock.MagicMock()
            listing.__enter__.return_value = [entry]
            with self.subTest(link=link), mock.patch("jarvis.run_spec.os.scandir", return_value=listing):
                self.assertIs(R._link_below(os.path.join(self.wd, "docs")), link)
                if link:
                    self.refused(typed_ops.GitDiff(path="docs"), "link_escape")

    def test_script_through_a_link_is_refused_not_a_card(self):
        self.link("s2", os.path.join(self.wd, "scripts"))
        record = typed_ops.ScriptRecord(os.path.join(self.wd, "s2", "job.py"), True)
        self.refused(typed_ops.RunScript("s2\\job.py", record), "resolved:script_record")

    def test_file_dangling_or_foreign_link_targets_are_refused(self):
        real = os.path.realpath
        planted = os.path.normcase(os.path.join(self.wd, "out.txt"))
        for elsewhere in (os.path.join(self.secret, "x.txt"), "D:\\x.txt", "\\\\?\\" + os.path.join(self.wd, "out.txt")):
            def fake(p, elsewhere=elsewhere):
                return elsewhere if os.path.normcase(p) == planted else real(p)
            with self.subTest(elsewhere), mock.patch("jarvis.run_spec.os.path.realpath", side_effect=fake):
                self.refused(typed_ops.WriteFile("out.txt", "x"), "link_escape")

    def test_link_inside_the_folder_runs_with_the_real_path(self):
        self.link("alias", os.path.join(self.wd, "docs"))
        for request, real in ((typed_ops.ReadFile("alias\\a.txt"), os.path.join(self.wd, "docs", "a.txt")),
                              (typed_ops.ReadFile("a.txt"), os.path.join(self.wd, "a.txt")),
                              (typed_ops.ListDir("alias"), os.path.join(self.wd, "docs"))):
            with self.subTest(request):
                result, spawn = self.run_fake(request)
                self.assertEqual(result.status, R.DONE)
                (argv, _), = spawn.calls
                self.assertEqual(os.path.normcase(argv[4]), os.path.normcase(real))

    def test_link_back_to_the_folder_lists_it_but_is_no_file(self):
        self.link("up", self.wd)
        result, spawn = self.run_fake(typed_ops.ListDir("up"))
        self.assertEqual(result.status, R.DONE)
        self.assertEqual(os.path.normcase(spawn.calls[0][0][4]), os.path.normcase(self.wd))
        self.refused(typed_ops.ReadFile("up"), "resolved:field:path")


class ConfigTests(Base):
    def test_hostile_workdir_is_refused_without_spawn(self):
        def check(v):
            result, spawn = self.run_fake(typed_ops.GitStatus(), workdir=v)
            self.assertEqual((result.status, spawn.calls), (R.REFUSED, []))
        hostile = (v for v in HOSTILE_PATH_PARTS if v != "C:\\x")  # C:\x is a valid absolute folder
        each(self, (*hostile, *HOSTILE_TEXT, "", None, 5, b"C:\\x", self.wd + "\x00"), check)

    def test_missing_or_ill_typed_trusted_table_is_refused(self):
        def check(v):
            result, spawn = self.run_fake(typed_ops.GitStatus(), trusted=v)
            self.assertEqual((result.status, spawn.calls), (R.REFUSED, []))
        bad = ({}, [], "C:\\py.exe", 1, {"python": self.py, "git": None},
               {"git": self.git, "apps": ["notepad"]}, {"git": self.git, "apps": {"n": 3}},
               *({"git": v} for v in (*HOSTILE_PATH_PARTS, *HOSTILE_TEXT)))
        each(self, (None, *bad), check)

    def test_missing_key_is_refused(self):
        result, spawn = self.run_fake(typed_ops.GitStatus(), trusted={"python": self.py})
        self.assert_no_spawn(result, spawn, R.REFUSED, "untrusted_exe:git")

    def test_hostile_limits_never_raise_and_refusals_never_spawn(self):
        def check(v):
            for kw in ({"timeout_s": v}, {"out_cap": v}):
                result, spawn = self.run_fake(typed_ops.GitStatus(), **kw)
                self.assertIn(result.status, (R.REFUSED, R.DONE))
                self.assertEqual(len(spawn.calls), 0 if result.status == R.REFUSED else 1)
        each(self, HOSTILE_NUMBERS, check)

    def test_hostile_request_fields_never_raise(self):
        def check(v):
            for request in (typed_ops.ListDir(v), typed_ops.ReadFile(v), typed_ops.LaunchApp(v)):
                result, spawn = self.run_fake(request)
                if result.status != R.DONE:
                    self.assertEqual(spawn.calls, [])
        each(self, (*HOSTILE_PATH_PARTS, *HOSTILE_TEXT, None, 7), check)


class OutcomeTests(Base):
    def test_exit_known_is_done(self):
        result, spawn = self.run_fake(typed_ops.GitStatus(), FakeChild(out=b"clean\n", err=b"w", code=3))
        self.assertEqual((result.status, result.exit_code, result.stdout, result.stderr), (R.DONE, 3, "clean\n", "w"))
        self.assertEqual((len(spawn.calls), spawn.child.kills), (1, 1))

    def test_raising_clock_kills_child(self):
        def ticks(good):
            """A clock that gives ``good`` readings, then raises."""
            left = iter([0.0] * good)

            def clock():
                for value in left:
                    return value
                raise RuntimeError("clock")
            return clock
        for good in (0, 1, 2):  # the deadline, the first join, the second join
            with self.subTest(good=good):
                child = FakeChild()
                result = R.execute(typed_ops.GitStatus(), self.wd, self.trusted, spawn=FakeSpawn(child), clock=ticks(good))
                self.assertEqual((result.status, result.reason), (R.UNKNOWN, "lost_child"))
                self.assertEqual(child.kills, 1)

    def test_child_without_pipes_is_killed(self):
        child = FakeChild()
        del child.stderr
        result, _ = self.run_fake(typed_ops.GitStatus(), child)
        self.assertEqual((result.status, result.reason), (R.UNKNOWN, "lost_child"))
        self.assertEqual(child.kills, 1)

    def test_collect_itself_returns_unknown_when_no_reader_was_made(self):
        def no_clock():
            raise RuntimeError("clock")
        no_pipe = FakeChild()
        del no_pipe.stderr
        for name, child, clock in (("clock", FakeChild(), no_clock), ("pipe", no_pipe, lambda: 0.0)):
            with self.subTest(name):  # called directly: _launch would turn a raise into the same result
                self.assertEqual(R._collect(child, 1, 10, clock), R.Result(R.UNKNOWN, "lost_child"))
                self.assertEqual(child.kills, 1)

    def test_output_is_capped(self):
        result, _ = self.run_fake(typed_ops.GitStatus(), FakeChild(out=b"x" * 50), out_cap=10)
        self.assertEqual((result.stdout, result.truncated), ("x" * 10, True))

    def test_timeout_is_clamped(self):
        child = FakeChild()
        self.run_fake(typed_ops.GitStatus(), child, timeout_s=10**6)
        self.assertEqual(child.waits, [cmd_run.MAX_TIMEOUT_S])

    def test_list_dir_drops_lines_that_must_not_show(self):
        child = FakeChild(out=b"a.txt\r\n.env\r\nnotes\r\njarvis.db\r\n")
        result, _ = self.run_fake(typed_ops.ListDir(), child)
        self.assertEqual(result.stdout.splitlines(), ["a.txt", "notes"])

    def test_list_dir_does_not_show_a_name_the_cap_cut(self):
        for out, cap, names in ((b"a.txt\r\n.env\r\n", 10, ["a.txt"]), (b"a.txt\r\nnotes\r\n", 10, ["a.txt"]),
                                (b"a.txt\r\nnotes\r\nb.txt\r\n", 14, ["a.txt", "notes"]), (b"long.txt\r\n", 3, [])):
            with self.subTest(out=out, cap=cap):
                result, _ = self.run_fake(typed_ops.ListDir(), FakeChild(out=out), out_cap=cap)
                self.assertEqual((result.stdout.splitlines(), result.truncated), (names, True))
        result, _ = self.run_fake(typed_ops.ListDir(), FakeChild(out=b"a.txt\r\nnotes"))
        self.assertEqual((result.stdout.splitlines(), result.truncated), (["a.txt", "notes"], False))

    def test_list_dir_never_shows_a_piece_of_a_name_that_holds_a_line_separator(self):
        for sep in ("\u2028", "\u2029", "\u0085", "\x0b", "\x0c", "\x1c", "\r"):
            for name in (f".env{sep}public.txt", f"my{sep}key.pem", f"notes{sep}.env", f"{sep}a", f"a{sep}"):
                for end in ("\r\n", "\n"):
                    with self.subTest(name=ascii(name), end=end):
                        out = f"first.txt{end}{name}{sep}{end}last.txt{end}".encode()
                        result, _ = self.run_fake(typed_ops.ListDir(), FakeChild(out=out))
                        self.assertEqual((result.stdout, result.truncated), ("first.txt\nlast.txt", False))

    def test_list_dir_hides_a_separator_name_the_cap_cut_anywhere(self):
        for sep in ("\u2028", "\u2029", "\u0085"):
            head = f"a.txt\r\nmy{sep}".encode()
            out = head + b"key.pem\r\n"
            for cap in range(len(b"a.txt\r\n"), len(out)):
                with self.subTest(sep=ascii(sep), cap=cap):
                    result, _ = self.run_fake(typed_ops.ListDir(), FakeChild(out=out), out_cap=cap)
                    self.assertEqual((result.stdout, result.truncated), ("a.txt", True))

    def test_list_dir_shows_a_whole_name_when_the_cap_falls_inside_its_line_end(self):
        for out, cap, kept in ((b"a.txt\r\n", 6, "a.txt"), (b"a.txt\r\nnotes\r\nb.txt\r\n", 13, "a.txt\nnotes"),
                               (b"a.txt\r\n", 5, ""), (b"a.txt\r\n.env\r\n", 12, "a.txt")):
            with self.subTest(out=out, cap=cap):
                result, _ = self.run_fake(typed_ops.ListDir(), FakeChild(out=out), out_cap=cap)
                self.assertEqual((result.stdout, result.truncated), (kept, True))

    def test_timeout_kill_is_unknown_outcome_spawn_once(self):
        child = FakeChild(wait_error=cmd_run.subprocess.TimeoutExpired("git", 1))
        result, spawn = self.run_fake(typed_ops.GitStatus(), child)
        self.assertEqual((result.status, result.reason), (R.UNKNOWN, "timeout"))
        self.assertEqual((len(spawn.calls), child.kills), (1, 1))

    def test_lost_child_is_unknown_outcome_spawn_once(self):
        for child in (FakeChild(wait_error=OSError("gone")), FakeChild(code=None),
                      FakeChild(code=True), FakeChild(wait_error=OSError("x"), kill_error=OSError("y"))):
            result, spawn = self.run_fake(typed_ops.GitStatus(), child)
            self.assertEqual((result.status, len(spawn.calls)), (R.UNKNOWN, 1))

    def test_crash_after_spawn_is_unknown_outcome_spawn_once(self):
        result, spawn = self.run_fake(typed_ops.GitStatus(), error=RuntimeError("died mid-spawn"))
        self.assertEqual((result.status, result.reason, len(spawn.calls)), (R.UNKNOWN, "spawn_fault", 1))
        result, spawn = self.run_fake(typed_ops.GitStatus(), child=object())  # no stdout: a broken child
        self.assertEqual((result.status, len(spawn.calls)), (R.UNKNOWN, 1))

    def test_kill_fault_after_a_known_exit_keeps_done(self):
        result, _ = self.run_fake(typed_ops.GitStatus(), FakeChild(code=0, kill_error=OSError("x")))
        self.assertEqual((result.status, result.exit_code), (R.DONE, 0))

    def test_spawn_refusal_code_is_refused(self):
        spawn = mock.Mock(return_value="ownership_failed")
        result = R.execute(typed_ops.GitStatus(), self.wd, self.trusted, spawn=spawn)
        self.assertEqual((result.status, result.reason, spawn.call_count), (R.REFUSED, "ownership_failed", 1))


class PromoteHookTests(Base):
    def hook(self, request, child=None, **kw):
        spy = mock.Mock(**kw)
        result, _ = self.run_fake(request, child, promote=spy)
        return result, spy

    def test_a_clean_exit_tells_approved_ok_and_the_result_is_unchanged(self):
        plain, _ = self.run_fake(typed_ops.GitStatus(), FakeChild(out=b"x", code=0))
        result, spy = self.hook(typed_ops.GitStatus(), FakeChild(out=b"x", code=0))
        self.assertEqual(result, plain)
        spy.assert_called_once()
        self.assertEqual(spy.call_args.args[1:], (self.wd, self.trusted, "approved_ok"))

    def test_a_failed_or_unknown_run_tells_approved_failed(self):
        for child in (FakeChild(code=3), FakeChild(code=None)):
            _, spy = self.hook(typed_ops.GitStatus(), child)
            self.assertEqual(spy.call_args.args[3], "approved_failed")

    def test_a_refused_request_or_spawn_tells_nothing(self):
        _, spy = self.hook(typed_ops.ReadFile("..\\..\\x.txt"))
        spy.assert_not_called()
        spy = mock.Mock()
        spawn = mock.Mock(return_value="ownership_failed")
        result = R.execute(typed_ops.GitStatus(), self.wd, self.trusted, spawn=spawn, promote=spy)
        self.assertEqual(result.status, R.REFUSED)
        spy.assert_not_called()

    def test_a_raising_hook_never_changes_the_result(self):
        plain, _ = self.run_fake(typed_ops.GitStatus(), FakeChild(code=0))
        result, spy = self.hook(typed_ops.GitStatus(), FakeChild(code=0), side_effect=RuntimeError("x"))
        self.assertEqual(result, plain)
        spy.assert_called_once()


class SpawnOwnedTests(unittest.TestCase):
    def test_non_list_argv_never_reaches_the_spawn(self):
        with mock.patch.object(cmd_run, "_spawn_owned") as inner:
            for argv in ("git status", ("git",), [], ["git", 1], None):
                self.assertEqual(cmd_run.spawn_owned(argv, "C:\\x"), "bad_argv")
        inner.assert_not_called()

    def test_refusal_becomes_a_code_and_the_child_passes_through(self):
        with mock.patch.object(cmd_run, "_spawn_owned", side_effect=cmd_run._Refused("ownership_failed")):
            self.assertEqual(cmd_run.spawn_owned(["git"], "C:\\x"), "ownership_failed")
        child = object()
        with mock.patch.object(cmd_run, "_spawn_owned", return_value=child) as inner:
            self.assertIs(cmd_run.spawn_owned(["git"], "C:\\x"), child)
        inner.assert_called_once_with(["git"], "C:\\x")


class SpawnEnvTests(Base):
    """PPRUN1: what the real owned spawn hands Popen as env; Popen is faked, no process starts."""

    def test_env_reaches_popen(self):
        if os.name != "nt":
            return  # reason: job objects are Windows-only; test_parallel allows no new skip
        env = {"SystemRoot": r"C:\Windows"}
        with mock.patch.object(cmd_run.subprocess, "Popen", side_effect=OSError("recorded")) as popen:
            with self.assertRaises(cmd_run._Refused):
                cmd_run._spawn_owned([self.git, "status"], self.wd, env)
            popen.assert_called_once()
            self.assertEqual(popen.call_args.kwargs["env"], {"SystemRoot": r"C:\Windows"})
            popen.reset_mock()
            result = R.execute(typed_ops.GitStatus(), self.wd, self.trusted, clock=lambda: 0.0)  # the default spawn
        self.assertEqual((result.status, result.reason), (R.REFUSED, "spawn_failed"))
        popen.assert_called_once()
        self.assertIsNone(popen.call_args.kwargs["env"])  # run_spec names no env: the child inherits


class Ledger:
    """A fake durable grant store: commit is an atomic compare-and-set append (False if already spent)."""

    def __init__(self, records=()):
        self.records, self.lock, self.calls = list(records), threading.Lock(), 0

    def commit(self, record):
        with self.lock:
            self.calls += 1
            if type(card_grant.rebuild([*self.records, record])) is not card_grant.Book:
                return False
            self.records.append(record)
            return True


class Crash(BaseException):
    """The process dies here: nothing after it runs in this life."""


class CardBase(Base):
    JOB = typed_ops.RunScript("job.py")

    JOB_BYTES = b"print('ok')\n"

    def setUp(self):
        super().setUp()
        self.ledger = Ledger()
        for name, data in (("job.py", self.JOB_BYTES), ("other.py", b"print('other')\n")):
            with open(os.path.join(self.wd, name), "wb") as f:
                f.write(data)

    def sha(self, data=JOB_BYTES):
        return hashlib.sha256(data).hexdigest()

    def payload(self, request=JOB, trusted=...):
        card = R.card(request, self.wd, self.trusted if trusted is ... else trusted)
        self.assertIs(type(card), dict)
        return card

    def grant(self, digest, expires_at=100.0, book=card_grant.EMPTY):
        issued = card_grant.issue("card-" + "a" * 32, digest, card_grant.APPROVED, expires_at, 0.0,
                                  bytes(range(16)), book=book)
        self.assertIs(type(issued), card_grant.Issued)
        self.ledger = Ledger([issued.record])
        return issued.grant.grant_id, issued.book

    def go(self, gid, book, request=JOB, now=1.0, child=None, trusted=..., commit=..., spawn=None):
        spawn = spawn or FakeSpawn(child)
        out = R.run_card(request, self.wd, self.trusted if trusted is ... else trusted, gid, book,
                         now if callable(now) else (lambda: now),
                         commit=self.ledger.commit if commit is ... else commit, spawn=spawn, clock=lambda: 0.0)
        self.assertIs(type(out), R.CardRun)
        self.assertIs(type(out.result), R.Result)
        return out, spawn


class CardPathTests(CardBase):
    """CMDRUN2C: a card-kind request runs once, exactly as approved, only under its grant."""

    def test_card_payload_carries_command_folder_reason_and_digest(self):
        card = self.payload()
        job = os.path.join(self.wd, "job.py")
        self.assertEqual(card["command"][0], self.py)
        self.assertTrue(os.path.normcase(card["command"][-1]) == os.path.normcase(job))
        self.assertEqual((card["folder"], card["reason"]), (self.wd, "script_record"))
        spec = typed_ops.RunSpec(self.py, tuple(card["command"]), self.wd)
        self.assertEqual(card["digest"], R.action_digest(spec, self.sha()))

    def test_approved_digest_runs_once(self):
        card = self.payload()
        gid, book = self.grant(card["digest"])
        out, spawn = self.go(gid, book, child=FakeChild(out=b"ok", code=0))
        self.assertEqual((out.result.status, out.result.exit_code, out.result.stdout), (R.DONE, 0, "ok"))
        self.assertEqual(spawn.calls, [(card["command"], card["folder"])])
        self.assertEqual(out.book.grants[gid].state, card_grant.DONE)
        self.assertEqual([r["event"] for r in out.records], ["settled"])  # the consume went in via commit
        self.assertEqual([r["event"] for r in self.ledger.records], ["issued", "consumed"])

    def test_changed_argv_cwd_or_exe_does_not_run(self):
        card = self.payload()
        cmd, cwd = tuple(card["command"]), card["folder"]
        other = os.path.join(self.root, "bin", "python3.exe")
        changed = (typed_ops.RunSpec(self.py, (*cmd[:-1], cmd[-1] + "x"), cwd),
                   typed_ops.RunSpec(self.py, (*cmd, "--extra"), cwd),
                   typed_ops.RunSpec(self.py, cmd, os.path.join(cwd, "sub")),
                   typed_ops.RunSpec(other, (other, *cmd[1:]), cwd))
        for spec in changed:
            with self.subTest(spec=spec):
                gid, book = self.grant(R.action_digest(spec, self.sha()))
                out, spawn = self.go(gid, book)
                self.assert_no_spawn(out.result, spawn, R.CARD_REQUIRED, "action_changed")
                self.assertIs(out.book, book)
                self.assertEqual(out.records, ())

    def test_trusted_exe_swapped_after_approval_does_not_run(self):
        gid, book = self.grant(self.payload()["digest"])
        other = os.path.join(self.root, "bin", "python3.exe")
        open(other, "wb").close()
        out, spawn = self.go(gid, book, trusted={**self.trusted, "python": other})
        self.assert_no_spawn(out.result, spawn, R.CARD_REQUIRED, "action_changed")
        out, spawn = self.go(gid, book, request=typed_ops.RunScript("other.py"))
        self.assert_no_spawn(out.result, spawn, R.CARD_REQUIRED, "action_changed")

    def test_same_grant_cannot_be_used_twice(self):
        gid, book = self.grant(self.payload()["digest"])
        first, spawn = self.go(gid, book)
        self.assertEqual((first.result.status, len(spawn.calls)), (R.DONE, 1))
        second, spawn = self.go(gid, first.book)
        self.assert_no_spawn(second.result, spawn, R.REFUSED, "grant:already_consumed")
        self.assertIs(second.book, first.book)

    def test_expired_grant_does_not_run(self):
        gid, book = self.grant(self.payload()["digest"], expires_at=10.0)
        for now in (10.0, 11.0, 10.0**6):
            out, spawn = self.go(gid, book, now=now)
            self.assert_no_spawn(out.result, spawn, R.REFUSED, "grant:expired")

    def test_forbidden_op_does_not_run_even_with_a_card(self):
        gid, book = self.grant(self.payload()["digest"])
        forbidden = (typed_ops.RunScript("tool.exe"), typed_ops.RunScript("..\\x.py"),
                     typed_ops.RunScript("C:\\Windows\\x.py"), typed_ops.RunScript("\\\\srv\\s\\x.py"),
                     typed_ops.LaunchApp("notepad"), typed_ops.GitStatus(), None, "python job.py")
        for request in forbidden:
            with self.subTest(request=request):
                out, spawn = self.go(gid, book, request=request)
                self.assertEqual((out.result.status, spawn.calls), (R.REFUSED, []))
                self.assertIs(out.book, book)  # the grant is not even consumed
                self.assertIs(type(R.card(request, self.wd, self.trusted)), R.Result)
        out, spawn = self.go(gid, book, request=typed_ops.RunScript("tool.exe"))
        self.assertEqual(out.result.reason, "not_py")

    def test_consumed_without_receipt_is_unknown_outcome_never_retried(self):
        for child in (FakeChild(wait_error=OSError("gone")), FakeChild(code=None), object()):
            with self.subTest(child=child):
                gid, book = self.grant(self.payload()["digest"])
                out, spawn = self.go(gid, book, child=child)
                self.assertEqual((out.result.status, len(spawn.calls)), (R.UNKNOWN, 1))
                self.assertEqual(out.book.grants[gid].state, card_grant.UNKNOWN_OUTCOME)
                self.assertFalse(card_grant.can_retry(out.book, gid))
                again, spawn = self.go(gid, out.book)
                self.assert_no_spawn(again.result, spawn, R.REFUSED, "grant:already_consumed")

    def test_hostile_grant_ids_and_books_never_run(self):
        gid, book = self.grant(self.payload()["digest"])

        def check(value):
            for args in ((value, book), (gid, value)):
                out, spawn = self.go(*args)
                self.assertEqual((out.result.status, spawn.calls), (R.REFUSED, []))
                self.assertTrue(out.result.reason.startswith("grant:"))
        each(self, (*HOSTILE_TEXT, *HOSTILE_PATH_PARTS, None, 5, "", "grant-" + "0" * 32, gid + " "), check)

    def test_silent_path_is_unchanged(self):
        out, spawn = self.go("grant-" + "0" * 32, card_grant.EMPTY, request=typed_ops.GitStatus())
        self.assert_no_spawn(out.result, spawn, R.REFUSED, "not_a_card")
        result, spawn = self.run_fake(typed_ops.GitStatus(), FakeChild(code=0))
        spec = typed_ops.build(typed_ops.GitStatus(), self.wd, self.trusted)
        self.assertEqual((result.status, spawn.calls), (R.DONE, [(list(spec.argv), spec.cwd)]))


class CardCommitTests(CardBase):
    """CMDRUN2CFIX: the consume is durable (caller CAS) before the spawn; a spent grant never runs again."""

    def test_consume_is_committed_before_the_spawn(self):
        gid, book = self.grant(self.payload()["digest"])
        seen, spawn = [], FakeSpawn(FakeChild(code=0))

        def hooked(argv, cwd):
            seen.append([r["event"] for r in self.ledger.records])
            return spawn(argv, cwd)
        out, _ = self.go(gid, book, spawn=hooked)
        self.assertEqual((out.result.status, seen), (R.DONE, [["issued", "consumed"]]))

    def test_two_threads_on_one_issued_grant_spawn_exactly_once(self):
        gid, book = self.grant(self.payload()["digest"])
        gate, ledger, spawn, outs = threading.Barrier(2, timeout=10), self.ledger, FakeSpawn(), []

        def commit(record):  # both runs hold the same snapshot and reach the store together
            gate.wait()
            return ledger.commit(record)

        def run():
            outs.append(R.run_card(self.JOB, self.wd, self.trusted, gid, book, lambda: 1.0,
                                   commit=commit, spawn=spawn, clock=lambda: 0.0))
        threads = [threading.Thread(target=run) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        self.assertEqual((len(outs), ledger.calls, len(spawn.calls)), (2, 2, 1))
        self.assertEqual(sorted(o.result.reason or "" for o in outs if o.result.status != R.DONE),
                         ["grant:not_committed"])
        self.assertEqual([r["event"] for r in ledger.records], ["issued", "consumed"])

    def test_crash_between_consume_and_spawn_never_runs_again_after_restart(self):
        gid, book = self.grant(self.payload()["digest"])
        with self.assertRaises(Crash):
            self.go(gid, book, spawn=FakeSpawn(error=Crash()))
        restarted = card_grant.rebuild(self.ledger.records)
        self.assertEqual(restarted.grants[gid].state, card_grant.CONSUMED)
        self.assertFalse(card_grant.can_retry(restarted, gid))
        out, spawn = self.go(gid, restarted)
        self.assert_no_spawn(out.result, spawn, R.REFUSED, "grant:already_consumed")
        out, spawn = self.go(gid, book)  # a stale pre-crash snapshot: the store says no
        self.assert_no_spawn(out.result, spawn, R.REFUSED, "grant:not_committed")
        self.assertIs(out.book, book)

    def test_crash_inside_commit_before_the_write_leaves_the_grant_issued_and_nothing_ran(self):
        gid, book = self.grant(self.payload()["digest"])

        def dies(record):
            raise Crash()
        spawn = FakeSpawn()
        with self.assertRaises(Crash):
            self.go(gid, book, commit=dies, spawn=spawn)
        self.assertEqual(spawn.calls, [])
        restarted = card_grant.rebuild(self.ledger.records)
        self.assertEqual(restarted.grants[gid].state, card_grant.ISSUED)
        out, spawn = self.go(gid, restarted)
        self.assertEqual((out.result.status, len(spawn.calls)), (R.DONE, 1))

    def test_commit_not_true_never_spawns_and_keeps_the_book(self):
        gid, book = self.grant(self.payload()["digest"])

        def raises(record):
            raise OSError("disk")

        def lands_then_raises(record):
            self.ledger.commit(record)
            raise OSError("ack lost")
        for commit in (lambda r: False, lambda r: None, lambda r: 1, lambda r: "True", lambda r: object(),
                       lambda r: [True], raises, lands_then_raises):
            with self.subTest(commit=commit):
                out, spawn = self.go(gid, book, commit=commit)
                self.assert_no_spawn(out.result, spawn, R.REFUSED, "grant:not_committed")
                self.assertIs(out.book, book)
                self.assertEqual(out.records, ())
        out, spawn = self.go(gid, card_grant.rebuild(self.ledger.records))  # the lost ack still spent it
        self.assert_no_spawn(out.result, spawn, R.REFUSED, "grant:already_consumed")
        for commit in (None, "commit", 5):
            with self.subTest(commit=commit):
                out, spawn = self.go(gid, book, commit=commit)
                self.assert_no_spawn(out.result, spawn, R.REFUSED, "grant:no_commit")
                self.assertIs(out.book, book)

    def test_spawn_refusal_after_the_consume_is_unknown_and_spent(self):
        gid, book = self.grant(self.payload()["digest"])
        out, spawn = self.go(gid, book, child="spawn_failed")
        self.assertEqual((out.result.status, out.result.reason, len(spawn.calls)),
                         (R.UNKNOWN, "spawn_refused:spawn_failed", 1))
        self.assertEqual(out.book.grants[gid].state, card_grant.UNKNOWN_OUTCOME)
        self.assertFalse(card_grant.can_retry(out.book, gid))
        result, _ = self.run_fake(typed_ops.GitStatus(), "spawn_failed")  # the silent path keeps REFUSED
        self.assertEqual(result.status, R.REFUSED)

    def test_now_is_read_after_the_checks_right_before_the_consume(self):
        gid, book = self.grant(self.payload()["digest"], expires_at=10.0)
        t, order, prepare = [1.0], [], R._card_prepare

        def slow_prepare(*args):
            order.append("prepare")
            t[0] = 10.0  # the file checks took the grant past its expiry
            return prepare(*args)

        def now():
            order.append("now")
            return t[0]
        with mock.patch.object(R, "_card_prepare", slow_prepare):
            out, spawn = self.go(gid, book, now=now)
        self.assert_no_spawn(out.result, spawn, R.REFUSED, "grant:expired")
        self.assertEqual((order, self.ledger.calls), (["prepare", "now"], 0))
        for bad in (None, 1.0, "1.0", lambda: 1 / 0):
            with self.subTest(now=bad):
                spawn = FakeSpawn()
                out = R.run_card(self.JOB, self.wd, self.trusted, gid, book, bad, commit=self.ledger.commit,
                                 spawn=spawn, clock=lambda: 0.0)
                self.assert_no_spawn(out.result, spawn, R.REFUSED, "grant:bad_clock")
                self.assertIs(out.book, book)


class CardContentTests(CardBase):
    """CMDRUN2CF4: an approved card script runs only with the bytes that were approved."""

    SUB_JOB = typed_ops.RunScript("sub\\job.py")

    def write(self, path, data):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)

    def test_unchanged_script_runs_once(self):
        card = self.payload()
        gid, book = self.grant(card["digest"])
        out, spawn = self.go(gid, book, child=FakeChild(code=0))
        self.assertEqual((out.result.status, spawn.calls), (R.DONE, [(card["command"], card["folder"])]))
        os.rename(card["command"][-1], card["command"][-1] + ".moved")  # the pin is released after the run

    def test_content_edited_after_approval_does_not_run(self):
        gid, book = self.grant(self.payload()["digest"])
        for data in (self.JOB_BYTES + b"\n", b"", self.JOB_BYTES.upper()):
            with self.subTest(data=data):
                self.write(os.path.join(self.wd, "job.py"), data)
                out, spawn = self.go(gid, book)
                self.assert_no_spawn(out.result, spawn, R.CARD_REQUIRED, "action_changed")
                self.assertIs(out.book, book)
                self.assertEqual((out.records, self.ledger.calls), ((), 0))
        self.write(os.path.join(self.wd, "job.py"), self.JOB_BYTES)  # the approved bytes back: it runs
        out, spawn = self.go(gid, book)
        self.assertEqual((out.result.status, len(spawn.calls)), (R.DONE, 1))

    def test_junction_swapped_in_between_check_and_spawn_does_not_run(self):
        self.write(os.path.join(self.wd, "sub", "job.py"), self.JOB_BYTES)
        self.write(os.path.join(self.root, "twin", "job.py"), self.JOB_BYTES)  # identical bytes elsewhere
        gid, book = self.grant(self.payload(self.SUB_JOB)["digest"])
        prepare, sub = R._card_prepare, os.path.join(self.wd, "sub")

        def swap_after_check(*args):
            plan = prepare(*args)
            os.rename(sub, sub + "_old")
            _winapi.CreateJunction(os.path.join(self.root, "twin"), sub)
            self.addCleanup(os.rmdir, sub)  # removes the junction only, never the target
            return plan
        with mock.patch.object(R, "_card_prepare", swap_after_check):
            out, spawn = self.go(gid, book, request=self.SUB_JOB)
        self.assert_no_spawn(out.result, spawn, R.REFUSED, "script_changed")
        self.assertIs(out.book, book)  # before the consume: the grant is untouched
        self.assertEqual((out.records, self.ledger.calls), ((), 0))

    def test_pinned_script_cannot_be_changed_or_swapped_until_the_child_exits(self):
        self.write(os.path.join(self.wd, "sub", "job.py"), self.JOB_BYTES)
        card = self.payload(self.SUB_JOB)
        gid, book = self.grant(card["digest"])
        script, sub = card["command"][-1], os.path.join(self.wd, "sub")
        failed, spawn = [], FakeSpawn(FakeChild(code=0))

        def append():
            with open(script, "ab") as f:
                f.write(b"x")
        tries = (append, lambda: os.remove(script), lambda: os.rename(script, script + "2"),
                 lambda: os.rename(sub, sub + "2"), lambda: os.rename(self.wd, self.wd + "2"))

        def hooked(argv, cwd):
            for attempt in tries:
                try:
                    attempt()
                except OSError:
                    failed.append(attempt)
            with open(argv[-1], "rb") as f:  # the child can still read the approved bytes
                failed.append(f.read())
            return spawn(argv, cwd)
        out, _ = self.go(gid, book, request=self.SUB_JOB, spawn=hooked)
        self.assertEqual((out.result.status, failed), (R.DONE, [*tries, self.JOB_BYTES]))

    def test_missing_script_refuses_before_the_consume(self):
        gid, book = self.grant(self.payload()["digest"])
        os.remove(os.path.join(self.wd, "job.py"))
        out, spawn = self.go(gid, book)
        self.assert_no_spawn(out.result, spawn, R.REFUSED, "script_changed")
        self.assertIs(out.book, book)
        self.assertEqual(self.ledger.calls, 0)
        result = R.card(self.JOB, self.wd, self.trusted)
        self.assertEqual((result.status, result.reason), (R.REFUSED, "script_unreadable"))

    def test_digest_without_content_hash_fails_closed(self):
        card = self.payload()
        spec = typed_ops.RunSpec(self.py, tuple(card["command"]), self.wd)
        self.assertIsNone(R.action_digest(spec))
        self.assertIsNone(R.action_digest(spec, None))
        old = json.dumps([spec.exe, list(spec.argv), spec.cwd], ensure_ascii=True, separators=(",", ":"))
        gid, book = self.grant(hashlib.sha256(old.encode("ascii")).hexdigest())  # a card from before the hash
        out, spawn = self.go(gid, book)
        self.assert_no_spawn(out.result, spawn, R.CARD_REQUIRED, "action_changed")
        self.assertIs(out.book, book)
        self.assertEqual(self.ledger.calls, 0)


class ActionDigestTests(unittest.TestCase):
    SPEC = typed_ops.RunSpec("C:\\py.exe", ("C:\\py.exe", "-E", "C:\\w\\a.py"), "C:\\w")
    SHA = "0" * 64

    def test_same_spec_same_digest_any_change_differs(self):
        d = R.action_digest(self.SPEC, self.SHA)
        self.assertRegex(d, "^[0-9a-f]{64}$")
        self.assertEqual(d, R.action_digest(typed_ops.RunSpec(self.SPEC.exe, tuple(list(self.SPEC.argv)), self.SPEC.cwd),
                                            "0" * 64))
        others = (typed_ops.RunSpec("C:\\py2.exe", self.SPEC.argv, self.SPEC.cwd),
                  typed_ops.RunSpec(self.SPEC.exe, self.SPEC.argv[:-1], self.SPEC.cwd),
                  typed_ops.RunSpec(self.SPEC.exe, (*self.SPEC.argv[:-1], "C:\\w\\b.py"), self.SPEC.cwd),
                  typed_ops.RunSpec(self.SPEC.exe, ("C:\\py.exe", "-E C:\\w\\a.py"), self.SPEC.cwd),
                  typed_ops.RunSpec(self.SPEC.exe, self.SPEC.argv, "C:\\w2"))
        digests = {R.action_digest(s, self.SHA) for s in others} | {R.action_digest(self.SPEC, "0" * 63 + "1")}
        self.assertEqual(len(digests), len(others) + 1)
        self.assertNotIn(d, digests)

    def test_bad_content_hash_gives_none(self):
        class S(str):
            pass

        def check(value):
            self.assertIsNone(R.action_digest(self.SPEC, value))
        bad = (None, "", "0" * 63, "0" * 65, "A" * 64, "g" * 64, " " + "0" * 63, "0" * 64 + "\n",
               S("0" * 64), b"0" * 64, 0, ["0" * 64])
        each(self, (*bad, *HOSTILE_NUMBERS, *HOSTILE_TEXT), check)
        self.assertIsNone(R.action_digest(self.SPEC))

    def test_non_spec_gives_none(self):
        class S(str):
            pass

        def check(value):
            self.assertIsNone(R.action_digest(value, self.SHA))
        bad = (None, "x", self.SPEC.argv, typed_ops.RunSpec(S("C:\\py.exe"), self.SPEC.argv, "C:\\w"),
               typed_ops.RunSpec(self.SPEC.exe, list(self.SPEC.argv), "C:\\w"),
               typed_ops.RunSpec(self.SPEC.exe, (1,), "C:\\w"), typed_ops.RunSpec(None, (), None))
        each(self, (*bad, *HOSTILE_NUMBERS, *HOSTILE_TEXT), check)


if __name__ == "__main__":
    unittest.main()
