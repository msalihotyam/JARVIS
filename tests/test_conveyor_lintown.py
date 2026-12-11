"""LINTOWN1: a new slice owns exact file paths only (lint_slice, add time); admitted rows stay grandfathered."""
import importlib.util
import os
import tempfile
import types
import unittest
from pathlib import Path

from tests import adversarial

_SPEC = importlib.util.spec_from_file_location(
    "conveyor", Path(__file__).resolve().parents[1] / "scripts" / "conveyor.py")
conveyor = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(conveyor)


class TestLintOwnedPaths(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)  # a temp "main checkout", never the real one
        for d in ("jarvis/face", "dev", "docs/odd.md", "scripts/test_durations.d"):
            (self.root / d).mkdir(parents=True)
        for f in ("jarvis/face/main.qml", "scripts/conveyor.py", "uv.lock", "LICENSE"):
            (self.root / f).write_text("x\n", encoding="utf-8")

    def lint(self, *files, prompt="TASK\n", kind=True):
        """kind=True: the path_kind callback; kind=False: the 4-arg bool call orch_gen and addslices make."""
        return conveyor.lint_slice({"id": "X", "files": list(files), "depends_on": []}, prompt,
                                   lambda p: (self.root / p).exists(), set(),
                                   **({"kind": conveyor.path_kind(self.root)} if kind else {}))

    def refused(self, why, *files, prompt="TASK\n", kind=True):
        got = self.lint(*files, prompt=prompt, kind=kind)
        self.assertIsNotNone(got, files)
        self.assertTrue(got.startswith(f"granted path {files[-1]}"), got)  # the reason names the entry
        self.assertIn(why, got)

    def test_neg1_folder_refused_with_or_without_separator(self):
        for k in (True, False):
            self.refused("ends in a separator", "jarvis/face/", kind=k)
            self.refused("ends in a separator", "jarvis\\face\\", kind=k)
        self.refused("is a folder on main", "jarvis/face")
        self.refused("is a folder on main", "jarvis\\face")
        self.refused("cannot tell a file from a folder", "jarvis/face", kind=False)  # bool-only: fail closed

    def test_neg2_new_package_folder_refused(self):
        for k in (True, False):
            self.refused("without an extension", "jarvis/face/newpkg", prompt="jarvis/face/newpkg (new)\n", kind=k)

    def test_neg3_truncated_and_prefix_suffix_games_refused(self):
        for k in (True, False):
            for f in ("scripts/conveyor.p", "uv.l", "scripts/conveyo", "scripts/conveyor.py.bak",
                      "scripts/conveyor.pyc", "uv.lock.", "scripts/conveyor.py "):
                with self.subTest(f=f, kind=k):
                    self.assertIsNotNone(self.lint(f, prompt=f"{f} (new)\n", kind=k))
                    self.assertIsNotNone(self.lint(f, kind=k))  # unmarked: not on main
            self.refused("without an extension", "scripts/conveyor.p", prompt="scripts/conveyor.p (new)\n", kind=k)
            self.refused("without an extension", "uv.l", prompt="uv.l (new)\n", kind=k)
            self.refused("Win32-trimmed", "scripts/conveyor.py.", kind=k)
            for g in ("scripts/conveyor.p*", "uv.l?ck", "scripts/conveyor.p[y]", "tests/*.py"):
                self.refused("is a glob", g, prompt=f"{g} (new)\n", kind=k)
            self.refused("empty or '.' component", "./scripts/conveyor.py", kind=k)
            self.refused("empty or '.' component", "scripts//conveyor.py", kind=k)
        self.refused("an existing file on main", "scripts/conveyor.py/x.py", prompt="scripts/conveyor.py/x.py (new)\n")

    def test_neg4_new_file_in_new_parent_folders_accepted(self):
        for k in (True, False):
            self.assertIsNone(self.lint("dev/engines/x.py", prompt="dev/engines/x.py (new)\n", kind=k))
            self.assertIsNone(self.lint("brandnew/deep/x.py", prompt="brandnew/deep/x.py (new)\n", kind=k))
            self.assertIsNone(self.lint("dev\\engines\\x.py", prompt="dev/engines/x.py (new)\n", kind=k))

    def test_neg5_existing_extensionless_file_accepted_but_not_as_a_folder(self):
        self.assertIsNone(self.lint("LICENSE"))
        self.refused("LICENSE, an existing file on main", "LICENSE/x.py", prompt="LICENSE/x.py (new)\n")

    def test_acc2_new_file_extension_list_and_folder_named_like_a_file(self):
        for ext in conveyor.OWN_EXTS:
            self.assertIsNone(self.lint(f"dev/a{ext}", prompt=f"dev/a{ext} (new)\n"), ext)
        for ext in (".exe", ".PY", ".pyw", ".d", ".lock", ""):
            self.refused("without an extension", f"dev/a{ext}", prompt=f"dev/a{ext} (new)\n")
        self.refused("is a folder on main", "docs/odd.md", prompt="docs/odd.md (new)\n")
        self.refused("is a folder on main", "docs/odd.md")
        self.assertIsNone(self.lint("scripts/conveyor.py", "jarvis/face/main.qml", "uv.lock"))

    def test_acc5_report_and_duration_record_entries_keep_working(self):
        for k in (True, False):
            self.assertIsNone(self.lint("build/reports/X.md", "build\\reports\\Y.md", kind=k))
            self.assertIsNone(self.lint("scripts/test_durations.d/LINTOWN1.json",
                                        prompt="scripts/test_durations.d/LINTOWN1.json (new)\n", kind=k))
            self.refused("ends in a separator", "build/reports/", kind=k)
        self.refused("not in the main checkout", "build/reports/x/y.md")
        self.refused("is a folder on main", "scripts/test_durations.d")

    def test_input_contract(self):
        long = "dev/" + "a" * 193 + ".py"  # 200 chars: allowed
        self.assertIsNone(self.lint(long, prompt=f"{long} (new)\n"))
        self.assertIn("longer than 200 chars", self.lint("dev/a" + long, prompt=f"dev/a{long} (new)\n"))
        self.assertIn("holds NUL", self.lint("dev/a\x00.py", prompt="dev/a\x00.py (new)\n"))
        for dev in ("con.py", "scripts/NUL.txt", "aux", "dev/com1.json"):
            self.refused("reserved device name", dev, prompt=f"{dev} (new)\n")
        for bad in (None, 5, ["a.py"]):
            self.assertIn("is not a string", self.lint(bad))
        self.assertIsNone(self.lint("scripts\\conveyor.py"))  # "\" normalised to "/"

    def test_hostile_entries_never_raise(self):
        def check(v):
            for f in (v, f"dev/{v}.py", f"{v}/", f"{v}\\x.md"):
                got = self.lint(f, prompt=f"{f} (new)\n")
                self.assertTrue(got is None or got.startswith("granted path"), got)
        adversarial.each(self, adversarial.HOSTILE_PATH_PARTS, check)

    def test_admitted_backlog_row_is_not_relinted_retroactively(self):
        (self.root / "p.md").write_text("TASK\n", encoding="utf-8")
        s = {"id": "OLD1", "files": ["jarvis/face", "jarvis/face/"], "depends_on": [], "prompt": "p.md"}
        me = types.SimpleNamespace(root=self.root, find_report=lambda d: None, guard_lint=lambda s, t: None)
        self.assertIsNone(conveyor.Conveyor.backlog_lint(me, s, {"OLD1"}, []))  # every-round lint: grandfathered
        self.assertIsNotNone(conveyor.lint_slice(s, "TASK\n", lambda p: (self.root / p).exists(), set()))

    def test_path_kind_never_raises(self):
        kind = conveyor.path_kind(self.root)
        self.assertEqual((kind("LICENSE"), kind("jarvis/face"), kind("nope")), ("file", "dir", None))
        self.assertIsNone(kind("a\x00b"))
        self.assertEqual(kind(os.path.join("jarvis", "face", "main.qml")), "file")


if __name__ == "__main__":
    unittest.main()
