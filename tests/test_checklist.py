"""KONTROLLISTE1R: the change-triggered checklist (scripts/checklist.py). Temp dirs only."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

from tests import adversarial

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))
import checklist  # noqa: E402

OK = {"id": "CK01", "globs": ["scripts/*.py"], "text": "check it", "source": "test"}


def item(**kw):
    return {**OK, **kw}


class TestChecklistLoad(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "triggers.json"

    def load_bytes(self, data):
        self.path.write_bytes(data)
        return checklist.load(self.path)

    def load(self, doc):
        return self.load_bytes(json.dumps(doc).encode())

    def refused(self, result):
        self.assertIsInstance(result, checklist.Refused, result)
        self.assertNotEqual(result.reason, checklist.MISSING)

    def test_valid_items_load(self):
        got = self.load([item(), item(id="CK02", globs=["a/b.py", "c\\d.py"])])
        self.assertEqual([i.id for i in got], ["CK01", "CK02"])
        self.assertEqual(got[1].globs, ("a/b.py", "c\\d.py"))

    def test_bad_ids_refused(self):  # N1
        adversarial.each(self, ["CK1", "ck01", "CK001", "CK01\n", "CK\u0661\u0662", "", 1, None],
                         lambda v: self.refused(self.load([item(id=v)])))
        self.refused(self.load([item(), item(text="other")]))  # duplicate id

    def test_bad_text_refused(self):  # N2
        bad = ["x" * 201, "a\nb", ""] + [t for t in adversarial.HOSTILE_TEXT
                                          if not checklist._clean(t) or len(t) > 200]
        self.assertIn("a\u202eb", bad)
        adversarial.each(self, bad, lambda v: self.refused(self.load([item(text=v)])))
        self.assertIsInstance(self.load([item(text="x" * 200)]), tuple)

    def test_more_than_40_items_refused(self):  # N3
        many = [item(id=f"CK{n:02d}") for n in range(41)]
        self.refused(self.load(many))
        self.assertEqual(len(self.load(many[:40])), 40)

    def test_absolute_or_parent_globs_refused(self):  # N7
        bad = ["..", "a/../b", "a\\..\\b", "C:x", "C:\\x", "/x", "\\\\?\\C:\\x", "\\\\.\\C:\\x",
               "\\\\host\\share", "\\\\localhost\\C$", "\\", "//", "x:stream", "a\nb"]
        self.assertTrue(set(bad) & set(adversarial.HOSTILE_PATH_PARTS))
        adversarial.each(self, bad, lambda g: self.refused(self.load([item(globs=[g])])))
        adversarial.each(self, [[], "scripts/*.py", [1]], lambda g: self.refused(self.load([item(globs=g)])))

    def test_unknown_or_missing_key_refused(self):
        self.refused(self.load([item(extra=1)]))
        self.refused(self.load([{k: v for k, v in OK.items() if k != "source"}]))
        adversarial.each(self, [{}, "x", 1, None], lambda d: self.refused(self.load(d)))

    def test_hostile_bytes_refused(self):
        bad = [b"\xef\xbb\xbf[]", b"\xff\xfe[\x00]\x00", b"\xff[]", b"[", b"",
               json.dumps([item()]).replace('"id"', '"id": "CK02", "id"', 1).encode(),
               adversarial.deep_json().encode()]
        bad += [t.encode() for t in adversarial.HOSTILE_JSON]
        adversarial.each(self, bad, lambda b: self.refused(self.load_bytes(b)))

    def test_size_cap(self):
        self.path.write_bytes(b"[]")
        os.truncate(self.path, checklist.MAX_BYTES + 1)
        self.assertEqual(checklist.load(self.path), checklist.Refused(f"larger than {checklist.MAX_BYTES} bytes"))

    def test_missing_directory_or_bad_path_never_raises(self):
        self.assertEqual(checklist.load(self.path), checklist.Refused(checklist.MISSING))
        self.refused(checklist.load(self.tmp.name))
        adversarial.each(self, [None, "a\x00b", b"a\x00b"], lambda p: self.assertIsInstance(checklist.load(p), checklist.Refused))

    def test_descriptor_or_other_non_path_refused_before_open(self):  # F3
        r, w = os.pipe()
        self.addCleanup(os.close, r)
        self.addCleanup(os.close, w)
        os.write(w, b"[]")
        adversarial.each(self, [r, True, 0, 5.0, [str(self.path)], bytearray(b"x")],
                         lambda p: self.assertEqual(checklist.load(p), checklist.Refused("unreadable")))
        self.assertEqual(os.read(r, 2), b"[]")  # still open and unread
        self.path.write_bytes(b"[]")
        self.assertEqual(checklist.load(str(self.path)), ())

    def test_real_triggers_file_loads_twelve_items(self):  # N8
        got = checklist.load(REPO / checklist.PATH)
        self.assertIsInstance(got, tuple, got)
        self.assertEqual([i.id for i in got], [f"CK{n:02d}" for n in range(1, 13)])
        self.assertEqual({i.source for i in got}, {"ÖN 0105"})


class TestChecklistMatch(unittest.TestCase):
    A = checklist.Item("CK02", ("scripts/*.py",), "two", "s")
    B = checklist.Item("CK01", ("tests/test_*.py", "*.qml"), "one", "s")

    def test_match_ordered_by_id_and_backslash_paths(self):
        self.assertEqual(checklist.match((self.A, self.B), ["scripts\\x.py", "a/b.qml"]), (self.B, self.A))
        self.assertEqual(checklist.match([self.A, self.B], ["jarvis/x.py"]), ())

    def test_match_never_raises_on_hostile_input(self):
        adversarial.each(self, [None, "scripts/x.py", 1, [None, 1]],
                         lambda f: self.assertIsInstance(checklist.match((self.A,), f), tuple))
        self.assertEqual(checklist.match(None, ["scripts/x.py"]), ())

    def test_hand_made_bad_items_never_raise(self):  # F2
        bad = [checklist.Item("CK03", None, "x", "s"), checklist.Item("CK04", (None,), "x", "s"),
               checklist.Item("CK05", "scripts/*.py", "x", "s"), checklist.Item(5, ("scripts/*.py",), "x", "s"),
               checklist.Item("CK06", ("scripts/*.py",), None, "s"), checklist.Item("CK07", ("scripts/*.py",), "a\nb", "s"),
               checklist.Item("CK08", ("/abs/*.py",), "x", "s")]
        adversarial.each(self, bad, lambda i: self.assertEqual(checklist.match((i, self.A), ["scripts/x.py"]), (self.A,)))
        adversarial.each(self, bad, lambda i: self.assertEqual(checklist.block([i]), ""))
        adversarial.each(self, [5, None, "x", b"x", {self.A: 1}, [None], [1, "x"]],
                         lambda m: self.assertEqual(checklist.block(m), ""))
        self.assertEqual(checklist.block([None, self.A]), "KONTROL (değişikliğe göre):\nCK02: two")

    def test_block_format(self):
        self.assertEqual(checklist.block(()), "")
        self.assertEqual(checklist.block((self.B, self.A)), "KONTROL (değişikliğe göre):\nCK01: one\nCK02: two")


class TestChecklistInject(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.calls = []

    def write(self, data):
        p = self.root / checklist.PATH
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)

    def inject(self, text, files):
        return checklist.inject(self.root, text, files, self.calls.append)

    def test_hit_appends_block(self):
        self.write(json.dumps([OK]).encode())
        self.assertEqual(self.inject("TASK\n\n", ["scripts/a.py"]),
                         "TASK\n\nKONTROL (değişikliğe göre):\nCK01: check it\n")
        self.assertEqual(self.calls, [])

    def test_no_hit_is_byte_identical(self):  # N4
        self.write(json.dumps([OK]).encode())
        text = "TASK\r\nbody  \n\n"
        self.assertIs(self.inject(text, ["jarvis/x.py"]), text)
        self.assertEqual(self.calls, [])

    def test_missing_file_silent(self):  # N6
        self.assertEqual(self.inject("TASK\n", ["scripts/a.py"]), "TASK\n")
        self.assertEqual(self.calls, [])

    def test_wrong_types_never_raise(self):  # F2
        self.write(json.dumps([OK]).encode())
        adversarial.each(self, [None, 5, b"x", 1.5, ["a"]],
                         lambda r: self.assertEqual(checklist.inject(r, "TASK\n", ["scripts/a.py"], self.calls.append), "TASK\n"))
        for text in (None, 5, b"TASK", ["TASK"]):
            self.assertIs(self.inject(text, ["scripts/a.py"]), text)
        self.assertEqual(self.calls, [])

    def test_reinjecting_never_appends_a_second_block(self):
        self.write(json.dumps([OK]).encode())
        once = self.inject("TASK\n\n", ["scripts/a.py"])
        self.assertIs(self.inject(once, ["scripts/a.py"]), once)

    def test_bad_refused_callback_never_raises(self):  # F2
        self.write(b"{")

        def boom(why):
            raise RuntimeError(why)
        adversarial.each(self, [None, 5, "x", boom],
                         lambda cb: self.assertEqual(checklist.inject(self.root, "TASK\n", ["scripts/a.py"], cb), "TASK\n"))

    def test_corrupt_file_one_callback_text_unchanged(self):  # N5
        self.write(b"\xef\xbb\xbf[]")
        self.assertEqual(self.inject("TASK\n", ["scripts/a.py"]), "TASK\n")
        self.assertEqual(self.calls, ["byte order mark"])


class TestChecklistPure(unittest.TestCase):
    """A4: checklist.py is pure - stdlib only, no network, no process, no model, file read only."""

    # Allowlist, not a denylist: any new import (tempfile, sqlite3, logging, imaplib, runpy...) must be reviewed here.
    ALLOWED_IMPORTS = {"fnmatch", "json", "re", "unicodedata", "dataclasses", "pathlib"}
    BANNED_BUILTINS = {"__import__", "eval", "exec", "compile", "breakpoint"}
    BANNED_METHODS = {"system", "popen", "spawnv", "startfile", "write_text", "write_bytes", "unlink", "mkdir", "rename", "touch", "rmdir", "chmod", "symlink_to",
                      "hardlink_to", "link_to", "lchmod", "write", "eval", "exec", "__import__"}

    def setUp(self):
        import ast
        self.tree = ast.parse((REPO / "scripts" / "checklist.py").read_text(encoding="utf-8"))
        self.ast = ast

    def test_imports_are_stdlib_and_offline(self):
        ast, names = self.ast, []
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Import):
                names += [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0, "relative import")
                names.append(node.module)
        self.assertTrue(names)
        for name in names:
            top = name.split(".")[0]
            self.assertIn(top, sys.stdlib_module_names, name)
            self.assertIn(top, self.ALLOWED_IMPORTS, name)

    def test_no_dynamic_import_process_or_write_call(self):
        ast = self.ast
        for node in ast.walk(self.tree):
            if not isinstance(node, ast.Call):
                continue
            f = node.func
            name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""
            banned = self.BANNED_BUILTINS if isinstance(f, ast.Name) else self.BANNED_METHODS  # re.compile is fine
            self.assertNotIn(name, banned, ast.unparse(node)[:80])
            if name == "replace":  # str.replace(old, new) is fine; Path.replace(target) moves a file
                self.assertGreaterEqual(len(node.args), 2, ast.unparse(node)[:80])
            if name == "open":
                pos = 1 if isinstance(f, ast.Name) else 0  # open(path, mode) vs Path.open(mode)
                modes = node.args[pos:pos + 1] + [k.value for k in node.keywords if k.arg == "mode"]
                self.assertEqual(len(modes), 1, ast.unparse(node)[:80])
                self.assertIsInstance(modes[0], ast.Constant)
                self.assertFalse(set(modes[0].value) & set("wax+"), ast.unparse(node)[:80])

    def test_inject_runs_with_network_process_and_writes_blocked(self):
        import builtins
        import socket
        import subprocess
        from unittest import mock

        def boom(*a, **k):
            raise AssertionError(f"checklist touched {a[:1]!r}"[:80])

        real_open = builtins.open

        def read_only_open(file, mode="r", *a, **k):
            if set(mode) & set("wax+"):
                boom(file)
            return real_open(file, mode, *a, **k)

        with tempfile.TemporaryDirectory() as root:
            p = Path(root) / checklist.PATH
            p.parent.mkdir(parents=True)
            p.write_text(json.dumps([OK]), encoding="utf-8")
            before = sorted(Path(root).rglob("*"))
            with mock.patch.object(socket, "socket", boom), mock.patch.object(subprocess, "Popen", boom), \
                    mock.patch.object(builtins, "open", read_only_open), mock.patch.object(os, "system", boom):
                out = checklist.inject(root, "goal", ["scripts/x.py"], boom)
            self.assertIn("CK01: check it", out)
            self.assertEqual(sorted(Path(root).rglob("*")), before)


if __name__ == "__main__":
    unittest.main()
