import builtins
import importlib.machinery
import importlib.util
import pathlib
import py_compile
import socket
import subprocess
import sys
import tempfile
import tomllib
import types
import unittest
from unittest import mock

from jarvis import studio_deps
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each

ROOT = pathlib.Path(__file__).resolve().parents[1]
KINDS = ("docx", "xlsx", "pptx", "pdf_write", "pdf_view")


def finder(present, origin="site-packages/x/__init__.py", loader=object(), locations=("site-packages/x",)):
    """Fake find_spec: a package-shaped spec (origin, loader, search locations) for names in present, else None."""

    def find(name, package=None):
        if name not in present:
            return None
        return types.SimpleNamespace(origin=origin, loader=loader, submodule_search_locations=locations)

    return find


def patched(present):
    return mock.patch.object(importlib.util, "find_spec", side_effect=finder(present))


def naming(root, word, own):
    """Modules under root/jarvis whose text names word, the module itself left out."""
    return sorted(
        p.relative_to(root).as_posix()
        for p in (root / "jarvis").rglob("*.py")
        if p != own and word in p.read_text(encoding="utf-8", errors="replace")
    )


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


class NamespaceTests(unittest.TestCase):
    """A findable spec that is not the library (no origin) never counts as present."""

    NONE = studio_deps.Probe(False, False, False, False, False)

    def _on_path(self, *dirs, files=()):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = pathlib.Path(tmp.name)
        for d in dirs:
            (root / d).mkdir(parents=True)
        for f in files:
            (root / f).write_text("", encoding="utf-8")
        sys.path.insert(0, tmp.name)
        self.addCleanup(importlib.invalidate_caches)
        self.addCleanup(sys.path.remove, tmp.name)
        importlib.invalidate_caches()
        return root

    def test_origin_none_counts_as_missing(self):
        with mock.patch.object(importlib.util, "find_spec", side_effect=finder(ALL, origin=None)):
            self.assertEqual(studio_deps.probe(), self.NONE)
            for kind in KINDS:
                self.assertIsInstance(studio_deps.require(kind), studio_deps.Refused)

    def test_fake_origin_without_loader_counts_as_missing(self):
        for origin, loader in (("", object()), ("namespace", None), ("site-packages/x/__init__.py", None)):
            with self.subTest(origin=origin, loader=loader):
                with mock.patch.object(
                    importlib.util, "find_spec", side_effect=finder(ALL, origin=origin, loader=loader)
                ):
                    self.assertEqual(studio_deps.probe(), self.NONE)

    def test_spec_without_origin_counts_as_missing(self):
        with mock.patch.object(importlib.util, "find_spec", return_value=object()):
            self.assertEqual(studio_deps.probe(), self.NONE)

    def test_real_empty_folders_are_missing(self):
        names = ("docx", "openpyxl", "pptx")
        before = studio_deps.probe()
        self._on_path(*names)
        for kind, name in zip(("docx", "xlsx", "pptx"), names):
            with self.subTest(kind=kind):
                if not getattr(before, kind):  # library really absent: the empty folder is what find_spec sees
                    self.assertIsNone(importlib.util.find_spec(name).origin)
                    self.assertEqual(studio_deps.require(kind), studio_deps.Refused("studio kurulu değil"))
                self.assertEqual(getattr(studio_deps.probe(), kind), getattr(before, kind))

    def test_real_empty_subfolder_under_package_is_missing(self):
        self._on_path("jv_sd_ns_parent/QtPdf", files=("jv_sd_ns_parent/__init__.py",))
        self.addCleanup(sys.modules.pop, "jv_sd_ns_parent", None)
        with mock.patch.dict(studio_deps.MODULES, {"pdf_view": "jv_sd_ns_parent.QtPdf"}):
            self.assertIsNone(importlib.util.find_spec("jv_sd_ns_parent.QtPdf").origin)
            self.assertEqual(studio_deps.require("pdf_view"), studio_deps.Refused("pdf görüntüleyici yok"))
            self.assertFalse(studio_deps.probe().pdf_view)

    def test_namespace_module_in_sys_modules_is_missing(self):
        fake = types.ModuleType("docx")
        fake.__spec__ = importlib.machinery.ModuleSpec("docx", None, is_package=True)
        with mock.patch.dict(sys.modules, {"docx": fake}):
            self.assertIsNone(importlib.util.find_spec("docx").origin)
            self.assertEqual(studio_deps.require("docx"), studio_deps.Refused("studio kurulu değil"))


STUDIO = (("docx", "docx"), ("xlsx", "openpyxl"), ("pptx", "pptx"))


class SingleFileTests(unittest.TestCase):
    """docx / openpyxl / pptx count only as a package spec; a lone module file of that name is refused."""

    _on_path = NamespaceTests._on_path

    def _real_single(self, write):
        # A lone file at sys.path[0] shadows the library whether or not the studio extra is installed,
        # so refusal is asserted unconditionally; an already imported library is hidden for the test.
        root = self._on_path()
        for _kind, name in STUDIO:
            write(root, name)
        importlib.invalidate_caches()
        with mock.patch.dict(sys.modules):
            for kind, name in STUDIO:
                sys.modules.pop(name, None)
                with self.subTest(kind=kind):
                    spec = importlib.util.find_spec(name)
                    self.assertEqual(pathlib.Path(spec.origin).parent, root)
                    self.assertIsNotNone(spec.loader)
                    self.assertIsNone(spec.submodule_search_locations)
                    self.assertEqual(studio_deps.require(kind), studio_deps.Refused("studio kurulu değil"))
                    self.assertFalse(getattr(studio_deps.probe(), kind))

    def test_real_empty_single_files_are_missing(self):
        self._real_single(lambda root, name: (root / f"{name}.py").write_text("", encoding="utf-8"))

    def test_real_unrelated_single_files_are_missing(self):
        self._real_single(lambda root, name: (root / f"{name}.py").write_text("Document = 1\n", encoding="utf-8"))

    def test_real_sourceless_pyc_files_are_missing(self):
        def write(root, name):
            src = root / f"src_{name}.txt"
            src.write_text("x = 1\n", encoding="utf-8")
            py_compile.compile(str(src), cfile=str(root / f"{name}.pyc"), doraise=True)

        self._real_single(write)

    def test_real_package_folder_counts_as_present(self):
        root = self._on_path("docx", "openpyxl", "pptx", files=("docx/__init__.py", "openpyxl/__init__.py", "pptx/__init__.py"))
        self.assertTrue(root.is_dir())
        p = studio_deps.probe()
        self.assertEqual((p.docx, p.xlsx, p.pptx), (True, True, True))
        for kind, _name in STUDIO:
            self.assertIsNone(studio_deps.require(kind))

    def test_module_shaped_specs_are_missing(self):
        for locations in (None, [], ()):
            with self.subTest(locations=locations):
                for origin in ("site-packages/docx.py", "site-packages/docx.cp313-win_amd64.pyd"):
                    with mock.patch.object(
                        importlib.util, "find_spec", side_effect=finder(ALL, origin=origin, locations=locations)
                    ):
                        self.assertEqual(studio_deps.probe(), studio_deps.Probe(False, False, False, True, True))
                        for kind, _name in STUDIO:
                            self.assertEqual(studio_deps.require(kind), studio_deps.Refused("studio kurulu değil"))

    def test_plain_module_in_sys_modules_is_missing(self):
        for kind, name in STUDIO:
            with self.subTest(kind=kind):
                fake = types.ModuleType(name)
                fake.__spec__ = importlib.machinery.ModuleSpec(name, object(), origin=f"x/{name}.py")
                with mock.patch.dict(sys.modules, {name: fake}):
                    self.assertIsNone(importlib.util.find_spec(name).submodule_search_locations)
                    self.assertEqual(studio_deps.require(kind), studio_deps.Refused("studio kurulu değil"))

    def test_package_in_sys_modules_counts_as_present(self):
        fake = types.ModuleType("docx")
        fake.__spec__ = importlib.machinery.ModuleSpec("docx", object(), origin="x/docx/__init__.py", is_package=True)
        fake.__spec__.submodule_search_locations.append("x/docx")
        with mock.patch.dict(sys.modules, {"docx": fake}):
            self.assertIsNone(studio_deps.require("docx"))

    def test_pyside_submodules_need_no_search_locations(self):
        with mock.patch.object(importlib.util, "find_spec", side_effect=finder(ALL, locations=None)):
            self.assertIsNone(studio_deps.require("pdf_write"))
            self.assertIsNone(studio_deps.require("pdf_view"))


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

    def test_only_the_producers_and_brain_out_use_it(self):
        users = sorted(
            p.relative_to(ROOT).as_posix()
            for p in (ROOT / "jarvis").rglob("*.py")
            if p != ROOT / "jarvis" / "studio_deps.py" and "studio_deps" in p.read_text(encoding="utf-8", errors="replace")
        )
        producers = {"jarvis/studio_docx.py", "jarvis/studio_xlsx.py", "jarvis/studio_pptx.py", "jarvis/studio_pdf.py"}
        self.assertEqual(sorted(set(users) - producers), ["jarvis/brain_out.py"], users)
        forbidden = [
            u for u in users
            if u.endswith("/service_host.py") or "/face_shell/" in u or "/face/" in u or u.split("/")[-1].startswith("talk_")
        ]
        self.assertEqual(forbidden, [])

    def assert_docx_users_pinned(self, root):
        own = root / "jarvis" / "studio_docx.py"
        self.assertTrue(own.is_file())
        self.assertEqual(naming(root, "studio_docx", own), ["jarvis/brain_out.py", "jarvis/studio_pdf.py"])

    def test_only_brain_out_and_the_pdf_producer_use_the_docx_producer(self):
        self.assert_docx_users_pinned(ROOT)

    def test_an_unlisted_module_naming_the_docx_producer_fails_the_pin(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / "jarvis" / "face").mkdir(parents=True)
            for name in ("studio_docx", "brain_out", "studio_pdf"):
                (root / "jarvis" / f"{name}.py").write_text("from jarvis import studio_docx\n", encoding="utf-8")
            self.assert_docx_users_pinned(root)  # the listed users alone pass
            for name in ("studio_other.py", "face/studio_pdf.py"):
                extra = root / "jarvis" / name
                with self.subTest(name=name):
                    extra.write_text("from jarvis import studio_docx\n", encoding="utf-8")
                    with self.assertRaises(self.failureException):
                        self.assert_docx_users_pinned(root)
                    extra.unlink()

    def test_nothing_in_jarvis_uses_the_pdf_producer_yet(self):
        own = ROOT / "jarvis" / "studio_pdf.py"  # PDFLAND1 lands it unwired
        self.assertTrue(own.is_file())
        self.assertEqual(naming(ROOT, "studio_pdf", own), ["jarvis/brain_out.py"])  # OFFICEOUT1: the one user


if __name__ == "__main__":
    unittest.main()
