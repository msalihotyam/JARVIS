import builtins
import importlib.util
import pathlib
import socket
import subprocess
import sys
import tomllib
import unittest
from unittest import mock

from jarvis import studio_deps
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each

ROOT = pathlib.Path(__file__).resolve().parents[1]
KINDS = ("docx", "xlsx", "pptx", "pdf_write", "pdf_view")


def finder(present):
    """Fake find_spec: a spec for names in present, None otherwise."""

    def find(name, package=None):
        return object() if name in present else None

    return find


def patched(present):
    return mock.patch.object(importlib.util, "find_spec", side_effect=finder(present))


ALL = set(studio_deps.MODULES.values())


class PyprojectTests(unittest.TestCase):
    def setUp(self):
        with open(ROOT / "pyproject.toml", "rb") as fh:
            self.project = tomllib.load(fh)["project"]

    def test_studio_extra_lower_bounds(self):
        self.assertEqual(
            self.project["optional-dependencies"]["studio"],
            ["python-docx>=1.1", "openpyxl>=3.1", "python-pptx>=1.0"],
        )

    def test_core_and_ui_unchanged(self):
        self.assertEqual(self.project["dependencies"], [])
        self.assertEqual(self.project["optional-dependencies"]["ui"], ["PySide6>=6.11"])

    def test_uv_lock_not_tracked(self):
        out = subprocess.run(
            ["git", "ls-files", "uv.lock"], cwd=ROOT, capture_output=True, text=True, check=True
        ).stdout
        self.assertEqual(out.strip(), "")


class ProbeTests(unittest.TestCase):
    def test_all_present(self):
        with patched(ALL):
            self.assertEqual(studio_deps.probe(), studio_deps.Probe(True, True, True, True, True))

    def test_without_studio_extra(self):
        with patched({"PySide6.QtGui"}):
            p = studio_deps.probe()
        self.assertEqual(p, studio_deps.Probe(False, False, False, True, False))

    def test_names_each_kind_and_module(self):
        self.assertEqual(tuple(studio_deps.MODULES), KINDS)
        self.assertEqual(studio_deps.MODULES["pdf_write"], "PySide6.QtGui")
        self.assertEqual(studio_deps.MODULES["pdf_view"], "PySide6.QtPdf")
        for kind in KINDS:
            with self.subTest(kind=kind), patched({studio_deps.MODULES[kind]}):
                self.assertEqual([k for k in KINDS if getattr(studio_deps.probe(), k)], [kind])

    def test_result_frozen(self):
        with patched(set()):
            p = studio_deps.probe()
        with self.assertRaises(Exception):
            p.docx = True

    def test_find_spec_errors_count_as_missing(self):
        for exc in (ImportError("x"), ModuleNotFoundError("x"), ValueError("x"), OSError("dll")):
            with self.subTest(exc=type(exc).__name__):
                with mock.patch.object(importlib.util, "find_spec", side_effect=exc):
                    self.assertEqual(studio_deps.probe(), studio_deps.Probe(False, False, False, False, False))
                    for kind in KINDS:
                        self.assertIsInstance(studio_deps.require(kind), studio_deps.Refused)

    def test_real_find_spec_returns_bools(self):
        p = studio_deps.probe()
        for kind in KINDS:
            self.assertIs(type(getattr(p, kind)), bool)


class RequireTests(unittest.TestCase):
    def test_available_returns_none(self):
        with patched(ALL):
            for kind in KINDS:
                self.assertIsNone(studio_deps.require(kind))

    def test_studio_missing(self):
        with patched({"PySide6.QtGui", "PySide6.QtPdf"}):
            for kind in ("docx", "xlsx", "pptx"):
                self.assertEqual(studio_deps.require(kind), studio_deps.Refused("studio kurulu değil"))

    def test_pdf_view_missing(self):
        with patched(ALL - {"PySide6.QtPdf"}):
            self.assertEqual(studio_deps.require("pdf_view"), studio_deps.Refused("pdf görüntüleyici yok"))
            self.assertIsNone(studio_deps.require("pdf_write"))

    def test_pdf_write_missing(self):
        with patched(set()):
            self.assertEqual(studio_deps.require("pdf_write"), studio_deps.Refused("pdf yazıcı yok"))

    def test_bad_kind(self):
        bad = HOSTILE_TEXT + HOSTILE_NUMBERS + ("", "DOCX", "docx ", "pdf", ["docx"], {"docx": 1}, b"docx")

        def check(value):
            with patched(ALL):
                self.assertEqual(studio_deps.require(value), studio_deps.Refused("bad_kind"))

        each(self, bad, check)

    def test_refused_frozen(self):
        with self.assertRaises(Exception):
            studio_deps.Refused("x").reason = "y"


class IsolationTests(unittest.TestCase):
    def _forbid(self, *_a, **_k):
        raise AssertionError("forbidden call")

    def test_no_import_install_subprocess_network_or_open(self):
        before = set(sys.modules)
        with patched(ALL), \
                mock.patch.object(subprocess, "Popen", side_effect=self._forbid), \
                mock.patch.object(socket, "socket", side_effect=self._forbid), \
                mock.patch.object(builtins, "open", side_effect=self._forbid):
            studio_deps.probe()
            for kind in KINDS:
                studio_deps.require(kind)
        self.assertEqual(set(sys.modules) - before, set())

    def test_source_has_no_side_channels(self):
        src = (ROOT / "jarvis" / "studio_deps.py").read_text(encoding="utf-8")
        for word in ("subprocess", "pip", "socket", "urllib", "import_module", "__import__", "open(", "jarvis.db"):
            self.assertNotIn(word, src)

    def test_nothing_in_app_imports_it_yet(self):
        users = [
            str(p.relative_to(ROOT))
            for p in (ROOT / "jarvis").rglob("*.py")
            if p.name != "studio_deps.py" and "studio_deps" in p.read_text(encoding="utf-8", errors="replace")
        ]
        self.assertEqual(users, [])


if __name__ == "__main__":
    unittest.main()
