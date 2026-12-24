"""XLSXEDIT1: edit steps on an injected workbook object. No file, no network, no live data.

The fake below copies the parts of the openpyxl behaviour that matter here: a value starting with "="
turns into a formula, an error code turns into an error cell, asking for a cell creates it, and a cell
inside a merged range cannot be written. Where the real library is installed every edit test runs on it too.
"""

import ast
import datetime
import io
import itertools
import os
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from jarvis import xlsx_edit
from jarvis.xlsx_edit import Edited, Refused, apply_steps

try:
    import openpyxl
    if not any(os.listdir(folder) for folder in openpyxl.__path__):  # an empty folder is not the library
        raise ModuleNotFoundError("only an empty openpyxl folder", name="openpyxl")
    from openpyxl.worksheet.formula import ArrayFormula, DataTableFormula
    from openpyxl.worksheet.table import Table
except ModuleNotFoundError as error:
    if error.name != "openpyxl":  # installed but broken: an error, never a skip
        raise
    openpyxl = None

ROOT = Path(__file__).resolve().parents[1]


class FakeCell:
    def __init__(self):
        self._value = None
        self.data_type = "n"
        self.number_format = "General"
        self.hyperlink = None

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
    hyperlink = None

    @property
    def value(self):
        return None


class FakeSheet:
    def __init__(self, title):
        self.title = title
        self._cells = {}
        self.tables = {}
        self.merged_cells = types.SimpleNamespace(ranges=[])

    @property
    def max_row(self):
        return max((row for row, _ in self._cells), default=1)

    @property
    def max_column(self):
        return max((column for _, column in self._cells), default=1)

    def cell(self, row, column):
        return self._cells.setdefault((row, column), FakeCell())

    def merge_cells(self, start_row, start_column, end_row, end_column):
        self.merged_cells.ranges.append(
            types.SimpleNamespace(min_row=start_row, min_col=start_column, max_row=end_row, max_col=end_column)
        )
        for row in range(start_row, end_row + 1):
            for column in range(start_column, end_column + 1):
                if (row, column) != (start_row, start_column):
                    self._cells[row, column] = FakeMergedCell()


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
                    value = getattr(cell.value, "__dict__", cell.value)  # formula objects compare by identity
                    out[ws.title, row, column] = (value, cell.data_type, cell.number_format)
    return wb.sheetnames, out


def keys(wb):
    """The cells that exist in memory, blank ones too; taken without creating any."""
    return [set(ws._cells) for ws in wb.worksheets]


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
        cells = keys(wb)
        self.assertEqual(apply_steps(wb, [put("B2", 99), *steps]), Refused(reason))
        self.assertEqual(keys(wb), cells)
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
        bad += ["a\nb", "a\rb", "\t", "a\t", " ", "   ", "\u00a0"]
        for name in bad + [f"a{char}b" for char in "[]:*?/\\"]:
            with self.subTest(name=ascii(name)):
                self.refused("bad_input:name", add(name))
        self.assertEqual(apply_steps(filled(), [add("x" * 31), add("\U0001f600" * 15)]), Edited(2))

    def test_too_many_sheets_refused(self):
        names = [add(f"S{n}") for n in range(20)]
        self.refused("too_many_sheets", *names)
        self.assertEqual(apply_steps(filled(), names[:19]), Edited(19))

    def test_sheet_names_equal_when_casefolded_count_twice(self):
        wb = FakeWorkbook()
        for name in ["Stra\u00dfe", "STRASSE"] + [f"S{n}" for n in range(17)]:
            wb.create_sheet(title=name)
        self.assertEqual(len(wb.sheetnames), 20)
        self.assertEqual(apply_steps(wb, [add("Yeni")]), Refused("too_many_sheets"))
        wb.worksheets.pop()
        self.assertEqual(apply_steps(wb, [add("Yeni")]), Edited(1))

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
        def make():
            wb = filled()
            wb.create_sheet(title="Yeni").cell(row=1, column=1)
            return wb

        with mock.patch.object(xlsx_edit, "MAX_SCAN", 8):  # "Satış" has 9 cells
            self.assertEqual(apply_steps(make(), [append([[1]])]), Refused("sheet_too_large"))
            self.assertEqual(apply_steps(make(), [put()]), Refused("sheet_too_large"))
        with mock.patch.object(xlsx_edit, "MAX_SCAN", 9):  # the bound holds for all sheets of one call
            self.refused("sheet_too_large", append([[1]], sheet="Yeni"), make=make)
            self.assertEqual(apply_steps(make(), [put(), append([[1]]), put()]), Edited(3))

    def test_far_formatted_cell_costs_no_new_cells(self):
        for factory in FACTORIES:
            with self.subTest(factory=factory):
                wb = factory()
                ws = wb.worksheets[0]
                ws.cell(row=70_000, column=200).number_format = "0.00"
                self.assertEqual(apply_steps(wb, [append([[1]], sheet="Sheet")]), Edited(1))
                self.assertEqual(keys(wb), [{(1, 1), (70_000, 200)}])

    def test_too_many_cells_refused(self):
        with mock.patch.object(xlsx_edit, "MAX_TOTAL_CELLS", 5):
            self.refused("too_many_cells", append([[1, None], [None, 1]]), put())
            self.assertEqual(apply_steps(filled(), [append([[1, 2], [3, 4]]), put()]), Edited(2))

    def test_too_many_chars_refused(self):
        with mock.patch.object(xlsx_edit, "MAX_TOTAL_CHARS", 10):
            self.refused("too_many_chars", put(value="123456"), append([["12345"]]))
            self.assertEqual(apply_steps(filled(), [put(value="123456"), append([["1234"]])]), Edited(2))
            self.refused("too_many_chars", put(value="\U0001f600" * 6))  # 12 UTF-16 units

    def test_not_a_workbook_refused(self):
        for wb in (None, 1, "x", object(), types.SimpleNamespace(sheetnames=None, worksheets=[])):
            with self.subTest(wb=type(wb)):
                self.assertEqual(apply_steps(wb, [add("Yeni")]), Refused("bad_input:workbook"))

    def test_streaming_workbook_refused_before_any_write(self):
        for mode in ("read_only", "write_only"):
            with self.subTest(mode=mode):
                wb = filled()
                setattr(wb, mode, True)
                self.assertEqual(apply_steps(wb, [add("Yeni")]), Refused("bad_input:workbook"))
                self.assertEqual(wb.sheetnames, ["Satış"])

    def test_workbook_loaded_without_formulas_refused(self):
        wb = filled()
        wb.data_only = True
        self.assertEqual(apply_steps(wb, [put()]), Refused("bad_input:workbook"))
        wb.data_only = False
        self.assertEqual(apply_steps(wb, [put()]), Edited(1))

    def formatted(self, number_format, count=1):
        wb = filled()
        for column in range(1, count + 1):
            wb.worksheets[0].cell(row=4, column=column).number_format = number_format
        return wb

    def test_too_long_number_format_refused(self):
        for text in ("0" * 256, "[" * 10_000, "yyyy" + " " * 252):
            with self.subTest(text=text[:5]):
                self.refused("number_format_too_long", put("A4", 4_000_000), make=lambda: self.formatted(text))
                self.refused("number_format_too_long", append([[4_000_000]]), make=lambda: self.formatted(text))
        self.assertEqual(apply_steps(self.formatted("0" * 255), [put("A4", 4_000_000)]), Edited(1))
        self.refused("number_outside_dates", put("A4", 4_000_000), make=lambda: self.formatted("y" + "0" * 254))

    def default_format(self, number_format, factory=FakeWorkbook):
        """A book whose cells without a style have this format; a built-in one is given by its number."""
        wb = filled(factory)
        custom = type(number_format) is str
        style = types.SimpleNamespace(numFmtId=164 if custom else number_format)
        if factory is FakeWorkbook:
            wb._cell_styles, wb._number_formats = [style], []
        else:
            wb._cell_styles[0].numFmtId = style.numFmtId
        if custom:
            wb._number_formats.insert(0, number_format)
        return wb

    def test_bad_date_in_missing_cell_refused(self):
        for factory in FACTORIES:
            for number_format in (14, 22, 45, 47, "yyyy-mm-dd", "[h]:mm"):
                def make():
                    return self.default_format(number_format, factory)

                for value in (4_000_000, 2_958_466.0, -4_000_000):
                    with self.subTest(factory=factory.__name__, number_format=number_format, value=value):
                        self.refused("number_outside_dates", put("A9", value), make=make)
                        self.refused("number_outside_dates", append([["x", value]]), make=make)
                        self.refused("number_outside_dates", add("Yeni"), put("C3", value, "Yeni"), make=make)
                        self.refused("number_outside_dates", add("Yeni"), append([[value]], "Yeni"), make=make)
                wb = make()
                good = [put("A9", 2_958_465), append([[1, "4000000", True, None]])]
                self.assertEqual(apply_steps(wb, good), Edited(2))
        for number_format in (0, 2, 13, 23, 44, 48, 49, "0.00", '0 "adet/yd"'):  # no date: any number is fine
            with self.subTest(number_format=number_format):
                wb = self.default_format(number_format)
                self.assertEqual(apply_steps(wb, [put("A9", 4_000_000), append([[4_000_000]])]), Edited(2))
        self.refused("number_format_too_long", put("A9", 4_000_000), make=lambda: self.default_format("y" * 256))

    def test_builtin_east_asian_dates(self):
        """Built-in formats 27-36 and 50-58 show a date; the library knows no text for them."""
        def styled(number):
            wb = filled(FakeWorkbook)
            cell = wb.worksheets[0].cell(row=4, column=1)
            cell.number_format, cell._style = "General", types.SimpleNamespace(numFmtId=number)
            return wb

        for number in (*range(27, 37), *range(50, 59)):
            with self.subTest(number=number):
                for factory in FACTORIES:
                    self.refused("number_outside_dates", put("A9", 4_000_000),
                                 make=lambda: self.default_format(number, factory))
                self.refused("number_outside_dates", put("A4", 4_000_000), make=lambda: styled(number))
                self.assertEqual(apply_steps(styled(number), [put("A4", 45_000)]), Edited(1))
        for number in (0, 23, 26, 37, 44, 48, 49, 59, 163):  # the neighbours are no dates
            with self.subTest(number=number):
                self.assertEqual(apply_steps(self.default_format(number), [put("A9", 4_000_000)]), Edited(1))
                self.assertEqual(apply_steps(styled(number), [put("A4", 4_000_000)]), Edited(1))

    def test_bad_default_format_is_a_typed_refusal(self):
        wb = self.default_format("yyyy")
        wb._number_formats.clear()
        before = content(wb), keys(wb)
        self.assertEqual(apply_steps(wb, [put("A9", 4_000_000)]), Refused("bad_input:workbook"))
        self.assertEqual((content(wb), keys(wb)), before)

    def test_book_without_styles_has_no_date_default(self):
        for styles in ([], None):
            with self.subTest(styles=styles):
                wb = self.default_format(14)
                wb._cell_styles = styles
                self.assertEqual(apply_steps(wb, [put("A9", 4_000_000)]), Edited(1))

    def test_bad_date_in_unstyled_cell_refused(self):
        wb = self.default_format(14)
        cell = wb.worksheets[0].cell(row=9, column=1)
        cell.has_style = False  # made in memory: says General, but is saved without a style
        self.assertEqual(apply_steps(wb, [put("A9", 4_000_000)]), Refused("number_outside_dates"))
        cell.has_style = True
        self.assertEqual(apply_steps(wb, [put("A9", 4_000_000)]), Edited(1))

    def test_1904_book_first_date(self):
        for epoch, first in ((None, -693_593), (datetime.datetime(1904, 1, 1), -695_055)):
            def make():
                wb = self.formatted("yyyy-mm-dd")
                wb.epoch = epoch
                return wb

            with self.subTest(epoch=epoch):
                for value in (first - 1, first - 0.5):
                    self.refused("number_outside_dates", put("A4", value), make=make)
                    self.refused("number_outside_dates", append([[value]]), make=make)
                self.assertEqual(apply_steps(make(), [put("A4", first)]), Edited(1))

    def test_each_number_format_is_classified_once(self):
        wb = self.formatted("0.00", 150)
        wb.worksheets[0].cell(row=4, column=150).number_format = "0.000"
        with mock.patch.object(xlsx_edit, "_is_date_format", wraps=xlsx_edit._is_date_format) as classify:
            self.assertEqual(apply_steps(wb, [append([[4_000_000] * 150]), put("A4", 4_000_001)]), Edited(2))
        self.assertEqual([call.args[0] for call in classify.call_args_list], ["0.00", "0.000"])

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
            "\U0001f600" * 32_767, "\U0001f600" * 16_384,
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
            for text in ("x" * 32_767, "\U0001f600" * 16_383 + "x"):
                self.assertEqual(self.stored(text, factory), (text, "s"))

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

    def test_cleared_cell_gives_its_row_back(self):
        cases = [
            ([put("A10", 1), put("A10", None)], 4),
            ([put("A10", 1), put("B10", 1), put("A10", None)], 11),
            ([put("A10", 1), put("A10", 2), put("A10", None), put("A10", None)], 4),
            ([put("A10", 1), put("A10", None), put("A10", 1)], 11),
            ([put("A3", None), put("B3", None), put("C3", None)], 3),
            ([put("A3", None), put("B3", None)], 4),
            ([append([["x"], [None]])], 6),  # an appended blank row keeps its place
            ([append([["x"]]), put("A4", None)], 4),  # an appended row that is cleared again does not
            ([append([["x"], ["y"]]), put("A5", None)], 5),
            ([append([["x", "y"]]), put("A4", None)], 5),
            ([append([["x"], [None, None]]), put("A4", None)], 6),
            ([append([[None], ["x"]]), put("A5", None)], 5),
            ([append([[None]]), append([["x"]]), put("A5", None)], 5),
        ]
        for factory in FACTORIES:
            for steps, row in cases:
                with self.subTest(factory=factory, steps=steps):
                    wb = filled(factory)
                    self.assertEqual(apply_steps(wb, [*steps, append([["son"]])]), Edited(len(steps) + 1))
                    self.assertEqual(wb.worksheets[0].cell(row=row, column=1).value, "son")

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


@unittest.skipIf(openpyxl is None,
                 "NOT PROVEN: openpyxl is not installed in this Python; the real-library checks did not run")
class ReloadTests(unittest.TestCase):
    """Real library only: what a user would find in the saved file."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        count = iter(range(1000))

        def temporary_file(suffix=""):  # the suite forbids the opener that the library's own temp file uses
            path = os.path.join(folder.name, f"part{next(count)}{suffix}")
            openpyxl.worksheet._writer.ALL_TEMP_FILES.append(path)  # the library removes it from here again
            return path

        patch = mock.patch("openpyxl.worksheet._writer.create_temporary_file", temporary_file)
        patch.start()
        self.addCleanup(patch.stop)

    def reload(self, wb):
        data = io.BytesIO()
        wb.save(data)
        data.seek(0)
        return openpyxl.load_workbook(data)

    def book(self, fill):
        wb = openpyxl.Workbook()
        wb.active.title = "Satış"
        fill(wb.active)
        return self.reload(wb)

    def refused(self, reason, wb, *steps):
        cells, before = keys(wb), content(self.reload(wb))
        self.assertEqual(apply_steps(wb, list(steps)), Refused(reason))
        self.assertEqual(keys(wb), cells)
        self.assertEqual(content(self.reload(wb)), before)

    def table(self, header=1, totals=None):
        def fill(ws):
            for row in (["Item", "Adet"], ["elma", 1], ["Toplam", 1]):
                ws.append(row)
            table = Table(displayName="T1", ref="A1:B3", headerRowCount=header, totalsRowCount=totals)
            table._initialise_columns()
            for column, name in zip(table.tableColumns, ("Item", "Adet")):
                column.name = name
            ws.add_table(table)

        return self.book(fill)

    def test_table_header_and_totals_row_refused(self):
        for value in ("Price", 5, None):
            with self.subTest(value=value):
                self.refused("table_header_or_total_cell", self.table(), put("A1", value))
        self.refused("table_header_or_total_cell", self.table(totals=1), put("B3", 9))
        wb = self.table()
        self.assertEqual(apply_steps(wb, [put("A2", "armut"), put("B3", 9), put("C1", "x")]), Edited(3))
        again = self.reload(wb).active
        self.assertEqual([again["A1"].value, again["A2"].value, again["B3"].value], ["Item", "armut", 9])
        self.assertEqual([c.name for c in again.tables["T1"].tableColumns], ["Item", "Adet"])

    def test_table_without_header_row_can_be_edited(self):
        wb = self.table(header=0)
        self.assertEqual(apply_steps(wb, [put("A1", "Price")]), Edited(1))
        self.assertEqual(self.reload(wb).active["A1"].value, "Price")

    def test_append_goes_below_a_blank_table_header(self):
        def fill(ws):
            ws.add_table(Table(displayName="T1", ref="A4:B6"))
            ws.tables["T1"]._initialise_columns()

        wb = openpyxl.Workbook()
        fill(wb.active)
        self.assertEqual(apply_steps(wb, [append([["x"]], sheet="Sheet")]), Edited(1))
        self.assertEqual(wb.active["A5"].value, "x")

    def array(self, ref="A1:A2", kind="array"):
        def fill(ws):
            ws["C1"] = 1
            formula = ArrayFormula(ref, "=C1:C2") if kind == "array" else DataTableFormula(ref=ref, r1="C1", dt2D=False)
            ws[ref.split(":")[0].replace("$", "")] = formula

        return self.book(fill)

    def test_array_formula_range_refused(self):
        for kind in ("array", "table"):
            for ref in ("A1", "A2"):
                for value in (5, None):
                    with self.subTest(kind=kind, ref=ref, value=value):
                        self.refused("array_formula_cell", self.array(kind=kind), put(ref, value))
        wb = self.array()
        self.assertEqual(apply_steps(wb, [append([[99]]), put("B2", 1)]), Edited(2))
        again = self.reload(wb).active
        self.assertEqual([again["A1"].value.ref, again["A2"].value, again["A3"].value], ["A1:A2", None, 99])

    def test_array_formula_of_one_cell_can_be_replaced(self):
        for ref in ("A1", "A1:A1"):
            wb = self.array(ref)
            self.assertEqual(apply_steps(wb, [put("A1", 5)]), Edited(1))
            self.assertEqual(self.reload(wb).active["A1"].value, 5)

    def test_unreadable_array_range_refused(self):
        wb = openpyxl.Workbook()
        wb.active["A1"] = ArrayFormula("A1:A2 C1", "=1")
        self.assertEqual(apply_steps(wb, [put("B9", sheet="Sheet")]), Refused("bad_input:workbook"))

    def test_reversed_range_refused(self):
        for ref in ("B2:A1", "A2:A1", "B1:A1", "B1:A2", "A2:B1", "$B$2:$A$1", "AA1:Z1", "A10:A9"):
            with self.subTest(ref=ref):
                wb = openpyxl.Workbook()
                wb.active["A1"] = ArrayFormula(ref, "=1")
                self.assertEqual(apply_steps(wb, [put("B2", sheet="Sheet")]), Refused("bad_input:workbook"))
                self.assertIsNone(wb.active["B2"].value)
        wb = self.table()
        wb.active.tables["T1"].ref = "B3:A1"
        self.assertEqual(apply_steps(wb, [put("D9")]), Refused("bad_input:workbook"))

    def test_workbook_loaded_with_values_only_refused(self):
        data = io.BytesIO()
        filled(openpyxl.Workbook).save(data)
        wb = openpyxl.load_workbook(data, data_only=True)
        self.assertEqual(apply_steps(wb, [put("B2", 7)]), Refused("bad_input:workbook"))
        self.assertEqual(wb.active["B2"].value, 2)
        wb = openpyxl.load_workbook(data)
        self.assertEqual(apply_steps(wb, [put("B2", 7)]), Edited(1))
        self.assertEqual(self.reload(wb).active["C2"].value, "=B2*10")

    def test_date_format_answer_equals_the_library(self):
        parts = ['"', "[", "]", "h", "d", "0", "\\", "_", ";", "\n", "[h]", "[Red]"]
        for size in range(5):
            for chosen in itertools.product(parts, repeat=size):
                text = "".join(chosen)
                if xlsx_edit._is_date_format(text) != openpyxl.styles.numbers.is_date_format(text):
                    self.fail(repr(text))

    def test_hyperlink_goes_with_the_old_value(self):
        def fill(ws):
            for ref in ("A1", "A2", "A3"):
                ws[ref] = "posta"
                ws[ref].hyperlink = "mailto:a@example.com"

        wb = self.book(fill)
        self.assertEqual(wb.active["A1"].hyperlink.target, "mailto:a@example.com")
        self.assertEqual(apply_steps(wb, [put("A1", None), put("A2", "b@example.com")]), Edited(2))
        again = self.reload(wb).active
        self.assertEqual([again[ref].value for ref in ("A1", "A2", "A3")], [None, "b@example.com", "posta"])
        self.assertEqual([again[ref].hyperlink is None for ref in ("A1", "A2", "A3")], [True, True, False])

    def test_append_does_not_land_on_a_cell_with_only_a_link(self):
        wb = openpyxl.Workbook()
        wb.active["A3"].hyperlink = "https://example.com"
        wb.active["A3"].value = None
        self.assertEqual(apply_steps(wb, [append([["x"]], sheet="Sheet")]), Edited(1))
        self.assertEqual(wb.active["A4"].value, "x")

    def test_number_outside_the_dates_refused_in_a_date_cell(self):
        def make(number_format, epoch=None):
            wb = openpyxl.Workbook()
            if epoch:
                wb.epoch = epoch
            wb.active.title = "Satış"
            wb.active["A1"].number_format = number_format
            return self.reload(wb)

        for number_format in ("yyyy-mm-dd", "[Red]hh:mm", "[$-41F]d mmmm;@", "[h]:mm"):
            for value in (4_000_000, 2_958_466.0, -4_000_000):
                with self.subTest(number_format=number_format, value=value):
                    self.refused("number_outside_dates", make(number_format), put("A1", value))
                    self.refused("number_outside_dates", make(number_format), append([[value]]))
        for number_format in ("General", "0.00", "[Red]0", '0 "adet/yd"', "0\\d", "0_d"):
            with self.subTest(number_format=number_format):
                wb = make(number_format)
                self.assertEqual(apply_steps(wb, [put("A1", 4_000_000)]), Edited(1))
                self.assertEqual(self.reload(wb).active["A1"].value, 4_000_000)
        old = datetime.datetime(1904, 1, 1)
        for epoch, last in ((None, 2_958_465), (old, 2_957_003)):
            with self.subTest(epoch=epoch):
                wb = make("yyyy-mm-dd", epoch)
                self.refused("number_outside_dates", wb, put("A1", last + 1))
                for value, year in ((last, 9999), (-693_593, 5 if epoch else 1)):
                    self.assertEqual(apply_steps(wb, [put("A1", value)]), Edited(1))
                    self.assertEqual(self.reload(wb).active["A1"].value.year, year)
                for part in (0.5, 0.99999, 0.99999998):
                    self.assertEqual(apply_steps(wb, [put("A1", last + part)]), Edited(1))
                    self.assertEqual(self.reload(wb).active["A1"].value.date(), datetime.date(9999, 12, 31))
                self.refused("number_outside_dates", make("yyyy-mm-dd", epoch), put("A1", last + 0.999999999))
        self.assertEqual(apply_steps(make("yyyy-mm-dd"), [put("A1", "4000000"), put("A1", True), put("A1", None)]), Edited(3))
        for number in (27, 31, 36, 50, 58):  # East Asian built-in dates; the library calls them "General"
            with self.subTest(number=number):
                wb = make("0.00")
                wb.active["A1"]._style.numFmtId = number
                wb = self.reload(wb)
                self.assertEqual(wb.active["A1"]._style.numFmtId, number)
                self.refused("number_outside_dates", wb, put("A1", 4_000_000))
        # a missing cell takes the book's default style; a 1904 book starts at year 1 too
        wb = self.book(lambda ws: None)
        wb._cell_styles[0].numFmtId = 14
        wb = self.reload(wb)
        self.refused("number_outside_dates", wb, put("B2", 4_000_000))
        self.assertEqual(apply_steps(wb, [put("B2", 45_000)]), Edited(1))
        self.refused("number_outside_dates", wb, put("B2", 4_000_000))  # the cell exists now, without a style
        self.assertEqual(self.reload(wb).active["B2"].value.year, 2023)
        wb = self.book(lambda ws: setattr(ws["A1"], "number_format", "yyyy-mm-dd"))
        wb.epoch = datetime.datetime(1904, 1, 1)
        self.assertEqual(apply_steps(wb, [put("A1", -695_055)]), Edited(1))
        self.assertEqual(self.reload(wb).active["A1"].value, datetime.datetime(1, 1, 1))

    def test_streaming_workbooks_refused(self):
        data = io.BytesIO()
        openpyxl.Workbook().save(data)
        reader = openpyxl.load_workbook(data, read_only=True)
        self.addCleanup(reader.close)
        for wb in (reader, openpyxl.Workbook(write_only=True)):
            names = list(wb.sheetnames)
            self.assertEqual(apply_steps(wb, [add("Yeni"), put(sheet="Yeni")]), Refused("bad_input:workbook"))
            self.assertEqual(wb.sheetnames, names)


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
