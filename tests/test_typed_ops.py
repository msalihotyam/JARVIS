"""CMDGUARD4 (K180): the typed operation catalog. Strings only; no subprocess, no file system, no clock."""
from __future__ import annotations

import unittest
from unittest import mock

from jarvis import typed_ops as t
from jarvis.cmd_guard import ScriptRecord
from jarvis.typed_ops import (
    CARD, REFUSE, CopyFile, GitDiff, GitLog, GitShow, GitStatus, LaunchApp, ListDir, ReadFile, Refused, RunScript,
    RunSpec, SearchText, WriteFile, build, shape_key, visible,
)
from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, HOSTILE_PATH_PARTS, HOSTILE_TEXT, each

WD = r"C:\Users\op\trial"
PY, GIT, NOTE = r"C:\Py\python.exe", r"C:\Git\git.exe", r"C:\Windows\notepad.exe"
T = {"python": PY, "git": GIT, "apps": {"notepad": NOTE, "cmd": r"C:\Windows\System32\cmd.exe"}}
HOSTILE = (*HOSTILE_PATH_PARTS, *HOSTILE_TEXT, *HOSTILE_JSON, *HOSTILE_NUMBERS, None, b"a.txt", ["a.txt"])


def at(*parts):
    return "\\".join((WD, *parts))


class CatalogTests(unittest.TestCase):
    def test_every_op_builds_a_run_spec_with_the_trusted_exe(self):
        rows = [
            (ListDir(), PY, ("-I", "-c", t._LIST, WD)),
            (ListDir("sub"), PY, ("-I", "-c", t._LIST, at("sub"))),
            (ReadFile("notes.txt"), PY, ("-I", "-c", t._READ, at("notes.txt"))),
            (ReadFile(at("sub", "notes.txt")), PY, ("-I", "-c", t._READ, at("sub", "notes.txt"))),
            (ReadFile("sub/notes.txt"), PY, ("-I", "-c", t._READ, at("sub", "notes.txt"))),
            (SearchText("a.txt", "needle"), PY, ("-I", "-c", t._SEARCH, at("a.txt"), b"needle".hex())),
            (WriteFile("out.txt", "hi"), PY, ("-I", "-c", t._WRITE, at("out.txt"), b"hi".hex())),
            (CopyFile("a.txt", "b.txt"), PY, ("-I", "-c", t._COPY, at("a.txt"), at("b.txt"))),
            (RunScript("tool.py", ScriptRecord(at("tool.py"), True)), PY, ("-E", "-s", at("tool.py"))),
            (RunScript(r"sub\tool.py", ScriptRecord(r"c:\USERS\op\trial\SUB\Tool.PY", True)), PY, ("-E", "-s", at("sub", "tool.py"))),
            (LaunchApp("notepad"), NOTE, ()), (LaunchApp("NotePad.exe"), NOTE, ()),
        ]
        for req, exe, tail in rows:
            with self.subTest(req=req):
                self.assertEqual(build(req, WD, T), RunSpec(exe, (exe, *tail), WD))
        for req, sub, last in ((GitStatus(), "status", "--"), (GitLog(), "log", "--"), (GitDiff(path="a.txt"), "diff", at("a.txt")),
                               (GitShow(), "show", "--")):
            with self.subTest(req=req):
                out = build(req, WD, T)
                self.assertIsInstance(out, RunSpec)
                self.assertEqual((out.exe, out.cwd, out.argv[0], out.argv[-1]), (GIT, WD, GIT, last))
                self.assertIn(sub, out.argv)
                self.assertIn("--git-dir=" + WD + "\\.git", out.argv)
        self.assertIn("HEAD", build(GitShow(), WD, T).argv)

    def test_refusals_carry_a_reason_and_a_kind(self):
        o = r"C:\Windows\win.ini"
        rows = [
            # F2: an operand that looks like a flag never reaches argv
            (ReadFile("-x"), "flag_like:path", REFUSE), (ReadFile("/etc/x"), "flag_like:path", REFUSE),
            (SearchText("a.txt", "-e"), "flag_like:pattern", REFUSE), (CopyFile("a.txt", "-b"), "flag_like:dst", REFUSE),
            (RunScript("-cprobe.py"), "flag_like:path", REFUSE), (WriteFile("/x.txt", "a"), "flag_like:path", REFUSE),
            # path components
            (ListDir(".."), "component", REFUSE), (ReadFile(r"..\x"), "component", REFUSE), (ReadFile(r"sub\..\x"), "component", REFUSE),
            (ReadFile(r".\x"), "component", REFUSE), (ReadFile("a\\\\b"), "component", REFUSE), (ReadFile("x."), "component", REFUSE),
            (ReadFile("x "), "component", REFUSE), (ReadFile(" x"), "component", REFUSE), (ReadFile("a*b"), "component", REFUSE),
            (ReadFile(r"PROGRA~1\x"), "component", REFUSE), (RunScript(r".\format"), "component", REFUSE),
            # F5 device names, F6 colon / UNC / rooted: a card
            (ReadFile("NUL"), "device_name", CARD), (ReadFile("nul.txt"), "device_name", CARD), (ReadFile("NUL .txt"), "device_name", CARD),
            (ReadFile(r"sub\COM1"), "device_name", CARD), (ReadFile("con"), "device_name", CARD),
            (ReadFile("a.txt:s"), "colon", CARD), (ReadFile("C:a.txt"), "colon", CARD),
            (ReadFile(r"\\srv\share\a.txt"), "unc_or_rooted", CARD), (ReadFile("\\\\?\\C:\\x"), "unc_or_rooted", CARD),
            (ReadFile("\\\\.\\pipe\\x"), "unc_or_rooted", CARD), (ReadFile(r"\Windows\x"), "unc_or_rooted", CARD),
            # outside the work folder: a card
            (ReadFile(o), "outside_workdir", CARD), (ReadFile(WD), "outside_workdir", CARD),
            (ReadFile(WD + r"2\x.txt"), "outside_workdir", CARD), (ListDir(r"C:\Windows"), "outside_workdir", CARD),
            # F8 protected targets, F3 length-changing case
            (ReadFile(".env"), "protected", REFUSE), (ReadFile(r".ssh\id_rsa"), "protected", REFUSE),
            (WriteFile(r".git\config", "a"), "write_target", REFUSE), (WriteFile("x.bat", "a"), "write_target", REFUSE),
            (WriteFile("run.ps1", "a"), "write_target", REFUSE), (CopyFile("a.txt", "evil.exe"), "write_target", REFUSE),
            (ReadFile("straße.txt"), "case_length", REFUSE),
            # fields: untrusted, length-capped, bool is not int
            (ReadFile(True), "field:path", REFUSE), (ReadFile(1), "field:path", REFUSE), (ReadFile(""), "field:path", REFUSE),
            (ReadFile("a" * 1025), "field:path", REFUSE), (ReadFile("a\x00b"), "field:path", REFUSE), (ListDir(True), "field:path", REFUSE),
            (WriteFile("x.txt", 1), "field:text", REFUSE), (WriteFile("x.txt", "a" * 8193), "field:text", REFUSE),
            (WriteFile("x.txt", "\ud800"), "field:text", REFUSE),
            (GitLog(rev="--output=x"), "rev", REFUSE), (GitLog(rev="a" * 65), "rev", REFUSE), (GitShow(rev=True), "rev", REFUSE),
            (GitDiff(rev="ĥ"), "rev", REFUSE), (LaunchApp(True), "app_id", REFUSE), (LaunchApp(r"..\x"), "app_id", REFUSE),
            (LaunchApp("notepad" * 10), "app_id", REFUSE), (RunScript("run.ps1"), "not_py", REFUSE), (RunScript("a.pyw"), "not_py", REFUSE),
            (LaunchApp("unknown"), "untrusted_exe:unknown", REFUSE),
            ("Get-ChildItem", "unknown_op", REFUSE), (None, "unknown_op", REFUSE),
            # CDX-CMDGUARD4 F1: a script runs only with its exact record (lines_silent True); else a card
            (RunScript("tool.py"), "script_record", CARD), (RunScript("tool.py", ScriptRecord(at("tool.py"), False)), "script_record", CARD),
            (RunScript("tool.py", ScriptRecord(at("tool.py"), 1)), "script_record", CARD),
            (RunScript("tool.py", ScriptRecord(at("tool.py"), "True")), "script_record", CARD),
            (RunScript("tool.py", ScriptRecord(at("other.py"), True)), "script_record", CARD),
            (RunScript("tool.py", ScriptRecord("tool.py", True)), "script_record", CARD),
            (RunScript("tool.py", ScriptRecord(at("x", "..", "tool.py"), True)), "script_record", CARD),
            (RunScript("tool.py", ScriptRecord(at("tool.py") + " ", True)), "script_record", CARD),
            (RunScript("tool.py", ScriptRecord(at("sub", "tool.py"), True)), "script_record", CARD),
            (RunScript("tool.py", {"path": at("tool.py"), "lines_silent": True}), "script_record", CARD),
            (RunScript("tool.py", ScriptRecord(None, True)), "script_record", CARD),
            # CDX-CMDGUARD4 F3: database, certificate and key files are protected, any case
            (ReadFile("client.db"), "protected", REFUSE), (CopyFile("client.CRT", "x.txt"), "protected", REFUSE),
            (ReadFile("k.Key"), "protected", REFUSE), (ReadFile(r"sub\x.SQLite3"), "protected", REFUSE),
            (SearchText("c.pem", "a"), "protected", REFUSE), (CopyFile("a.txt", "b.pfx"), "protected", REFUSE),
        ]
        for req, reason, kind in rows:
            with self.subTest(req=req):
                self.assertEqual(build(req, WD, T), Refused(reason, kind))
        self.assertIsInstance(build(LaunchApp("cmd"), WD, T), Refused)  # a shell is no app even when the table names it
        self.assertEqual(build(WriteFile("x.txt", "a" * 8192), WD, T).argv[-1], ("a" * 8192).encode().hex())

    def test_f1_f4_the_exe_comes_only_from_the_trusted_table(self):
        bad = [None, [], {}, {"python": "python"}, {"python": "python.exe"}, {"python": WD + r"\python.exe"},
               {"python": r"c:\users\OP\TRIAL\sub\python.exe"}, {"python": r"C:\Py\python.bat"}, {"python": True},
               {"python": r"\\srv\py\python.exe"}, {"python": r"C:\Py\..\python.exe"}, {"python": r"C:\Py\py:x.exe"}]
        for table in bad:
            with self.subTest(table=table):
                self.assertEqual(build(ReadFile("a.txt"), WD, table), Refused("untrusted_exe:python"))
        for table in ({}, {"git": "git"}, {"git": WD + r"\git.exe"}):
            self.assertEqual(build(GitStatus(), WD, table), Refused("untrusted_exe:git"))
        self.assertEqual(build(LaunchApp("notepad"), WD, {"apps": {"notepad": WD + r"\notepad.exe"}}),
                         Refused("untrusted_exe:notepad"))
        self.assertEqual(build(LaunchApp("notepad"), WD, {"apps": ["notepad"]}), Refused("untrusted_exe:notepad"))

    def test_f3_case_is_ordinal_ascii_and_never_casefold(self):
        self.assertEqual(build(WriteFile(r"C:\work\straße\x.txt", "a"), r"C:\work\strasse", T), Refused("case_length"))
        self.assertEqual(build(ReadFile(r"C:\work\trıal\x.txt"), r"C:\work\trial", T), Refused("outside_workdir", CARD))
        self.assertIsInstance(build(ReadFile("C:\\work\\\u212arial\\x.txt"), r"C:\work\krial", T), Refused)  # Kelvin sign: refused
        self.assertIsInstance(build(ReadFile(r"c:\USERS\op\Trial\x.txt"), WD, T), RunSpec)

    def test_workdir_is_absolute_and_outside_the_area_and_the_stores(self):
        for wd, reason, kind in (("trial", "workdir", REFUSE), (1, "workdir", REFUSE), ("", "workdir", REFUSE),
                                 (r"C:\Users\op\.jarvis", "area_workdir", REFUSE), (r"C:\Users\op\AppData\Roaming\gh", "area_workdir", REFUSE),
                                 (r"C:\work\trial:stream", "colon", CARD), (r"\\srv\share", "unc_or_rooted", CARD),
                                 (r"C:\work\nul", "device_name", CARD), (r"C:\work\x\..\gh", "component", REFUSE),
                                 ("C:\\work\\trial ", "component", REFUSE)):
            with self.subTest(wd=wd):
                self.assertEqual(build(ListDir(), wd, T), Refused(reason, kind))

    def test_f7_shape_key_exists_exactly_when_build_runs(self):
        a = "op:read_file|in:C:\\USERS\\OP\\TRIAL"
        self.assertEqual(shape_key(ReadFile("a.txt"), WD, T), a)
        self.assertEqual(shape_key(ReadFile("b.txt"), r"c:\users\OP\trial", T), a)
        self.assertEqual(shape_key(ReadFile(r"sub\a.txt"), WD, T), a + "\\SUB")
        self.assertEqual(shape_key(GitStatus(), WD, T), "op:git_status|in:C:\\USERS\\OP\\TRIAL")
        # CDX-CMDGUARD4 F4: the key follows build on the same trusted table
        self.assertIsNone(shape_key(LaunchApp("unknown"), WD, T))
        self.assertIsNone(shape_key(ReadFile("a.txt"), WD, {}))
        self.assertIsNone(shape_key(GitStatus(), WD, {"python": PY}))
        self.assertIsNone(shape_key(RunScript("tool.py"), WD, T))
        self.assertIsNotNone(shape_key(RunScript("tool.py", ScriptRecord(at("tool.py"), True)), WD, T))
        rec = ScriptRecord(at("tool.py"), True)
        for req in (ReadFile("a.txt"), ReadFile(".."), ReadFile("nul"), ReadFile(r"C:\x\a.txt"), WriteFile("run.ps1", "a"),
                    CopyFile("a.txt", "b.txt"), GitLog(rev="-x"), RunScript("a.ps1"), LaunchApp("cmd"), "Get-ChildItem", None,
                    LaunchApp("unknown"), LaunchApp("notepad"), RunScript("tool.py"), RunScript("tool.py", rec), ReadFile("a.db")):
            for table in (T, {}, None, {"python": PY}):
                with self.subTest(req=req, table=table):
                    self.assertEqual(shape_key(req, WD, table) is not None, isinstance(build(req, WD, table), RunSpec))

    def test_f8_protected_names_are_hidden_from_lists(self):
        for name, shown in (("notes.txt", True), (".env", False), (".env.local", False), ("a\\b", False), ("", False),
                            (1, False), (True, False), ("a\x00", False),
                            ("client.db", False), ("a.CRT", False), ("x.sqlite3", False), ("x.p12", False), ("k.Key", False),
                            ("a.db.", False), ("a.db ", False), ("a.db. .", False), ("a.db:x", False),
                            ("A.DB::$DATA", False), ("db.txt", True), ("x.db.txt", True)):
            with self.subTest(name=name):
                self.assertIs(visible(name), shown)

    def test_hostile_inputs_never_raise(self):
        def check(v):
            for req in (ReadFile(v), ListDir(v), SearchText("a.txt", v), WriteFile("a.txt", v), WriteFile(v, "x"), CopyFile(v, "b.txt"),
                        CopyFile("a.txt", v), GitLog(rev=v), GitDiff(path=v), LaunchApp(v), RunScript(v), v):
                out = build(req, WD, T)
                self.assertIsInstance(out, (RunSpec, Refused))
                if isinstance(out, RunSpec):
                    self.assertEqual(out.cwd, WD)
                    self.assertIn(out.exe, (PY, GIT, NOTE))
                    self.assertTrue(all(type(a) is str for a in out.argv))
                self.assertEqual(shape_key(req, WD, T) is not None, isinstance(out, RunSpec))
            self.assertIsInstance(build(ListDir(), v, T), (RunSpec, Refused))
            self.assertIsInstance(build(ReadFile("a.txt"), WD, v), Refused)
            self.assertIn(visible(v), (True, False))
        each(self, HOSTILE, check)

    def test_an_internal_error_is_a_refusal(self):
        with mock.patch.object(t, "_plan", side_effect=ValueError):
            self.assertEqual(build(ReadFile("a.txt"), WD, T), Refused("internal"))
            self.assertIsNone(shape_key(ReadFile("a.txt"), WD, T))


class CardBuildTests(unittest.TestCase):
    """CMDRUN2C: card_build gives the RunSpec only of a card-kind script request."""

    def test_unrecorded_script_gives_the_run_spec(self):
        for req, path in ((RunScript("tool.py"), at("tool.py")), (RunScript(r"sub\tool.py"), at("sub", "tool.py")),
                          (RunScript("tool.py", ScriptRecord(at("other.py"), True)), at("tool.py"))):
            with self.subTest(req=req):
                self.assertEqual(t.card_build(req, WD, T), RunSpec(PY, (PY, "-E", "-s", path), WD))

    def test_silent_request_is_not_a_card(self):
        for req in (GitStatus(), ListDir(), ReadFile("a.txt"), RunScript("tool.py", ScriptRecord(at("tool.py"), True))):
            with self.subTest(req=req):
                self.assertEqual(t.card_build(req, WD, T), Refused("not_a_card"))

    def test_refused_request_keeps_its_refusal(self):
        for req in (RunScript("tool.exe"), RunScript("notes.txt"), None, "python tool.py"):
            with self.subTest(req=req):
                got, plain = t.card_build(req, WD, T), build(req, WD, T)
                self.assertEqual((type(got), got.kind, got.reason), (Refused, REFUSE, plain.reason))
                self.assertEqual(plain.kind, REFUSE)

    def test_other_card_kinds_are_not_runnable_here(self):
        for req in (RunScript(r"..\x.py"), RunScript(r"C:\Windows\x.py"), RunScript(r"\\srv\s\x.py")):
            with self.subTest(req=req):
                plain = build(req, WD, T)
                if plain.kind != CARD:
                    self.assertEqual(t.card_build(req, WD, T), plain)  # refused outright: same refusal
                    continue
                self.assertEqual(t.card_build(req, WD, T), Refused("card_not_runnable:" + plain.reason))

    def test_hostile_inputs_are_refused_never_raise(self):
        def check(value):
            for args in ((RunScript(value), WD, T), (RunScript("tool.py"), value, T),
                         (RunScript("tool.py"), WD, {"python": value})):
                got = t.card_build(*args)
                self.assertIn(type(got), (Refused, RunSpec))
                if type(got) is Refused:
                    self.assertEqual(got.kind, REFUSE)
        each(self, HOSTILE, check)
        with mock.patch.object(t, "_spec", side_effect=RuntimeError("x")):
            self.assertEqual(t.card_build(RunScript("tool.py"), WD, T), Refused("internal"))


if __name__ == "__main__":
    unittest.main()
