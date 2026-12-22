"""XLSXEDIT1: edit steps on an injected workbook object. No file, no network, no live data.

The fake below copies the parts of the openpyxl behaviour that matter here: a value starting with "="
turns into a formula, an error code turns into an error cell, asking for a cell creates it, and a cell
inside a merged range cannot be written. Where the real library is installed every edit test runs on it too.
"""

import ast
import types
import unittest
from pathlib import Path
from unittest import mock

from jarvis import xlsx_edit
from jarvis.xlsx_edit import Edited, Refused, apply_steps

try:
    import openpyxl
except ImportError:
    openpyxl = None

ROOT = Path(__file__).resolve().parents[1]


class FakeCell:
    def __init__(self):
        self._value = None
        self.data_type = "n"
        self.number_format = "General"

    @property
    def value(self):
        return self._value

    @value.setter
    def value(self, value):
        self.data_type = "n"
        if type(value) is str:
            self.data_type = "f" if len(value) > 1 and value[0] == "=" else "e" if value == "#N/A" else "s"
        elif type(value) is bool:
            self.data_type = "b"
        self._value = value


class FakeMergedCell:
    number_format = "General"
    data_type = "n"

    @property
    def value(self):
        return None


class FakeSheet:
    def __init__(self, title):
        self.title = title
        self.cells = {}
        self.merged_cells = types.SimpleNamespace(ranges=[])

    @property
    def max_row(self):
        return max((row for row, _ in self.cells), default=1)

    @property
    def max_column(self):
        return max((column for _, column in self.cells), default=1)

    def cell(self, row, column):
        return self.cells.setdefault((row, column), FakeCell())

    def merge_cells(self, start_row, start_column, end_row, end_column):
        self.merged_cells.ranges.append(
            types.SimpleNamespace(min_row=start_row, min_col=start_column, max_row=end_row, max_col=end_column)
        )
        for row in range(start_row, end_row + 1):
            for column in range(start_column, end_column + 1):
                if (row, column) != (start_row, start_column):
                    self.cells[row, column] = FakeMergedCell()


class FakeWorkbook:
    def __init__(self):
        self.worksheets = [FakeSheet("Sheet")]

    @property
    def sheetnames(self):
        return [ws.title for ws in self.worksheets]

    def create_sheet(self, title):
        self.worksheets.append(FakeSheet(title))
        return self.worksheets[-1]


FACTORIES = [FakeWorkbook] + ([openpyxl.Workbook] if openpyxl else [])


def filled(factory=FakeWorkbook):
    """One sheet "Satış": header, two rows with a formula, a number format; last used row 3."""
    wb = factory()
    ws = wb.worksheets[0]
    ws.title = "Satış"
    for row, values in enumerate([["Ad", "Adet", "Toplam"], ["elma", 2, "=B2*10"], ["armut", 3, "=B3*10"]], 1):
        for column, value in enumerate(values, 1):
            ws.cell(row=row, column=column).value = value
    ws.cell(row=2, column=2).number_format = "0.00"
    return wb


def content(wb):
    """Everything that would be saved: value, type and number format of every cell that is not blank."""
    out = {}
    for ws in wb.worksheets:
        for row in range(1, ws.max_row + 1):
            for column in range(1, ws.max_column + 1):
                cell = ws.cell(row=row, column=column)
                if cell.value is not None or cell.number_format != "General":
                    out[ws.title, row, column] = (cell.value, cell.data_type, cell.number_format)
    return wb.sheetnames, out


def put(cell="A1", value=1, sheet="Satış"):
    return {"op": "set_cell", "sheet": sheet, "cell": cell, "value": value}


def append(rows, sheet="Satış"):
    return {"op": "append_rows", "sheet": sheet, "rows": rows}


def add(name):
    return {"op": "add_sheet", "name": name}


class RefusalTests(unittest.TestCase):
    def refused(self, reason, *steps, make=filled):
        """The last step is refused with reason, and a good step before it left no trace."""
        wb = make()
        before = content(wb)
        self.assertEqual(apply_steps(wb, [put("B2", 99), *steps]), Refused(reason))
        self.assertEqual(content(wb), before)

    def test_unknown_step_refused(self):
        for op in ("delete_sheet", "SET_CELL", "", None, 1, [], {}):
            with self.subTest(op=op):
                self.refused("unknown_step", {**put(), "op": op})
        self.refused("unknown_step", {})

    def test_unknown_sheet_refused(self):
        for name in ("Yok", "satış", "Satış ", "", None, 1, []):
            with self.subTest(name=name):
                self.refused("unknown_sheet", put(sheet=name))
                self.refused("unknown_sheet", append([[1]], sheet=name))
        self.refused("unknown_sheet", put(sheet="Yeni"), add("Yeni"))

    def test_cell_outside_limits_refused(self):
        for ref in ("A10001", "GS1", "XFD1048576", "ZZZ9999999"):
            with self.subTest(ref=ref):
                self.refused("cell_outside_limits", put(ref))
        self.refused("cell_outside_limits", append([[1] * 201]))
        self.refused("cell_outside_limits", append([[1]] * 9_998))  # rows 4..10001
        self.refused("cell_outside_limits", put("A10000"), append([[1]]))
        self.assertEqual(apply_steps(filled(), [put("GR10000")]), Edited(1))
        self.assertEqual(apply_steps(filled(), [append([[1]] * 9_997)]), Edited(1))
        self.assertEqual(apply_steps(filled(), [append([[1] * 200])]), Edited(1))

    def test_too_many_steps_refused(self):
        wb = filled()
        before = content(wb)
        self.assertEqual(apply_steps(wb, [put()] * 201), Refused("too_many_steps"))
        self.assertEqual(content(wb), before)
        self.assertEqual(apply_steps(wb, [put()] * 200), Edited(200))

    def test_one_bad_step_changes_nothing(self):
        for factory in FACTORIES:
            for place in (0, 1, 3):
                with self.subTest(factory=factory, place=place):
                    wb = filled(factory)
                    before = content(wb)
                    steps = [put("A1", "x"), append([["y"]]), add("Yeni")]
                    steps.insert(place, put("A1", float("nan")))
                    self.assertEqual(apply_steps(wb, steps), Refused("bad_input:value"))
                    self.assertEqual(content(wb), before)

    def test_duplicate_sheet_name_refused(self):
        for name in ("Satış", "SAtış"):
            with self.subTest(name=name):
                self.refused("duplicate_sheet_name", add(name))
        self.refused("duplicate_sheet_name", add("Yeni"), add("yeni"))

    def test_name_of_a_chart_only_sheet_counts_as_taken(self):
        wb = types.SimpleNamespace(sheetnames=["Satış", "Grafik"], worksheets=filled().worksheets)
        self.assertEqual(apply_steps(wb, [add("grafik")]), Refused("duplicate_sheet_name"))
        self.assertEqual(apply_steps(wb, [put(sheet="Grafik")]), Refused("unknown_sheet"))

    def test_bad_sheet_name_refused(self):
        bad = [None, 1, "", "x" * 32, "\U0001f600" * 16, "'a", "a'", "History", "a\x01b", "a\ud800", "_x0041_", "_X0041_"]
        for name in bad + [f"a{char}b" for char in "[]:*?/\\"]:
            with self.subTest(name=ascii(name)):
                self.refused("bad_input:name", add(name))
        self.assertEqual(apply_steps(filled(), [add("x" * 31), add("\U0001f600" * 15)]), Edited(2))

    def test_too_many_sheets_refused(self):
        names = [add(f"S{n}") for n in range(20)]
        self.refused("too_many_sheets", *names)
        self.assertEqual(apply_steps(filled(), names[:19]), Edited(19))

    def test_bad_steps_container_refused(self):
        for steps in (None, "x", 1, {}, {"op": "add_sheet"}, iter([put()]), [], ()):
            with self.subTest(steps=type(steps)):
                self.assertEqual(apply_steps(filled(), steps), Refused("bad_input:steps"))

    def test_bad_step_shape_refused(self):
        class Key(str):
            pass

        class Step(dict):
            pass

        odd_key = {Key(k): v for k, v in put().items()}
        missing = put()
        del missing["value"]
        for step in (None, 1, "x", [put()], Step(put()), odd_key, missing, {**put(), "formula": True}):
            with self.subTest(step=type(step)):
                self.refused("bad_input:step", step)

    def test_bad_cell_reference_refused(self):
        for ref in (None, 1, "", "A", "1", "A0", "A01", "a1", "$A$1", "A1:B2", " A1", "A1\n", "R1C1", "AAAA1", "A١", "A99999999"):
            with self.subTest(ref=ref):
                self.refused("bad_input:cell", put(ref))

    def test_bad_rows_refused(self):
        for rows in (None, "ab", 1, {}, [], [[]], [1], ["ab"], [[1], None], [{"a": 1}]):
            with self.subTest(rows=rows):
                self.refused("bad_input:rows", append(rows))

    def test_merged_cell_refused(self):
        def make(factory=FakeWorkbook):
            wb = filled(factory)
            wb.worksheets[0].merge_cells(start_row=5, start_column=2, end_row=6, end_column=3)
            return wb

        for ref in ("C5", "B6", "C6"):
            with self.subTest(ref=ref):
                self.refused("merged_cell", put(ref), make=make)
        for factory in FACTORIES:
            wb = make(factory)
            steps = [put(ref, "x") for ref in ("B5", "A5", "D5", "B4", "B7")]
            self.assertEqual(apply_steps(wb, steps), Edited(5))
            self.assertEqual(wb.worksheets[0].cell(row=5, column=2).value, "x")

    def test_too_large_sheet_is_not_searched(self):
        wb = filled()
        wb.worksheets[0].cell(row=70_000, column=3)
        self.assertEqual(apply_steps(wb, [append([[1]])]), Refused("sheet_too_large"))

    def test_too_many_cells_refused(self):
        with mock.patch.object(xlsx_edit, "MAX_TOTAL_CELLS", 5):
            self.refused("too_many_cells", append([[1, None], [None, 1]]), put())
            self.assertEqual(apply_steps(filled(), [append([[1, 2], [3, 4]]), put()]), Edited(2))

    def test_too_many_chars_refused(self):
        with mock.patch.object(xlsx_edit, "MAX_TOTAL_CHARS", 10):
            self.refused("too_many_chars", put(value="123456"), append([["12345"]]))
            self.assertEqual(apply_steps(filled(), [put(value="123456"), append([["1234"]])]), Edited(2))

    def test_not_a_workbook_refused(self):
        for wb in (None, 1, "x", object(), types.SimpleNamespace(sheetnames=None, worksheets=[])):
            with self.subTest(wb=type(wb)):
                self.assertEqual(apply_steps(wb, [add("Yeni")]), Refused("bad_input:workbook"))

    def test_broken_write_is_a_typed_refusal_without_detail(self):
        wb = filled()
        with mock.patch.object(FakeSheet, "cell", side_effect=RuntimeError("gizli metin")):
            self.assertEqual(apply_steps(wb, [put()]), Refused("edit_failed"))


class ValueTests(unittest.TestCase):
    def stored(self, value, factory=FakeWorkbook):
        wb = filled(factory)
        self.assertEqual(apply_steps(wb, [put("E9", value)]), Edited(1))
        cell = wb.worksheets[0].cell(row=9, column=5)
        return cell.value, cell.data_type

    def test_bad_value_refused(self):
        class Text(str):
            pass

        bad = [
            float("nan"), float("inf"), float("-inf"), 1.5e308, 2**53 + 1, -(2**53) - 1, 10**400, b"x", [], {}, Text("x"),
            "a\x00", "a\x0b", "\ud800", "\uffff", "x" * 32_768, "\r\n" * 32_767, "_x0041_" + "x" * 32_760,
        ]
        for value in bad:
            with self.subTest(value=ascii(value)[:20]):
                self.assertEqual(apply_steps(filled(), [put(value=value)]), Refused("bad_input:value"))
                self.assertEqual(apply_steps(filled(), [append([[value]])]), Refused("bad_input:value"))

    def test_new_formula_text_stays_text(self):
        for factory in FACTORIES:
            for text in ("=1+1", "=HYPERLINK(\"http://x\")", "=", "+1", "-1", "@x", "#N/A"):
                with self.subTest(factory=factory, text=text):
                    self.assertEqual(self.stored(text, factory), (text, "s"))
            wb = filled(factory)
            self.assertEqual(apply_steps(wb, [append([["=A1"]]), add("Yeni"), put(value="=A1", sheet="Yeni")]), Edited(3))
            self.assertEqual(wb.worksheets[0].cell(row=4, column=1).data_type, "s")
            self.assertEqual(wb.worksheets[1].cell(row=1, column=1).data_type, "s")

    def test_plain_values_are_stored_as_they_are(self):
        for factory in FACTORIES:
            for value, kind in ((True, "b"), (False, "b"), (0, "n"), (2**53, "n"), (-(2**53), "n"), (1.5, "n"), (None, "n")):
                with self.subTest(factory=factory, value=value):
                    stored = self.stored(value, factory)
                    self.assertEqual(stored, (value, kind))
                    self.assertIs(type(stored[0]), type(value))
            self.assertEqual(self.stored("x" * 32_767, factory), ("x" * 32_767, "s"))

    def test_line_breaks_and_escapes(self):
        self.assertEqual(self.stored("a\r\nb\rc\n\td"), ("a\nb\nc\n\td", "s"))
        self.assertEqual(self.stored("_x0041_ _x_"), ("_x005F_x0041_ _x_", "s"))


class EditTests(unittest.TestCase):
    def test_untouched_cells_keep_value_style_and_formula(self):
        for factory in FACTORIES:
            with self.subTest(factory=factory):
                wb = filled(factory)
                names, before = content(wb)
                steps = [put("B2", 7), append([["kiraz", 4]]), add("Not"), put("A1", "not", sheet="Not")]
                self.assertEqual(apply_steps(wb, steps), Edited(4))
                after_names, after = content(wb)
                self.assertEqual(after_names, [*names, "Not"])
                self.assertEqual(before["Satış", 2, 3], ("=B2*10", "f", "General"))
                expected = {
                    **before,
                    ("Satış", 2, 2): (7, "n", "0.00"),  # the edited cell keeps its number format
                    ("Satış", 4, 1): ("kiraz", "s", "General"),
                    ("Satış", 4, 2): (4, "n", "General"),
                    ("Not", 1, 1): ("not", "s", "General"),
                }
                self.assertEqual(after, expected)

    def test_append_goes_after_last_row(self):
        for factory in FACTORIES:
            with self.subTest(factory=factory):
                wb = filled(factory)
                ws = wb.worksheets[0]
                ws.cell(row=50, column=1).number_format = "0.00"  # formatted but empty: not a used row
                self.assertEqual(apply_steps(wb, [append([["a"], [None], ["b", 1]]), append([["c"]])]), Edited(2))
                self.assertEqual([ws.cell(row=row, column=1).value for row in range(3, 9)], ["armut", "a", None, "b", "c", None])
                self.assertEqual(ws.cell(row=6, column=2).value, 1)

    def test_append_on_an_empty_sheet_starts_at_row_one(self):
        for factory in FACTORIES:
            with self.subTest(factory=factory):
                wb = factory()
                steps = [append([["a"]], sheet="Sheet"), add("Yeni"), append([["b"]], sheet="Yeni")]
                self.assertEqual(apply_steps(wb, steps), Edited(3))
                self.assertEqual([ws.cell(row=1, column=1).value for ws in wb.worksheets], ["a", "b"])

    def test_append_goes_after_a_cell_set_in_the_same_call(self):
        wb = filled()
        self.assertEqual(apply_steps(wb, [put("B8", "x"), put("A9", None), append([["y"]])]), Edited(3))
        self.assertEqual(wb.worksheets[0].cell(row=9, column=1).value, "y")

    def test_append_goes_below_a_merged_range(self):
        for factory in FACTORIES:
            with self.subTest(factory=factory):
                wb = filled(factory)
                ws = wb.worksheets[0]
                ws.merge_cells(start_row=3, start_column=1, end_row=6, end_column=1)
                self.assertEqual(apply_steps(wb, [append([["x"]])]), Edited(1))
                self.assertEqual(ws.cell(row=7, column=1).value, "x")

    def test_input_steps_are_not_changed(self):
        steps = (put("A1", "a\r\nb"), append(((1, 2), [3])))
        copy = (put("A1", "a\r\nb"), append(((1, 2), [3])))
        self.assertEqual(apply_steps(filled(), steps), Edited(2))
        self.assertEqual(steps, copy)


class StaticTests(unittest.TestCase):
    def test_module_imports_only_re_and_dataclasses(self):
        tree = ast.parse((ROOT / "jarvis" / "xlsx_edit.py").read_text(encoding="utf-8"))
        found = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                found |= {alias.name for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                found.add(node.module)
        self.assertEqual(found, {"re", "dataclasses"})


if __name__ == "__main__":
    unittest.main()
