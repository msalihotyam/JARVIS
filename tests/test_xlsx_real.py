"""XLSXREAL1: acceptance with the real openpyxl: create, open again, check values and widths.

Without openpyxl every test here is a unittest skip that says NOT PROVEN. The runner accepts exactly
these skips by name (ALLOWED_SKIPS in scripts/test_parallel.py) and prints each of them, so a run
without the library never reads as a proven acceptance.
"""

import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from jarvis.studio_deps import Refused
from jarvis.studio_xlsx import load_xlsx, render_xlsx

try:  # the tests' own probe, independent of the producer's studio_deps
    import openpyxl
    if not any(os.listdir(folder) for folder in openpyxl.__path__):  # an empty folder is not the library
        raise ModuleNotFoundError("only an empty openpyxl folder", name="openpyxl")
    import openpyxl.workbook
except ModuleNotFoundError as error:
    if error.name != "openpyxl":  # installed but broken: an error, never a skip
        raise
    openpyxl = None

NOT_PROVEN = "NOT PROVEN: openpyxl is not installed in this Python; the real-library checks did not run"


def typed(book):
    """The names and cells with their types: True == 1 must not pass as equal."""
    return [(s["name"], [[(type(v), v) for v in row] for row in s["rows"]]) for s in book["sheets"]]


@unittest.skipIf(openpyxl is None, NOT_PROVEN)
class RealLibraryTests(unittest.TestCase):
    """Expected values are taken before the call, so a renderer that changes its input cannot hide it."""

    def rendered(self, *sheets):
        data = render_xlsx({"sheets": list(sheets)})
        self.assertIsInstance(data, bytes)
        return data

    def test_formula_text_opens_as_text(self):
        texts = ("=1+1", '=HYPERLINK("http://x")', "+cmd", "-2+3", "@SUM(A1)")
        data = self.rendered({"name": "Data", "rows": [list(texts)]})
        control = openpyxl.Workbook()  # a real formula does read back as "f", so "s" below means text
        control.active["A1"] = texts[0]
        buffer = io.BytesIO()
        control.save(buffer)
        self.assertEqual(openpyxl.load_workbook(buffer).active["A1"].data_type, "f")
        cells = openpyxl.load_workbook(io.BytesIO(data))["Data"][1]
        self.assertEqual([(c.value, c.data_type) for c in cells], [(text, "s") for text in texts])

    def test_created_file_loads_back_equal(self):
        sheets = [{"name": "Satış", "header": True,
                   "rows": [["Ürün", "Adet", "Fiyat", "Var"], ["Çay", 3, 12.5, True],
                            ["İki\nsatır", -7, 0.1, False], ["=1+1", None, 1, "son"]]},
                  {"name": "İkinci", "rows": [["tek"]]}]
        expected = typed({"sheets": sheets})
        data = self.rendered(*sheets)
        loaded = load_xlsx(data)
        self.assertNotIsInstance(loaded, Refused)
        self.assertEqual(typed(loaded), expected)
        cell = openpyxl.load_workbook(io.BytesIO(data))["Satış"]["A4"]  # equal text alone could be a formula
        self.assertEqual((cell.value, cell.data_type), ("=1+1", "s"))

    def test_created_file_has_wide_columns(self):
        data = self.rendered({"name": "Data", "header": True,
                              "rows": [["ad", "açıklama", "not"], ["abcd", "x" * 40, "y" * 100]]})
        columns = openpyxl.load_workbook(io.BytesIO(data))["Data"].column_dimensions
        self.assertEqual([columns[c].width for c in "ABC"], [6, 42, 60])


#: argv: the folder that alone may hold openpyxl, then the test classes. The installed library is out of sight.
CHILD = """
import importlib.machinery, sys, unittest

class Finder:
    @staticmethod
    def find_spec(name, path=None, target=None):
        if name != "openpyxl":
            return None
        spec = importlib.machinery.PathFinder.find_spec(name, [sys.argv[1]])
        if spec is None:
            raise ModuleNotFoundError("No module named 'openpyxl'", name=name)
        return spec

sys.meta_path.insert(0, Finder)
unittest.main(module=None, argv=["child", "-v", *sys.argv[2:]])
"""
#: The classes that need the library, with their number of tests. Never ProbeTests: it would start itself again.
CLASSES = {"tests.test_xlsx_edit.ReloadTests": 13, "tests.test_xlsx_real.RealLibraryTests": 3}


class ProbeTests(unittest.TestCase):
    """Only a missing openpyxl is a skip. Each case is a child process with a made-up openpyxl folder."""

    def child(self, name, files):
        with tempfile.TemporaryDirectory() as folder:
            for path, text in (files or {}).items():
                target = Path(folder, "openpyxl", path)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text, encoding="utf-8")
            if files == {}:
                Path(folder, "openpyxl").mkdir()
            return subprocess.run([sys.executable, "-B", "-c", CHILD, folder, name], text=True, capture_output=True,
                                  cwd=Path(__file__).resolve().parents[1], encoding="utf-8", errors="replace",
                                  timeout=300)

    def test_missing_openpyxl_is_a_skip_with_the_known_reason(self):
        reason = "NOT PROVEN: openpyxl is not installed in this Python; the real-library checks did not run"
        for state, files in (("absent", None), ("empty folder", {})):
            for name, count in CLASSES.items():
                with self.subTest(state, name=name):
                    run = self.child(name, files)
                    self.assertEqual(run.returncode, 0, run.stderr[-2000:])
                    self.assertEqual(run.stderr.count(f"skipped {reason!r}"), count)
                    self.assertIn(f"OK (skipped={count})", run.stderr)

    def test_neg_broken_openpyxl_is_not_a_skip(self):
        for state, files, error in (
                ("dependency missing", {"__init__.py": "import et_xmlfile_gone"}, "No module named 'et_xmlfile_gone'"),
                ("name missing", {"__init__.py": "from openpyxl import gone"}, "cannot import name 'gone'"),
                ("other import error", {"__init__.py": "raise ImportError('DLL load failed', name='openpyxl')"},
                 "DLL load failed"),
                ("submodules missing", {"__init__.py": ""}, "No module named 'openpyxl.work"),
                ("only a leftover file", {"styles.py": ""}, "No module named 'openpyxl.work")):
            for name in CLASSES:
                with self.subTest(state, name=name):
                    run = self.child(name, files)
                    self.assertEqual(run.returncode, 1, run.stderr[-2000:])
                    self.assertIn(error, run.stderr)
                    self.assertIn("FAILED (errors=1)", run.stderr)
                    self.assertNotIn("skipped", run.stderr)


if __name__ == "__main__":
    unittest.main()
