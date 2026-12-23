"""XLSXREAL1: acceptance with the real openpyxl: create, open again, check values and widths.

Without openpyxl every test here is a unittest skip that says NOT PROVEN. The runner accepts exactly
these skips by name (ALLOWED_SKIPS in scripts/test_parallel.py) and prints each of them, so a run
without the library never reads as a proven acceptance.
"""

import io
import unittest

from jarvis.studio_deps import Refused
from jarvis.studio_xlsx import load_xlsx, render_xlsx

try:  # the tests' own probe, independent of the producer's studio_deps
    import openpyxl.workbook  # a submodule: an empty folder called openpyxl is not the library
except ImportError:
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


if __name__ == "__main__":
    unittest.main()
