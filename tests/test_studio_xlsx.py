"""XLSXOUT1: Excel producer from structured tables, no formulas.

Runs without the studio extra: the refusal path and validation use a patched find_spec, the
code after the lazy import uses a fake openpyxl module. The real round-trip tests take an
in-body branch when openpyxl is not installed and assert the exact studio-missing refusal for the
same input (no skip decorator, no vacuous pass).
"""

import ast
import builtins
import collections
import contextlib
from copy import copy as twin
import datetime
import importlib
import importlib.util
import io
import math
import os
import pathlib
import re
import struct
import sys
import tempfile
import time
import tracemalloc
import types
import unittest
import warnings
import zipfile
import zlib
from unittest import mock
from xml.etree.ElementTree import canonicalize, fromstring

from jarvis import studio_xlsx
from jarvis.studio_deps import STUDIO_MISSING, Refused
from jarvis.studio_xlsx import render_xlsx
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each

ROOT = pathlib.Path(__file__).resolve().parents[1]
MISSING = Refused(STUDIO_MISSING)
# XML 1.0 invalid characters named by the contract
INVALID_CHARS = (
    [chr(c) for c in range(0x00, 0x09)]
    + ["\x0b", "\x0c"]
    + [chr(c) for c in range(0x0E, 0x20)]
    + ["\ud800", "\udbff", "\udc00", "\udfff", "￾", "￿"]
)
BIG = 9.99999999999999e307  # largest accepted magnitude: "%.16g" never rounds it to inf
STORED = {"_x0041_": "_x005F_x0041_", "a_x000D_b": "a_x005F_x000D_b",
          "__x0041__": "__x005F_x0041__", "_x00ff_": "_x005F_x00ff_"}  # openpyxl 3.1 read-back
FORMULA_LIKE = ("=1+1", '=HYPERLINK("http://x")', "+cmd", "-2+3", "@SUM(A1)", "\t=1", "\r=1")


def book(rows=None, name="Data", header=None, **extra):
    sheet = {"name": name, "rows": [["a", 1, 2.5, True, None]] if rows is None else rows}
    if header is not None:
        sheet["header"] = header
    sheet.update(extra)
    return {"sheets": [sheet]}


def finder(present):
    def find(name, package=None):
        if name not in present:
            return None
        return types.SimpleNamespace(origin="site-packages/x/__init__.py", loader=object(),
                                     submodule_search_locations=("site-packages/x",))
    return find


def library(present):
    return mock.patch.object(importlib.util, "find_spec", side_effect=finder(present))


class FakeCell:
    def __init__(self):
        self.data_type = "n"
        self.font = None
        self._value = None

    @property
    def value(self):
        return self._value

    @value.setter
    def value(self, value):  # like openpyxl: a str starting with "=" becomes a formula
        self._value = value
        self.data_type = "f" if type(value) is str and value.startswith("=") else "s"


class FakeSheet:
    def __init__(self, title):
        self.title, self.cells = title, {}
        self.column_dimensions = collections.defaultdict(types.SimpleNamespace)  # auto-creates, like openpyxl

    def cell(self, row, column):
        return self.cells.setdefault((row, column), FakeCell())


class FakeWorkbook:
    saves = 0
    last = None

    def __init__(self):
        self.sheets = [FakeSheet("Sheet")]
        self.properties = types.SimpleNamespace(creator="openpyxl", lastModifiedBy="x")
        FakeWorkbook.last = self

    @property
    def active(self):
        return self.sheets[0]

    def remove(self, ws):
        self.sheets.remove(ws)

    def create_sheet(self, title):
        self.sheets.append(FakeSheet(title))
        return self.sheets[-1]

    def save(self, buffer):  # a real zip whose entry times and core.xml stamp change per save
        FakeWorkbook.saves += 1
        n = FakeWorkbook.saves
        core = ('<cp:coreProperties><dc:creator>%s</dc:creator><cp:lastModifiedBy>x</cp:lastModifiedBy>'
                '<dcterms:created xsi:type="dcterms:W3CDTF">2000-01-01T00:00:00Z</dcterms:created>'
                '<dcterms:modified xsi:type="dcterms:W3CDTF">2026-12-09T10:00:%02dZ</dcterms:modified>'
                '</cp:coreProperties>' % (self.properties.creator, n % 60))
        cells = repr([(ws.title, sorted((k, c.value, c.data_type) for k, c in ws.cells.items()))
                      for ws in self.sheets])
        with zipfile.ZipFile(buffer, "w") as z:
            z.writestr(zipfile.ZipInfo("docProps/core.xml", (2020, 1, 1, 0, 0, n % 30 * 2)), core)
            z.writestr(zipfile.ZipInfo("xl/worksheets/sheet1.xml", (2021, 2, 3, 4, 5, 6)), cells)


class Font:
    def __init__(self, bold=False):
        self.bold = bold


def column_letter(index):  # like openpyxl.utils.get_column_letter: 1 -> "A", 27 -> "AA"
    letters = ""
    while index:
        index, rest = divmod(index - 1, 26)
        letters = chr(65 + rest) + letters
    return letters


def fake_library(workbook=FakeWorkbook, register=None):
    fake = types.ModuleType("openpyxl")
    fake.Workbook = workbook
    styles = types.ModuleType("openpyxl.styles")
    styles.Font = Font
    utils = types.ModuleType("openpyxl.utils")
    utils.get_column_letter = column_letter
    modules = {"openpyxl": fake, "openpyxl.styles": styles, "openpyxl.utils": utils}
    if register is not None:  # like openpyxl.worksheet._writer.ALL_TEMP_FILES
        writer = types.ModuleType("openpyxl.worksheet._writer")
        writer.ALL_TEMP_FILES = register
        package = types.ModuleType("openpyxl.worksheet")
        package._writer = writer
        modules.update({"openpyxl.worksheet": package, "openpyxl.worksheet._writer": writer})
    return mock.patch.dict(sys.modules, modules)


def openpyxl_importable():  # the tests' own probe, independent of the producer's studio_deps
    try:
        import openpyxl  # noqa: F401
    except ImportError:
        return False
    return True


class Key(str):  # a str subclass key: equal and hash-equal to the plain key
    pass


class ContractTests(unittest.TestCase):
    def check(self, value, field):
        with library(set()):
            self.assertEqual(render_xlsx(value), Refused("bad_input:" + field))

    def test_book_and_sheets_shape(self):
        for value in (None, [], "x", {}, {"sheets": [], }, {"sheets": "x"}, {"Sheets": []},
                      {"sheets": [book()["sheets"][0]], "extra": 1}, {"sheets": book()["sheets"] * 21},
                      {"sheets": {"name": "x"}}):
            with self.subTest(value=repr(value)[:60]):
                self.check(value, "sheets")

    def test_sheet_shape_and_unknown_keys(self):
        for sheet in (None, [], {"name": "a"}, {"rows": []}, {"name": "a", "rows": [], "color": 1}):
            with self.subTest(sheet=sheet):
                self.check({"sheets": [sheet]}, "sheet")

    def test_str_subclass_keys_are_refused(self):
        self.check({Key("sheets"): book()["sheets"]}, "sheets")
        for sheet in ({Key("name"): "a", "rows": []}, {"name": "a", Key("rows"): []},
                      {"name": "a", "rows": [], Key("header"): True}):
            with self.subTest(sheet=sheet):
                self.check({"sheets": [sheet]}, "sheet")

    def test_xlsx_string_over_limit_in_utf16_refused(self):
        wide = "\U0001F600"
        # 32767 UTF-16 units is the Excel cell limit; one astral character counts two
        for value in (wide * 16_384, wide * 16_383 + "ab", "\r\n" + wide * 16_384):
            with self.subTest(units=len(value)):
                self.check(book([[value]]), "cell")
        with library(set()):
            self.assertEqual(render_xlsx(book([[wide * 16_383 + "a"]])), MISSING)

    def test_header_must_be_bool(self):
        for header in (1, 0, "true", [], 1.0):
            with self.subTest(header=header):
                self.check(book(header=header), "header")
        with library(set()):
            self.assertEqual(render_xlsx(book(header=None)), MISSING)

    def test_rows_limits(self):
        self.check(book(rows={"a": 1}), "rows")
        self.check(book(rows=[{"a": 1}]), "rows")
        self.check(book(rows=[("a",)]), "rows")
        self.check(book(rows=[[]] * 10_001), "rows")
        self.check(book(rows=[[None] * 201]), "rows")
        with library(set()):
            self.assertEqual(render_xlsx(book(rows=[[None] * 200] * 3)), MISSING)
            self.assertEqual(render_xlsx(book(rows=[])), MISSING)

    def test_cell_types_and_ranges(self):
        for value in (2**53 + 1, -(2**53) - 1, 10**400, float("nan"), float("inf"), float("-inf"),
                      b"x", bytearray(b"x"), ["nested"], {"a": 1}, (1,), 1j, "x" * 32_768,
                      type("S", (str,), {})("x"), type("I", (int,), {})(1), object(),
                      1e308, -1e308, sys.float_info.max, -sys.float_info.max,
                      math.nextafter(BIG, math.inf), math.nextafter(-BIG, -math.inf),
                      "_x0041_" * 4681, "a" * 32_760 + "_x0041_"):  # escaped text over 32767
            with self.subTest(value=repr(value)[:60]):
                self.check(book(rows=[[value]]), "cell")
        with library(set()):
            for value in (2**53, -(2**53), 0, -0.0, BIG, -BIG, 5e-324, True, False, None, "",
                          "x" * 32_767, "_x0041_" * 2520, "\r\n" * 16_383):
                with self.subTest(value=repr(value)[:60]):
                    self.assertEqual(render_xlsx(book(rows=[[value]])), MISSING)

    def test_totals(self):
        self.check(book(rows=[[None] * 200] * 1_001), "too_much")
        self.check(book(rows=[["x" * 32_767] * 62]), "too_much")
        with library(set()):
            self.assertEqual(render_xlsx(book(rows=[[None] * 200] * 1_000)), MISSING)

    def test_validation_runs_before_the_library_probe(self):
        with mock.patch.object(importlib.util, "find_spec") as find:
            self.assertEqual(render_xlsx(book(rows=[[float("nan")]])), Refused("bad_input:cell"))
        find.assert_not_called()


class SheetNameTests(unittest.TestCase):
    def test_excel_rules(self):
        bad = ["", "a" * 32, "'a", "a'", "'", "History", "history", "HISTORY", None, 1, b"a",
               "\U0001d538" * 16, "a" * 30 + "\U0001d538"]  # over 31 UTF-16 units
        bad += ["a%sb" % ch for ch in "[]:*?/\\"]
        with library(set()):
            for name in bad:
                with self.subTest(name=name):
                    self.assertEqual(render_xlsx(book(name=name)), Refused("bad_input:sheet_name"))
            for name in ("a" * 31, "a'b", "Histories", "Veri 1", "\U0001d538" * 15 + "a"):
                with self.subTest(name=name):
                    self.assertEqual(render_xlsx(book(name=name)), MISSING)

    def test_ooxml_escape_shape_refused(self):
        # XLSXOUT1FIX3 F1: Excel decodes "_xHHHH_" in a name, so it is refused, never escaped
        bad = ["_x0041_", "_X0041_", "a_x00E9_b", "a_x00e9_b", "_X00Ff_", "_x005F_", "a__x0041__b",
               "_x0041_x0042_", "Data_x0041_", "_x0041_Data"]
        with library(set()):
            for name in bad:
                with self.subTest(name=name):
                    self.assertEqual(render_xlsx(book(name=name)), Refused("bad_input:sheet_name"))

    def test_near_escape_shapes_accepted(self):
        # regex _[xX][0-9A-Fa-f]{4}_ : exactly four ASCII hex digits between "_x" and "_"
        good = ["_x004_", "_x00411_", "_x00G1_", "_x0041", "x0041_", "_ x0041_",
                "_x００４１_", "＿x0041＿"]
        with library(set()):
            for name in good:
                with self.subTest(name=name):
                    self.assertEqual(render_xlsx(book(name=name)), MISSING)

    def test_legal_names_round_trip(self):
        names = ["Veri 1", "_x004_", "_x00411_"]
        value = {"sheets": [{"name": n, "rows": [["a"]]} for n in names]}
        data = render_xlsx(value)
        if not openpyxl_importable():
            self.assertEqual(data, MISSING)
        else:
            import openpyxl
            self.assertEqual(openpyxl.load_workbook(io.BytesIO(data)).sheetnames, names)

    def test_duplicates_case_insensitive(self):
        sheets = [{"name": "Data", "rows": []}, {"name": "dATA", "rows": []}]
        with library(set()):
            self.assertEqual(render_xlsx({"sheets": sheets}), Refused("bad_input:sheet_name"))


class ControlCharacterTests(unittest.TestCase):
    def test_xml_invalid_characters_in_cells_and_names(self):
        with library(set()):
            for ch in INVALID_CHARS:
                with self.subTest(ch=hex(ord(ch))):
                    self.assertEqual(render_xlsx(book(rows=[["a" + ch]])), Refused("bad_input:cell"))
                    self.assertEqual(render_xlsx(book(name="a" + ch)), Refused("bad_input:sheet_name"))
            for ch in ("\t", "\n", "\r", "\x7f", "\x85", "�"):
                with self.subTest(ch=hex(ord(ch))):
                    self.assertEqual(render_xlsx(book(rows=[[ch + "a"]])), MISSING)


class AdversarialTests(unittest.TestCase):
    def test_hostile_numbers_as_cells(self):
        bad = {repr(float("nan")), repr(float("inf")), repr(float("-inf")), repr(10**400)}

        def check(value):
            want = Refused("bad_input:cell") if repr(value) in bad else MISSING
            self.assertEqual(render_xlsx(book(rows=[[value]])), want)
        with library(set()):
            each(self, HOSTILE_NUMBERS, check)

    def test_hostile_text_as_cells(self):
        def check(value):
            invalid = len(value) > 32_767 or any(ch in INVALID_CHARS for ch in value)
            want = Refused("bad_input:cell") if invalid else MISSING
            self.assertEqual(render_xlsx(book(rows=[[value]])), want)
        with library(set()):
            each(self, HOSTILE_TEXT, check)

    def test_hostile_values_in_every_field_never_raise(self):
        def check(value):
            for candidate in (value, {"sheets": value}, {"sheets": [value]}, book(name=value),
                              book(rows=value), book(rows=[value]), book(header=value)):
                result = render_xlsx(candidate)
                self.assertIsInstance(result, Refused)
                self.assertIn(result.reason.split(":")[0], ("bad_input", STUDIO_MISSING))
        with library(set()):
            each(self, HOSTILE_NUMBERS + HOSTILE_TEXT, check)


class MissingLibraryTests(unittest.TestCase):
    def test_valid_input_refuses_exactly(self):
        with library(set()):
            for value in (book(), book(header=True), book(rows=[list(FORMULA_LIKE)]),
                          {"sheets": [{"name": "S%d" % i, "rows": []} for i in range(20)]}):
                self.assertEqual(render_xlsx(value), MISSING)

    def test_module_imports_without_the_library(self):
        with mock.patch.dict(sys.modules, {"openpyxl": None, "openpyxl.styles": None}):
            spec = importlib.util.find_spec("jarvis.studio_xlsx")
            module = importlib.util.module_from_spec(spec)  # a copy: a reload would give every other test new classes
            spec.loader.exec_module(module)
            self.assertEqual(module.render_xlsx(book(rows=[[float("inf")]])), Refused("bad_input:cell"))
        self.assertNotIn("openpyxl", vars(module))
        self.assertIs(sys.modules["jarvis.studio_xlsx"], studio_xlsx)
        self.assertIs(studio_xlsx.render_xlsx, render_xlsx)  # the shared module is as every test module imported it

    def test_import_error_after_a_present_probe_is_render_failed(self):
        with library({"openpyxl"}), mock.patch.dict(sys.modules, {"openpyxl": None}):
            self.assertEqual(render_xlsx(book()), Refused("render_failed"))


class ColumnWidthTests(unittest.TestCase):  # TGXLSXW1: widths from the longest cell text
    def widths(self, rows, header=True):
        with library({"openpyxl"}), fake_library():
            self.assertIsInstance(render_xlsx(book(rows=rows, header=header)), bytes)
        dims = FakeWorkbook.last.sheets[0].column_dimensions
        return {letter: dim.width for letter, dim in dims.items()}

    def test_neg_empty_column_keeps_default(self):
        # B holds only None and "" (no text), D has no cell at all: neither gets a width
        widths = self.widths([["id", None, "x"], [7, "", None, None]])
        self.assertEqual(widths, {"A": 4, "C": 3})
        self.assertEqual(self.widths([]), {})
        self.assertEqual(self.widths([[None, ""]], header=False), {})

    def test_width_follows_longest_cell(self):
        rows = [["name", "n", "flag", "a much longer header"],
                ["Ada Lovelace", 1234567, True, "x"],
                ["Al", -2.5, False, "line one\r\nthe longest line\rz"]]
        self.assertEqual(self.widths(rows), {"A": 14, "B": 9, "C": 7, "D": 22})
        self.assertEqual(self.widths(rows, header=False), {"A": 14, "B": 9, "C": 7, "D": 22})

    def test_width_cap_60(self):
        rows = [["h" * 57, "h" * 58, "h" * 59, "h"], [None, None, None, "v" * studio_xlsx.MAX_STR]]
        self.assertEqual(self.widths(rows), {"A": 59, "B": 60, "C": 60, "D": 60})
        self.assertEqual(studio_xlsx.MAX_WIDTH, 60)


class FakeLibraryTests(unittest.TestCase):
    def test_str_cells_are_forced_to_string_type(self):
        rows = [list(FORMULA_LIKE), ["h", 1, 2.5, True, None]]
        with library({"openpyxl"}), fake_library():
            self.assertIsInstance(render_xlsx(book(rows=rows, header=True)), bytes)
        ws = FakeWorkbook.last.sheets[0]
        self.assertEqual([s.title for s in FakeWorkbook.last.sheets], ["Data"])
        for c, text in enumerate(FORMULA_LIKE, start=1):
            stored = text.replace("\r", "\n")  # CR is normalised to LF
            self.assertEqual((ws.cells[(1, c)].value, ws.cells[(1, c)].data_type), (stored, "s"))
            self.assertTrue(ws.cells[(1, c)].font.bold)
        self.assertNotIn((2, 5), ws.cells)
        self.assertIsNone(ws.cells[(2, 1)].font)
        props = FakeWorkbook.last.properties
        self.assertEqual((props.creator, props.lastModifiedBy), ("JARVIS", None))
        self.assertEqual(props.created, studio_xlsx.FIXED_TIME)
        self.assertEqual(props.modified, studio_xlsx.FIXED_TIME)

    def test_none_header_cell_is_bold(self):
        with library({"openpyxl"}), fake_library():
            self.assertIsInstance(render_xlsx(book(rows=[["h", None, "i"], [None, "x"]], header=True)), bytes)
        ws = FakeWorkbook.last.sheets[0]
        self.assertEqual((ws.cells[(1, 2)].value, ws.cells[(1, 2)].font.bold), (None, True))
        self.assertNotIn((2, 1), ws.cells)
        self.assertIsNone(ws.cells[(2, 2)].font)

    def test_text_is_normalised_and_escaped(self):
        cases = {"a\r\nb": "a\nb", "a\rb": "a\nb", "\r\n\r": "\n\n", "\n": "\n",
                 "_x0041_": "_x005F_x0041_", "a_x000D_b": "a_x005F_x000D_b", "_x00ff_": "_x005F_x00ff_",
                 "_x0041_x0042_": "_x005F_x0041_x005F_x0042_", "_x005F_": "_x005F_x005F_",
                 "_x\r\n0041_": "_x\n0041_", "_x004_": "_x004_", "_X0041_": "_X0041_",
                 "x0041_": "x0041_", "_x00G1_": "_x00G1_", "__x0041__": "__x005F_x0041__"}
        with library({"openpyxl"}), fake_library():
            for text, stored in cases.items():
                with self.subTest(text=text):
                    self.assertIsInstance(render_xlsx(book(rows=[[text]])), bytes)
                    cell = FakeWorkbook.last.sheets[0].cells[(1, 1)]
                    self.assertEqual((cell.value, cell.data_type), (stored, "s"))

    def test_same_input_gives_identical_bytes(self):
        with library({"openpyxl"}), fake_library():
            first, second = render_xlsx(book()), render_xlsx(book())
        self.assertEqual(first, second)
        with zipfile.ZipFile(io.BytesIO(first)) as z:
            self.assertEqual({(i.date_time, i.create_system) for i in z.infolist()},
                             {((2000, 1, 1, 0, 0, 0), 3)})
            core = z.read("docProps/core.xml")
        self.assertNotIn(b"lastModifiedBy", core)
        self.assertEqual(core.count(studio_xlsx.FIXED_STAMP), 2)

    def test_library_error_is_render_failed(self):
        class Broken(FakeWorkbook):
            def save(self, buffer):
                buffer.write(b"not a zip")

        def boom():
            raise RuntimeError("x")
        for workbook in (boom, Broken):
            with self.subTest(workbook=workbook), library({"openpyxl"}), fake_library(workbook):
                self.assertEqual(render_xlsx(book()), Refused("render_failed"))

    def test_render_uses_the_validated_snapshot(self):
        value = book(rows=[["a", 1], ["b", 2]], header=True)
        sheet = value["sheets"][0]

        class Mutating(FakeWorkbook):  # the caller's book changes after validation
            def __init__(self):
                super().__init__()
                sheet["rows"][0][0] = "=EVIL()"
                sheet["rows"][1][1] = Key("=EVIL()")
                sheet["rows"].append(["c", 3])
                sheet["name"], sheet["header"] = "Other", False
                value["sheets"].append({"name": "Extra", "rows": [["x"]]})
        with library({"openpyxl"}), fake_library(Mutating):
            self.assertIsInstance(render_xlsx(value), bytes)
        sheets = FakeWorkbook.last.sheets
        self.assertEqual([s.title for s in sheets], ["Data"])
        cells = {k: (c.value, c.data_type, bool(c.font and c.font.bold)) for k, c in sheets[0].cells.items()}
        self.assertEqual(cells, {(1, 1): ("a", "s", True), (1, 2): (1, "s", True),
                                 (2, 1): ("b", "s", False), (2, 2): (2, "s", False)})

    def test_failed_render_removes_its_temp_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            older = os.path.join(tmp, "older")
            pathlib.Path(older).write_bytes(b"x")  # an earlier render's file: not ours to remove
            register = [older]

            class Failing(FakeWorkbook):
                def save(self, buffer):  # like openpyxl 3.1: a registered temp file, then an error
                    fd, path = tempfile.mkstemp(prefix="openpyxl.", dir=tmp)
                    os.close(fd)
                    register.append(path)

                    def writing(owner):  # owner -> generator -> frame -> owner: freed only by gc
                        with pathlib.Path(path).open("wb") as handle:
                            yield handle
                    owner = types.SimpleNamespace()
                    owner.writer = writing(owner)
                    next(owner.writer)  # the temp file is now held open
                    raise OSError("disk full")
            with library({"openpyxl"}), fake_library(Failing, register):
                self.assertEqual(render_xlsx(book()), Refused("render_failed"))
            self.assertEqual((register, sorted(os.listdir(tmp))), ([older], ["older"]))
            with library({"openpyxl"}), fake_library(register=register):  # success leaves it alone
                self.assertIsInstance(render_xlsx(book()), bytes)
            self.assertEqual(register, [older])

    def test_output_over_the_cap_is_too_large(self):
        with library({"openpyxl"}), fake_library(), mock.patch.object(studio_xlsx, "MAX_OUTPUT", 10):
            self.assertEqual(render_xlsx(book()), Refused("too_large"))
        self.assertEqual(studio_xlsx.MAX_OUTPUT, 2 * 1024 * 1024)

    def test_no_file_is_created(self):
        with tempfile.TemporaryDirectory() as tmp:
            no_open = mock.Mock(side_effect=AssertionError("open called"))
            with library({"openpyxl"}), fake_library(), mock.patch.object(tempfile, "tempdir", tmp), \
                    mock.patch.object(builtins, "open", no_open), mock.patch.object(io, "open", no_open):
                self.assertIsInstance(render_xlsx(book()), bytes)
            no_open.assert_not_called()
            self.assertEqual(list(pathlib.Path(tmp).iterdir()), [])


class StaticTests(unittest.TestCase):
    def test_no_network_subprocess_or_open(self):
        source = (ROOT / "jarvis" / "studio_xlsx.py").read_text(encoding="utf-8")
        banned = {"subprocess", "socket", "urllib", "requests", "http"}
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                self.assertFalse({a.name.split(".")[0] for a in node.names} & banned)
            elif isinstance(node, ast.ImportFrom):
                self.assertNotIn((node.module or "").split(".")[0], banned)
            elif isinstance(node, ast.Call):
                func = node.func
                name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
                self.assertNotEqual(name, "open")
        self.assertNotIn("open(", source)

    def test_only_brain_out_imports_the_producer(self):
        users = [p.relative_to(ROOT).as_posix() for p in (ROOT / "jarvis").rglob("*.py")
                 if p.name != "studio_xlsx.py" and "studio_xlsx" in p.read_text(encoding="utf-8")]
        self.assertEqual(users, ["jarvis/brain_out.py"])


class RoundTripTests(unittest.TestCase):
    """Real openpyxl. Without the extra each test asserts the exact studio-missing refusal for
    the same input (no skip, not on ALLOWED_SKIPS)."""

    def test_values_types_and_no_formula_parts(self):
        rows = [["h1", None, "h3"], list(FORMULA_LIKE),
                [1, -(2**53), 2**53, 1.0, 1e16, -0.5, True, False, 0.1 + 0.2, BIG, -BIG, 5e-324],
                ["\rabc", "a\rb", "\tx", "a\r\nb", "", "x" * 32_767, "_x0041_", "a_x000D_b",
                 "__x0041__", "_x00ff_", "_X0041_", "_x004_"],
                ["a", None, None, "b", None, None]]
        value = {"sheets": [{"name": "Data", "rows": rows, "header": True}, {"name": "İkinci", "rows": []}]}
        data = render_xlsx(value)
        if not openpyxl_importable():
            self.assertEqual(data, MISSING)
        else:
            self.assertEqual(data, render_xlsx(value))
            self.check_round_trip(data, rows)

    def check_round_trip(self, data, rows):
        import openpyxl
        self.assertIsInstance(data, bytes)
        wb = openpyxl.load_workbook(io.BytesIO(data))
        self.assertEqual(wb.sheetnames, ["Data", "İkinci"])
        self.assertEqual(wb.properties.creator, "JARVIS")
        self.assertIsNone(wb.properties.lastModifiedBy)
        self.assertEqual(len(wb.defined_names), 0)
        fixed = datetime.datetime(2000, 1, 1, 0, 0, 0)
        self.assertEqual((wb.properties.created, wb.properties.modified), (fixed, fixed))
        ws = wb["Data"]
        for r, row in enumerate(rows, start=1):
            for c, value in enumerate(row, start=1):
                cell = ws.cell(row=r, column=c)
                with self.subTest(r=r, c=c):
                    self.assertEqual(bool(cell.font.bold), r == 1)  # a None header cell too
                    if value is None or value == "":  # Excel has no empty string cell: "" reads back None
                        self.assertIsNone(cell.value)
                        continue
                    if type(value) is float:  # written as "%.16g"; 1.0 may read back as int 1
                        self.assertEqual(cell.value, float("%.16g" % value))
                    elif type(value) is str:
                        # Excel decodes "_x005F_"; openpyxl 3.1 reads inline strings as stored
                        stored = STORED.get(value, value.replace("\r\n", "\n").replace("\r", "\n"))
                        self.assertEqual((cell.value, cell.data_type), (stored, "s"))
                    else:
                        self.assertEqual((type(cell.value), cell.value), (type(value), value))
                    self.assertIsNone(cell.hyperlink)
        self.assertEqual(ws.data_validations.dataValidation, [])
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            self.assertEqual({(i.date_time, i.create_system) for i in z.infolist()},
                             {((2000, 1, 1, 0, 0, 0), 3)})
            names = z.namelist()
            self.assertNotIn("xl/calcChain.xml", names)
            self.assertFalse([n for n in names if "vbaProject" in n or "externalLink" in n])
            for name in names:
                body = z.read(name)
                if name.endswith(".rels"):
                    self.assertNotIn(b'TargetMode="External"', body)
                if name.startswith("xl/worksheets/"):
                    self.assertNotIn(b"<f>", body)
                    self.assertNotIn(b"<f ", body)

    def test_library_temp_files_are_gone_after_render(self):
        value = book(rows=[["x" * 50, 1, 2.5]] * 200)
        present = openpyxl_importable()
        if present:
            render_xlsx(value)  # warm-up: openpyxl binds its temp-file helper at import time
        created = []
        real_ntf, real_mkstemp = tempfile.NamedTemporaryFile, tempfile.mkstemp

        def ntf(*args, **kwargs):
            handle = real_ntf(*args, **kwargs)
            created.append(handle.name)
            return handle

        def mkstemp(*args, **kwargs):
            fd, path = real_mkstemp(*args, **kwargs)
            created.append(path)
            return fd, path
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(tempfile, "tempdir", tmp))
            modules = [tempfile] + [m for n, m in list(sys.modules.items())
                                    if m is not None and (n == "openpyxl" or n.startswith("openpyxl."))]
            for module in modules:
                if getattr(module, "NamedTemporaryFile", None) is real_ntf:
                    stack.enter_context(mock.patch.object(module, "NamedTemporaryFile", ntf))
                if getattr(module, "mkstemp", None) is real_mkstemp:
                    stack.enter_context(mock.patch.object(module, "mkstemp", mkstemp))
            before = sorted(os.listdir(tempfile.gettempdir()))
            data = render_xlsx(value)
            after = sorted(os.listdir(tempfile.gettempdir()))
            self.assertEqual(tempfile.gettempdir(), tmp)
        self.assertEqual((before, after), ([], []))
        if not present:
            self.assertEqual((data, created), (MISSING, []))
        else:
            self.assertIsInstance(data, bytes)
            self.assertNotEqual(created, [])  # the patch saw the library's temp files
            self.assertEqual([p for p in created if os.path.exists(p)], [])


CT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"
REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
WB_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"
MACRO_TYPE = "application/vnd.ms-excel.sheet.macroEnabled.main+xml"


def content_types(extra=""):
    return ('<Types xmlns="%s"><Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="%s"/>%s</Types>' % (CT_NS, WB_TYPE, extra))


def xlsx_parts(sheets=1, rid="r:id", rel=""):
    decl = "".join('<sheet name="S%d" sheetId="%d" %s="rId%d"/>' % (i, i, rid, i) for i in range(1, sheets + 1))
    rels = "".join('<Relationship Id="rId%d" Type="%s/worksheet" Target="worksheets/sheet%d.xml"%s/>'
                   % (i, REL_NS, i, rel) for i in range(1, sheets + 1))
    parts = {"[Content_Types].xml": content_types(),
             "xl/workbook.xml": '<workbook xmlns="%s" xmlns:r="%s"><sheets>%s</sheets></workbook>'
                                % (MAIN_NS, REL_NS, decl),
             "xl/_rels/workbook.xml.rels": '<Relationships xmlns="%s">%s</Relationships>' % (PKG_REL_NS, rels)}
    parts.update({"xl/worksheets/sheet%d.xml" % i: "<worksheet/>" for i in range(1, sheets + 1)})
    return parts


def xlsx_bytes(changes=None, sheets=1, **kwargs):
    """A well-formed archive as zipfile writes it; a None value in changes drops that part."""
    parts = xlsx_parts(sheets, **kwargs)
    parts.update(changes or {})
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, body in parts.items():
            if body is not None:
                info = zipfile.ZipInfo(name, (2000, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                z.writestr(info, body)
    return buf.getvalue()


def deflate(body):
    stream = zlib.compressobj(9, zlib.DEFLATED, -zlib.MAX_WBITS)
    return stream.compress(body) + stream.flush()


def local_record(nb, data, method, crc, usize, flags=0, desc=None, sig=b"PK\x07\x08"):
    """One local header, its data and, with flag bit 3, a data descriptor (desc overrides it),
    signed unless sig is b""."""
    sizes = (0, 0, 0) if flags & 8 else (crc, len(data), usize)
    head = struct.pack("<4s5H3L2H", b"PK\x03\x04", 20, flags, method, 0, 0, *sizes, len(nb), 0)
    tail = sig + struct.pack("<3L", *(desc or (crc, len(data), usize))) if flags & 8 else b""
    return head + nb + data + tail


def m(name, data=b"<a/>", **kw):
    return dict(name=name, data=data, **kw)


def hand_zip(*members):
    """A zip written byte by byte; a member with "at" gets no local record of its own: its
    central entry points at that offset instead."""
    out, central = b"", b""
    for member in members:
        name, data, at = member["name"], member["data"], member.get("at")
        method, flags = member.get("method", 0), member.get("flags", 0)
        crc, usize = member.get("crc", zlib.crc32(data)), member.get("usize", len(data))
        nb = name if type(name) is bytes else name.encode()
        if at is None:
            at, out = len(out), out + local_record(nb, data, method, crc, usize, flags, member.get("desc"),
                                                   member.get("sig", b"PK\x07\x08"))
        central += struct.pack("<4s6H3L5H2L", b"PK\x01\x02", 20, 20, flags, method, 0, 0, crc, len(data),
                               usize, len(nb), 0, 0, 0, 0, 0, at) + nb
    n = len(members)
    return out + central + struct.pack("<4s4H2LH", b"PK\x05\x06", 0, 0, n, n, len(central), len(out), 0)


@contextlib.contextmanager
def inflate_spy():
    """Every zlib.decompressobj made while active, each with its (max_length, output size) calls."""
    made, real = [], zlib.decompressobj

    class Spy:
        def __init__(self, wbits):
            self.inner, self.calls = real(wbits), []
            made.append(self)

        def decompress(self, data, max_length=0):
            out = self.inner.decompress(data, max_length)
            self.calls.append((max_length, len(out)))
            return out

        def __getattr__(self, name):
            return getattr(self.inner, name)

    with mock.patch.object(zlib, "decompressobj", Spy):
        yield made


class ZipValidatorTests(unittest.TestCase):
    def refused(self, raw, reason):
        self.assertEqual(studio_xlsx.load_xlsx(raw), Refused(reason))

    def test_load_bounds_inflate_of_lying_member_size(self):  # XLSXLOAD1 CDX F1
        body = b"<a/>" * 30_000
        with inflate_spy() as made:
            self.refused(hand_zip(m("xl/a.xml", deflate(body), method=8, usize=10, crc=zlib.crc32(body))),
                         "not_xlsx:stream")
        self.assertEqual([s.calls for s in made], [[(11, 11)]])  # stopped one byte past the claim

    def test_load_refuses_short_member_stream(self):  # XLSXLOAD1 CDX F1
        body = b"<a/>" * 1000
        whole = deflate(body)
        for data in (whole[:len(whole) // 2], whole + b"tail", b"\xff" * 8):  # the last is not deflate
            with self.subTest(size=len(data)):
                self.refused(hand_zip(m("xl/a.xml", data, method=8, usize=len(body), crc=zlib.crc32(body))),
                             "not_xlsx:stream")

    def test_load_refuses_stored_size_mismatch(self):  # XLSXLOAD1 CDX F1
        self.refused(hand_zip(m("xl/a.xml", usize=5)), "not_xlsx:stored")
        self.refused(hand_zip(m("xl/a.xml", crc=1)), "not_xlsx:size")
        raw = bytearray(hand_zip(m("xl/a.xml")))
        raw[14:18] = struct.pack("<L", 1)  # the local header's crc alone disagrees with the central one
        self.refused(bytes(raw), "not_xlsx:size")

    def test_load_refuses_duplicate_member_names(self):  # CDX F3
        for other in ("xl/a.xml", "XL/A.xml"):
            with self.subTest(other=other):
                self.refused(hand_zip(m("xl/a.xml"), m(other)), "not_xlsx:duplicate")

    def test_load_refuses_shared_local_record(self):  # XLSXLOAD1FIX F2
        self.refused(hand_zip(m("xl/a.xml"), m("xl/b.xml", at=0)), "not_xlsx:overlap")
        big = b"a" * (1 << 20)
        one = dict(data=deflate(big), method=8, usize=len(big), crc=zlib.crc32(big))
        raw = hand_zip(m("m000.xml", **one), *[m("m%03d.xml" % i, at=0, **one) for i in range(1, 201)])
        with inflate_spy() as made:
            self.refused(raw, "too_large:packed")
        self.assertEqual(made, [])  # the work bound: no member is inflated at all

    def test_load_refuses_overlapping_member_ranges(self):  # XLSXLOAD1FIX F2
        inner = local_record(b"xl/b.xml", b"<b/>", 0, zlib.crc32(b"<b/>"), 4)
        self.refused(hand_zip(m("xl/a.bin", inner), m("xl/b.xml", b"<b/>", at=30 + len("xl/a.bin"))),
                     "not_xlsx:overlap")

    def test_load_refuses_backslash_and_dotdot_names(self):
        for name in ("xl\\a.xml", "../a.xml", "xl/../a.xml", "./a.xml", "/xl/a.xml", "c:a.xml", "a\x00.xml",
                     "xl/", "x" * 256):
            with self.subTest(name=name):
                self.refused(hand_zip(m(name)), "not_xlsx:name")
        self.refused(hand_zip(m(b"\xff.xml", flags=0x800)), "not_xlsx:name")

    def test_load_refuses_encrypted_member(self):
        for flag in (0x1, 0x40, 0x2000):
            with self.subTest(flag=flag):
                self.refused(hand_zip(m("xl/a.xml", flags=flag)), "not_xlsx:encrypted")

    def test_load_refuses_member_count_over_cap(self):
        self.assertEqual(studio_xlsx.MAX_MEMBERS, 1000)
        self.refused(hand_zip(*[m("p%d.xml" % i) for i in range(1001)]), "too_large:members")
        self.refused(hand_zip(*[m("p%d.xml" % i) for i in range(1000)]), "not_xlsx:content_types")

    def test_load_refuses_ratio_over_cap(self):
        self.assertEqual(studio_xlsx.MAX_RATIO, 1100)
        data = deflate(b"a" * 100)
        self.refused(hand_zip(m("xl/a.xml", data, method=8, usize=len(data) * 1100 + 1)), "too_large:ratio")
        self.refused(hand_zip(m("xl/a.xml", data, method=8, usize=len(data) * 1100)), "not_xlsx:size")

    def test_load_refuses_bad_end_record_zip64_and_method(self):
        good = hand_zip(m("xl/a.xml"))
        body, end = good[:-22], good[-22:]
        self.refused(body, "not_xlsx:eocd")
        self.refused(body + end[:-2] + b"\x16\x00" + end, "not_xlsx:eocd")  # a second end record as comment
        self.refused(body + b"PK\x06\x07" + bytes(16) + end, "not_xlsx:zip64")
        self.refused(hand_zip(m("xl/a.xml", usize=0xFFFFFFFF)), "not_xlsx:zip64")
        self.refused(hand_zip(m("xl/a.xml", method=12)), "not_xlsx:method")

    def test_load_refuses_bad_input(self):
        for data in (bytearray(hand_zip(m("xl/a.xml"))), "PK", None, memoryview(b"PK")):
            with self.subTest(kind=type(data).__name__):
                self.refused(data, "bad_input:data")
        with mock.patch.object(studio_xlsx, "MAX_INPUT", 10):
            self.refused(bytes(11), "bad_input:data")

    def test_validate_zip_checks_descriptors_and_local_names(self):
        self.refused(hand_zip(m("xl/a.xml", flags=8)), "not_xlsx:content_types")  # the zip checks pass
        self.refused(hand_zip(m("xl/a.xml", flags=8, desc=(zlib.crc32(b"<a/>"), 4, 5))), "not_xlsx:size")
        self.refused(hand_zip(m("xl/a.xml")).replace(b"xl/a.xml", b"xl/b.xml", 1), "not_xlsx:local")

    def test_validate_zip_inflates_each_member_once(self):
        with inflate_spy() as made:
            manifest = studio_xlsx.validate_zip(xlsx_bytes())
        self.assertEqual(sorted(manifest), sorted(xlsx_parts()))
        self.assertEqual(len(made), len(manifest))
        self.assertEqual(manifest["xl/worksheets/sheet1.xml"], b"<worksheet/>")


@contextlib.contextmanager
def openpyxl_spy(**kw):
    """The fake library with a load_workbook spy; openpyxl itself is not needed."""
    with library({"openpyxl"}), fake_library():
        with mock.patch.object(sys.modules["openpyxl"], "load_workbook", create=True, **kw) as spy:
            yield spy


class ManifestGateTests(unittest.TestCase):
    def refused(self, raw, reason):
        self.assertEqual(studio_xlsx.load_xlsx(raw), Refused(reason))

    def override(self, part, kind):
        return content_types('<Override PartName="%s" ContentType="%s"/>' % (part, kind))

    def test_load_refuses_macro_content_type(self):
        for i, changes in enumerate(({"[Content_Types].xml": content_types().replace(WB_TYPE, MACRO_TYPE)},
                                     {"[Content_Types].xml": self.override("/xl/m.xml", MACRO_TYPE)},
                                     {"xl/vbaProject.bin": "x"}, {"xl/macrosheets/sheet1.xml": "<a/>"})):
            with self.subTest(case=i):
                self.refused(xlsx_bytes(changes), "macro")

    def test_load_refuses_escaped_macro_content_type(self):  # XLSXLOAD1 CDX F2
        escaped = MACRO_TYPE.replace("macroE", "macro&#x45;")
        for ct in (content_types().replace(WB_TYPE, escaped),
                   self.override("/xl/m.xml", escaped.replace("&#x45;", "&#69;")),
                   self.override("/xl/vba&#80;roject.bin", "application/x")):
            with self.subTest(ct=ct[-80:]):
                self.refused(xlsx_bytes({"[Content_Types].xml": ct}), "macro")

    def test_load_refuses_macro_word_in_element_text(self):  # XLSXLOAD1FIX F1
        for extra in ("vbaProject", "macro&#69;nabled", "<![CDATA[macrosheet]]>",
                      '<Override PartName="/xl/m.xml" ContentType="x"><t>macroEnabled</t></Override>'):
            with self.subTest(extra=extra):
                self.refused(xlsx_bytes({"[Content_Types].xml": content_types(extra)}), "macro")

    def test_load_refuses_manifest_dtd(self):  # XLSXLOAD1 CDX F2
        entity = '<!DOCTYPE Types [<!ENTITY m "macroEnabled">]>'
        for doctype in ("<!DOCTYPE Types>", entity):
            with self.subTest(doctype=doctype):
                self.refused(xlsx_bytes({"[Content_Types].xml": doctype + content_types()}), "not_xlsx:dtd")
        self.refused(xlsx_bytes({"xl/workbook.xml": "<!DOCTYPE w>" + xlsx_parts()["xl/workbook.xml"]}),
                     "not_xlsx:dtd")
        with mock.patch.object(studio_xlsx, "_refuse_doctype", lambda *a: None):  # the entity event alone
            self.refused(xlsx_bytes({"[Content_Types].xml": entity + content_types()}), "not_xlsx:dtd")

    def test_load_refuses_a_nested_manifest_record(self):  # XLSXLOAD1FIX: the lost depth check
        for inner in ('<Override PartName="/xl/a.xml" ContentType="application/xml"/>', "<b/>"):
            with self.subTest(inner=inner):
                nested = '<Default Extension="zz" ContentType="application/xml">%s</Default>' % inner
                self.refused(xlsx_bytes({"[Content_Types].xml": content_types(nested)}), "not_xlsx:content_types")

    def test_load_bounds_manifest_size(self):
        with mock.patch.object(studio_xlsx, "MAX_MANIFEST", 10):
            self.refused(xlsx_bytes(), "too_large:manifest")

    def test_load_refuses_external_entity_ref(self):
        part = '<!DOCTYPE a [<!ENTITY x SYSTEM "file:///c:/windows/win.ini">]><a>&x;</a>'
        with mock.patch.object(studio_xlsx, "_refuse_doctype", lambda *a: None), \
                mock.patch.object(studio_xlsx, "_refuse_entity", lambda *a: None):  # the reference event alone
            self.refused(xlsx_bytes({"xl/x.xml": part}), "not_xlsx:dtd")

    def test_load_bounds_sheet_declarations_before_openpyxl(self):  # XLSXLOAD1FIX F5
        with openpyxl_spy(side_effect=ValueError) as load:
            self.refused(xlsx_bytes(sheets=studio_xlsx.MAX_SHEETS + 1), "too_large:sheets")
            load.assert_not_called()
            self.refused(xlsx_bytes(sheets=studio_xlsx.MAX_SHEETS), "load_failed")
            load.assert_called_once()

    def test_load_refuses_missing_sheet_target(self):  # XLSXLOAD1 CDX F5
        for case in (dict(changes={"xl/worksheets/sheet1.xml": None}), dict(rid="id"),
                     dict(rel=' TargetMode="External"'), dict(changes={"xl/_rels/workbook.xml.rels": None})):
            with self.subTest(case=case):
                self.refused(xlsx_bytes(**case), "not_xlsx:sheet_target")

    def test_load_pins_one_workbook_part(self):
        self.refused(xlsx_bytes({"[Content_Types].xml": self.override("/xl/b.xml", WB_TYPE)}), "not_xlsx:workbook")
        self.refused(xlsx_bytes({"xl/workbook.xml": None}), "not_xlsx:workbook")

    def test_load_bounds_namespace_name(self):  # XLSXLOAD2A CDX F1
        cap = studio_xlsx.MAX_NAMESPACE
        over, at_cap = "urn:" + "u" * (cap - 3), "urn:" + "u" * (cap - 4)
        sheet = '<worksheet xmlns="" xmlns:p="%s"><p:x p:a="1"/></worksheet>'
        for name, body in (("xl/worksheets/sheet1.xml", sheet % over),  # a part only the bare pass reads
                           ("[Content_Types].xml", content_types().replace(CT_NS, over)),  # default namespace
                           ("xl/workbook.xml", xlsx_parts()["xl/workbook.xml"].replace(REL_NS, over)),
                           ("xl/_rels/workbook.xml.rels", '<Relationships xmlns="%s"/>' % over)):
            with self.subTest(part=name):
                self.refused(xlsx_bytes({name: body}), "too_large:namespace")
        with openpyxl_spy(side_effect=ValueError) as load:  # the cap itself and xmlns="" (no name) pass
            self.refused(xlsx_bytes({"xl/worksheets/sheet1.xml": sheet % at_cap}), "load_failed")
            load.assert_called_once()

    def test_load_takes_every_sheets_child_as_a_declaration(self):  # XLSXLOAD2A CDX F2
        wb = xlsx_parts()["xl/workbook.xml"]
        extra = "".join('<x name="X%d" sheetId="%d" r:id="rId1"/>' % (i, i + 2) for i in range(studio_xlsx.MAX_SHEETS))
        with openpyxl_spy(side_effect=ValueError) as load:  # one sheet and 20 x children: openpyxl reads 21
            self.refused(xlsx_bytes({"xl/workbook.xml": wb.replace("</sheets>", extra + "</sheets>")}),
                         "too_large:sheets")
            load.assert_not_called()
        self.refused(xlsx_bytes({"xl/workbook.xml": wb.replace("</sheets>", '<x r:id="rId9"/></sheets>')}),
                     "not_xlsx:sheet_target")
        for body in ("<workbook/>", wb.replace("</sheets>", "</sheets><sheets/>"),
                     wb.replace("</sheets>", "<sheets/></sheets>"),
                     wb.replace("<sheets>", "<x><sheets>").replace("</sheets>", "</sheets></x>")):
            with self.subTest(body=body):
                self.refused(xlsx_bytes({"xl/workbook.xml": body}), "not_xlsx:workbook")

    def test_load_refuses_empty_relationship_ids(self):  # XLSXLOAD2A CDX F6
        wb, rels = xlsx_parts()["xl/workbook.xml"], xlsx_parts()["xl/_rels/workbook.xml.rels"]
        for wb_new, rels_new in ((wb.replace(' r:id="rId1"', ""), rels.replace(' Id="rId1"', "")),
                                 (wb.replace('r:id="rId1"', 'r:id=""'), rels.replace('Id="rId1"', 'Id=""')),
                                 (wb, rels.replace("</R", '<Relationship Target="worksheets/sheet1.xml"/></R'))):
            with self.subTest(wb=wb_new, rels=rels_new):
                self.refused(xlsx_bytes({"xl/workbook.xml": wb_new, "xl/_rels/workbook.xml.rels": rels_new}),
                             "not_xlsx:rels")

    def test_load_reads_only_direct_relationship_children(self):  # XLSXLOAD2A CDX F7
        rels = xlsx_parts()["xl/_rels/workbook.xml.rels"]
        root = rels[:rels.index(">") + 1]  # the namespaced root start tag
        inner = rels[len(root):-len("</Relationships>")]
        for body in ("%s<ignored>%s</ignored></Relationships>" % (root, inner), "<x>%s</x>" % inner,
                     "<x>%s%s</Relationships></x>" % (root, inner),
                     "%s<Relationships>%s</Relationships></Relationships>" % (root, inner),
                     rels.replace("/>", "><x/></Relationship>"),
                     rels.replace("</R", "<ignored/></R")):  # openpyxl reads every direct child as a Relationship
            with self.subTest(body=body):
                self.refused(xlsx_bytes({"xl/_rels/workbook.xml.rels": body}), "not_xlsx:rels")


class LoadTests(unittest.TestCase):
    def test_load_without_openpyxl_is_studio_missing(self):
        with library(set()):
            self.assertEqual(studio_xlsx.load_xlsx(xlsx_bytes()), MISSING)

    def test_load_hands_openpyxl_only_validated_xml_parts(self):
        with openpyxl_spy(side_effect=ValueError) as load:
            self.assertEqual(studio_xlsx.load_xlsx(xlsx_bytes({"xl/media/a.png": "png"})), Refused("load_failed"))
        (stream,), kwargs = load.call_args
        self.assertEqual(kwargs, dict(read_only=True, keep_vba=False, keep_links=False, data_only=False))
        with zipfile.ZipFile(stream) as z:
            self.assertEqual(sorted(z.namelist()), sorted(xlsx_parts()))
            self.assertEqual({info.compress_type for info in z.infolist()}, {zipfile.ZIP_STORED})

    def test_load_reads_book_shape_and_counts_rows(self):
        ws = types.SimpleNamespace(title="Data", reset_dimensions=lambda: None,
                                   iter_rows=lambda values_only: iter([("a", 1), ("b", 2.5)]))
        wb = mock.Mock(worksheets=[ws], sheetnames=["Data"])
        with openpyxl_spy(return_value=wb):
            self.assertEqual(studio_xlsx.load_xlsx(xlsx_bytes()),
                             {"sheets": [{"name": "Data", "rows": [["a", 1], ["b", 2.5]]}]})
            with mock.patch.object(studio_xlsx, "MAX_ROWS", 1):
                self.assertEqual(studio_xlsx.load_xlsx(xlsx_bytes()), studio_xlsx._bad("rows"))
        self.assertEqual(wb.close.call_count, 2)


clock = time.perf_counter  # the injected clock of the cost test (CK12)
X14AC_NS = "http://schemas.microsoft.com/office/spreadsheetml/2009/9/ac"
LONG_URI = "urn:" + "u" * 252  # exactly MAX_NAMESPACE characters


def crc_forged(prefix, target):
    """prefix plus four bytes chosen so that zlib.crc32 of the result equals target."""
    table = []
    for i in range(256):
        c = i
        for _ in range(8):
            c = (c >> 1) ^ 0xEDB88320 if c & 1 else c >> 1
        table.append(c)
    top = {t >> 24: i for i, t in enumerate(table)}
    reg, idx = target ^ 0xFFFFFFFF, []
    for _ in range(4):
        i = top[reg >> 24]
        idx.append(i)
        reg = ((reg ^ table[i]) << 8) & 0xFFFFFFFF
    reg, out = zlib.crc32(prefix) ^ 0xFFFFFFFF, bytearray()
    for i in reversed(idx):
        out.append((reg ^ i) & 0xFF)
        reg = (reg >> 8) ^ table[i]
    return prefix + bytes(out)


class NarrowedReadTests(unittest.TestCase):  # XLSXLOAD2R: the cost-amplification class and F2-F7
    def refused(self, raw, reason):
        with openpyxl_spy(side_effect=ValueError) as load:
            self.assertEqual(studio_xlsx.load_xlsx(raw), Refused(reason))
        load.assert_not_called()

    def passes(self, raw):
        with openpyxl_spy(side_effect=ValueError) as load:
            self.assertEqual(studio_xlsx.load_xlsx(raw), Refused("load_failed"))
        load.assert_called_once()

    def sheet(self, body):
        return xlsx_bytes({"xl/worksheets/sheet1.xml": body})

    def test_load_refuses_many_prefixed_attributes(self):  # CDX-XLSXLOAD2AFIX F1 repro
        many = " ".join('p:a%d="1"' % i for i in range(5000))
        raw = self.sheet('<worksheet xmlns:p="%s" %s/>' % (LONG_URI, many))
        with openpyxl_spy(side_effect=ValueError) as load:
            self.assertTrue(studio_xlsx.load_xlsx(raw).reason.startswith("too_large:"))
        load.assert_not_called()
        self.refused(raw, "too_large:attributes")
        rows = '<row x14ac:dyDescent="0.25"/>' * studio_xlsx.MAX_ROWS  # Excel writes one on every row
        self.passes(self.sheet('<worksheet xmlns:x14ac="%s" xmlns:p="%s" %s>%s</worksheet>'
                               % (X14AC_NS, LONG_URI, " ".join('p:a%d="1"' % i for i in range(60)), rows)))

    def test_gate_cost_linear_with_long_uri_attributes(self):  # CDX-XLSXLOAD2AFIX F1
        rows = '<r p:a="1"/>' * (studio_xlsx.MAX_PREFIXED_ATTRS_PART + 1)
        across = '<worksheet xmlns:p="%s">%s</worksheet>' % (LONG_URI, rows)
        one = '<worksheet xmlns:p="%s" %s/>' % (LONG_URI, " ".join('p:a%d="1"' % i for i in range(100_000)))
        self.assertLess(max(len(across), len(one)), studio_xlsx.MAX_PART)
        raws = [self.sheet(across), self.sheet(one)]
        start = clock()
        got = [studio_xlsx.validate_zip(raw) for raw in raws]
        elapsed = clock() - start
        self.assertEqual(got, [Refused("too_large:prefixed"), Refused("too_large:attributes")])
        self.assertLess(elapsed, 2.0)  # stopped in the start handler; a generous bound for a loaded box

    def test_load_refuses_too_many_elements(self):
        self.assertEqual(studio_xlsx.MAX_ELEMENTS_PART,
                         4 * studio_xlsx.MAX_TOTAL_CELLS + 2 * studio_xlsx.MAX_ROWS + 100_000)
        with mock.patch.object(studio_xlsx, "MAX_ELEMENTS_PART", 50):
            self.passes(self.sheet("<worksheet>%s</worksheet>" % ("<r/>" * 49)))
            self.refused(self.sheet("<worksheet>%s</worksheet>" % ("<r/>" * 50)), "too_large:elements")

    def test_load_refuses_deep_nesting(self):  # CDX-XLSXLOAD2A F3
        def nested(levels):
            return "<worksheet>%s%s</worksheet>" % ("<a>" * (levels - 1), "</a>" * (levels - 1))

        self.passes(self.sheet(nested(studio_xlsx.MAX_DEPTH)))
        self.refused(self.sheet(nested(studio_xlsx.MAX_DEPTH + 1)), "too_large:depth")

    def test_load_refuses_too_many_attributes_on_one_element(self):
        plain = " ".join('a%d="1"' % i for i in range(studio_xlsx.MAX_ATTRS_ELEMENT))
        self.passes(self.sheet("<worksheet %s/>" % plain))
        self.refused(self.sheet('<worksheet xmlns:p="urn:p" %s/>' % plain), "too_large:attributes")

    def test_gate_bounds_one_huge_tag(self):  # F2 review D1: expat builds every attribute of a tag before the handler
        raw = self.sheet("<worksheet %s/>" % " ".join('a%x="1"' % k for k in range(400_000)))
        tracemalloc.start()
        try:
            got = studio_xlsx.load_xlsx(raw)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertEqual(got, Refused("too_large:attributes"))
        self.assertLess(peak, 24 * 1024 * 1024)  # refused while expat still buffers the tag; memory, not time
        text = " ".join(str(k) for k in range(100_000))  # long text keeps firing events and passes
        self.assertGreater(len(text), 2 * studio_xlsx.MAX_TAG_BYTES)
        self.passes(self.sheet("<worksheet><x>%s</x></worksheet>" % text))

    def test_load_refuses_many_distinct_prefixes(self):  # F2 review D2: xmlns:p and raw names had no budget
        def declaring(count):
            return "<worksheet>%s</worksheet>" % "".join(
                '<p%d:x xmlns:p%d="urn:p"/>' % (k, k) for k in range(count))

        self.passes(self.sheet(declaring(studio_xlsx.MAX_NAMES_PART // 2 - 1)))
        self.refused(self.sheet(declaring(studio_xlsx.MAX_NAMES_PART)), "too_large:names")
        unused = "".join("<a %s/>" % " ".join('xmlns:q%d="urn:q"' % (60 * e + k) for k in range(60))
                         for e in range(40))
        self.refused(self.sheet("<worksheet>%s</worksheet>" % unused), "too_large:names")

    def test_load_refuses_unbound_prefix(self):
        for body in ("<worksheet><p:x/></worksheet>", '<worksheet q:a="1"/>',
                     '<worksheet><a xmlns:p="urn:p"/><p:x/></worksheet>', '<worksheet :a="1"/>'):
            with self.subTest(body=body):
                self.refused(self.sheet(body), "not_xlsx:namespace")
        for body in ('<worksheet xmlns:p="urn:p"><a><p:x p:a="1"/></a></worksheet>',
                     '<worksheet><p:x p:a="1" xmlns:p="urn:p"/></worksheet>'):
            with self.subTest(body=body):
                self.passes(self.sheet(body))

    def test_load_refuses_rebound_prefix_same_element(self):
        self.refused(self.sheet('<worksheet xmlns:p="urn:a" xmlns:p="urn:b"/>'), "not_xlsx:xml")
        for body in ('<worksheet xmlns:xml="urn:x"/>', '<worksheet xmlns:xmlns="urn:x"/>',
                     '<worksheet xmlns:p=""/>', '<worksheet xmlns:p="http://www.w3.org/XML/1998/namespace"/>',
                     '<worksheet xmlns:p="urn:a" xmlns:q="urn:a" p:a="1" q:a="2"/>'):
            with self.subTest(body=body):
                self.refused(self.sheet(body), "not_xlsx:namespace")
        self.passes(self.sheet('<worksheet xmlns:p="urn:a"><x xmlns:p="urn:b"><p:y/></x><p:z/></worksheet>'))

    def book(self, inner, root='<workbook xmlns="%s" xmlns:r="%s">' % (MAIN_NS, REL_NS), end="</workbook>"):
        return xlsx_bytes({"xl/workbook.xml": root + inner + end})

    def test_load_refuses_child_inside_sheet_declaration(self):  # CDX-XLSXLOAD2AFIX F2
        self.refused(self.book('<sheets><sheet name="S1" sheetId="1" r:id="rId1"><id>rId2</id></sheet></sheets>'),
                     "not_xlsx:workbook")

    def test_load_refuses_nested_workbook_root(self):  # CDX-XLSXLOAD2AFIX F3
        sheets = '<sheets><sheet name="S1" sheetId="1" r:id="rId1"/></sheets>'
        self.refused(self.book(sheets, '<outer><workbook xmlns="%s" xmlns:r="%s">' % (MAIN_NS, REL_NS),
                               "</workbook></outer>"), "not_xlsx:workbook")
        self.refused(self.book('<x:sheets><x:sheet name="S1" sheetId="1" r:id="rId1"/></x:sheets>',
                               '<x:workbook xmlns:x="urn:other" xmlns:r="%s">' % REL_NS, "</x:workbook>"),
                     "not_xlsx:workbook")

    def test_load_accepts_vendor_sheets_in_extlst(self):  # CDX-XLSXLOAD2AFIX F4
        ext = ('<sheets><sheet name="S1" sheetId="1" r:id="rId1"/></sheets><extLst>'
               '<ext uri="a"><x15:sheets xmlns:x15="urn:x15"><x15:sheet/><x15:sheet/></x15:sheets></ext>'
               '<ext uri="b"><sheets><sheet name="Z" sheetId="9" r:id="rId9"/></sheets></ext></extLst>')
        ws = types.SimpleNamespace(title="Data", reset_dimensions=lambda: None,
                                   iter_rows=lambda values_only: iter([("a", 1), ("b", 2.5)]))
        wb = mock.Mock(worksheets=[ws], sheetnames=["Data"])
        with openpyxl_spy(return_value=wb) as load:
            got = studio_xlsx.load_xlsx(self.book(ext))
        load.assert_called_once()
        self.assertEqual(got, {"sheets": [{"name": "Data", "rows": [["a", 1], ["b", 2.5]]}]})

    def test_load_refuses_duplicate_relationship_id(self):  # CDX-XLSXLOAD2AFIX F6
        rels = ('<Relationships xmlns="%s"><Relationship Id="rId1" Type="%s/worksheet" Target="worksheets/sheet1.xml"/>'
                '<Relationship Id="rId1" Type="%s/styles" Target="styles.xml"/></Relationships>'
                % (PKG_REL_NS, REL_NS, REL_NS))
        self.refused(xlsx_bytes({"xl/_rels/workbook.xml.rels": rels}), "not_xlsx:rels")
        # N5: a Relationship counts only as a direct (package-rel namespace, "Relationship")
        # child; a bare or foreign-namespace one is not a relationship and refuses
        for odd in ('<Relationships><Relationship Id="rId1" Type="%s/worksheet" Target="worksheets/sheet1.xml"/>'
                    '</Relationships>' % REL_NS,
                    '<Relationships xmlns="%s" xmlns:o="urn:o"><o:Relationship Id="rId1" Type="%s/worksheet"'
                    ' Target="worksheets/sheet1.xml"/></Relationships>' % (PKG_REL_NS, REL_NS)):
            self.refused(xlsx_bytes({"xl/_rels/workbook.xml.rels": odd}), "not_xlsx:rels")

    def test_load_refuses_too_large_unzipped(self):  # CDX-XLSXLOAD2AFIX F7, narrowed N1
        self.assertEqual((studio_xlsx.MAX_UNZIPPED, studio_xlsx.MAX_PART), (16 << 20, 16 << 20))
        members = [m("xl/a%d.xml" % i, b"\0" * 15_000, method=8, usize=1 << 20) for i in range(17)]
        with inflate_spy() as made:
            got = studio_xlsx.validate_zip(hand_zip(*members))
        self.assertEqual(got, Refused("too_large:unzipped"))
        self.assertEqual(made, [])

    def test_descriptor_crc_equal_to_signature_accepted(self):  # CDX-XLSXLOAD2AFIX F5
        data = crc_forged(b"media", 0x08074B50)
        self.assertEqual(zlib.crc32(data), 0x08074B50)  # its descriptor starts with the signature bytes
        parts = [m(name, body.encode()) for name, body in xlsx_parts().items()]
        for sig in (b"", b"PK\x07\x08"):
            with self.subTest(sig=sig):
                got = studio_xlsx.validate_zip(hand_zip(*parts, m("xl/media/a.bin", data, flags=8, sig=sig)))
                self.assertIsInstance(got, dict)
                self.assertEqual(got["xl/media/a.bin"], data)
                bad = m("xl/media/a.bin", data, flags=8, sig=sig, desc=(0x08074B50, len(data) + 1, len(data)))
                self.assertEqual(studio_xlsx.validate_zip(hand_zip(*parts, bad)), Refused("not_xlsx:size"))

    def test_gate_runs_on_every_part_openpyxl_reads(self):  # N3: openpyxl never gets an ungated part
        extra = {"xl/sharedStrings.xml": '<sst xmlns="%s"/>' % MAIN_NS,
                 "xl/styles.xml": '<styleSheet xmlns="%s"/>' % MAIN_NS}
        parts = xlsx_parts()
        parts.update(extra)
        deep = "<a>" * studio_xlsx.MAX_DEPTH + "</a>" * studio_xlsx.MAX_DEPTH

        def deepen(body):  # MAX_DEPTH nested elements right inside the root: one level too deep
            end = body.index(">")
            if body[end - 1] == "/":
                return body[:end - 1] + ">" + deep + "</%s>" % body[1:end - 1].split()[0]
            return body[:end + 1] + deep + body[end + 1:]

        for name, body in parts.items():
            with self.subTest(part=name):
                self.refused(xlsx_bytes({**extra, name: deepen(body)}), "too_large:depth")
        with mock.patch.object(studio_xlsx, "_gate", wraps=studio_xlsx._gate) as gate:
            with openpyxl_spy(side_effect=ValueError) as load:
                self.assertEqual(studio_xlsx.load_xlsx(xlsx_bytes(extra)), Refused("load_failed"))
        gated = [bytes(call.args[0]) for call in gate.call_args_list]
        given = zipfile.ZipFile(load.call_args.args[0])
        self.assertEqual(sorted(given.namelist()), sorted(parts))
        for name in given.namelist():
            self.assertIn(given.read(name), gated, name)

    def test_load_refuses_too_many_distinct_names(self):  # openpyxl caches each expanded name
        def distinct(n):
            return self.sheet("<worksheet>%s</worksheet>" % "".join("<e%d/>" % i for i in range(n)))

        self.passes(distinct(studio_xlsx.MAX_NAMES_PART - 1))
        self.refused(distinct(studio_xlsx.MAX_NAMES_PART), "too_large:names")

    def test_load_refuses_part_over_max_part(self):  # N1: one XML part over MAX_PART
        body = "<worksheet>%s</worksheet>" % ("<r/>" * 200)
        self.assertGreater(len(body), max(len(v) for v in xlsx_parts().values()))
        with mock.patch.object(studio_xlsx, "MAX_PART", len(body)):
            self.passes(self.sheet(body))
            self.refused(self.sheet(body + " "), "too_large:part")

    def test_load_matches_resolved_names_not_prefixes(self):  # N2
        ct = ('<c:Types xmlns:c="%s"><c:Default Extension="xml" ContentType="application/xml"/>'
              '<c:Override PartName="/xl/workbook.xml" ContentType="%s"/></c:Types>' % (CT_NS, WB_TYPE))
        wb = ('<x:workbook xmlns:x="%s" xmlns:q="%s"><x:sheets><x:sheet name="S1" sheetId="1" q:id="rId1"/>'
              '</x:sheets></x:workbook>' % (MAIN_NS, REL_NS))
        self.passes(xlsx_bytes({"[Content_Types].xml": ct, "xl/workbook.xml": wb}))
        self.refused(xlsx_bytes({"xl/workbook.xml": wb.replace(REL_NS, "urn:other")}), "not_xlsx:sheet_target")
        self.refused(xlsx_bytes({"[Content_Types].xml": content_types(
            '<o:Override xmlns:o="urn:o" PartName="/xl/a.xml" ContentType="application/xml"/>')}),
            "not_xlsx:content_types")
        self.refused(self.book('<o:sheets xmlns:o="urn:o"/><sheets><sheet name="S1" sheetId="1" r:id="rId1"/>'
                               '</sheets>'), "not_xlsx:workbook")


SST_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"


def sheet_data(rows):
    return {"xl/worksheets/sheet1.xml": '<worksheet xmlns="%s"><sheetData>%s</sheetData></worksheet>' % (MAIN_NS, rows)}


def grid(*rows, strings=None, more=None):
    """An archive whose sheet1 holds these rows (each a row's inner XML); strings is the si count
    of an added xl/sharedStrings.xml (with its content-type override), or a ready sharedStrings
    body; more is a dict of parts set last."""
    changes = sheet_data("".join('<row r="%d">%s</row>' % (i, row) for i, row in enumerate(rows, 1)))
    if type(strings) is int:
        strings = '<sst xmlns="%s">%s</sst>' % (MAIN_NS, "<si><t>s</t></si>" * strings)
    if strings is not None:
        changes["xl/sharedStrings.xml"] = strings
        changes["[Content_Types].xml"] = content_types(
            '<Override PartName="/xl/sharedStrings.xml" ContentType="%s"/>' % SST_TYPE)
    changes.update(more or {})
    return xlsx_bytes(changes)


def shared(cell, si="0", ref=None, text=""):
    attrs = ' si="%s"' % si if si is not None else ""
    attrs += ' ref="%s"' % ref if ref is not None else ""
    return '<c r="%s"><f t="shared"%s>%s</f></c>' % (cell, attrs, text)


class BoundTests(unittest.TestCase):  # XLSXBOUND1: X1-X3 in our own pass, before openpyxl
    def refused(self, raw, reason):
        self.assertEqual(studio_xlsx.validate_zip(raw), Refused(reason))

    def passes(self, raw):
        self.assertIsInstance(studio_xlsx.validate_zip(raw), dict)

    def test_shared_formula_large_range_refused(self):
        raw = grid(shared("A1", ref="A1:GR10000", text="B1+" * 10))  # a 30-character formula
        with mock.patch.object(studio_xlsx.studio_deps, "require") as require:
            self.assertEqual(studio_xlsx.load_xlsx(raw), Refused("too_large:formula"))
        require.assert_not_called()

    def test_shared_formula_small_range_passes_the_gate(self):
        self.passes(grid(shared("A1", ref="A1:A3", text="B1+1"), shared("A2"), shared("A3")))
        # "B1+1": 4 chars, two digit runs (4 more each), one letter run (1 more), the per-cell overhead
        rows = studio_xlsx.MAX_TOTAL_CHARS // (4 + 4 * 2 + 1 + studio_xlsx._SHARED_CELL_CHARS) // 200  # 200 columns: A-GR
        self.passes(grid(shared("A1", ref="A1:GR%d" % rows, text="B1+1")))
        self.refused(grid(shared("A1", ref="A1:GR%d" % (rows + 1), text="B1+1")), "too_large:formula")
        self.refused(grid(shared("A1", ref="A1:GR%d" % rows, text="B1+1"),  # the bound is per part, over masters
                          shared("A2", si="1", ref="A2:A1000", text="B1+1")), "too_large:formula")

    def test_shared_formula_bad_ref_or_orphan_si_refused(self):
        master = shared("A1", ref="A1:A3", text="B1")
        cases = {"malformed": [shared("A1", ref="A1:")], "lower case": [shared("A1", ref="a1:a3")],
                 "row zero": [shared("A1", ref="A0:A3")], "reversed": [shared("A1", ref="B3:A1")],
                 "past the rows": [shared("A1", ref="A1:A10001")], "past the columns": [shared("A1", ref="A1:GS1")],
                 "orphan si": [shared("A1", si="1")], "si twice": [master, shared("A2", ref="A2:A3", text="B2")],
                 "no si": [master.replace(' si="0"', "")], "use with text": [master, shared("A2", text="C9")],
                 "use with space": [master, shared("A2", text=" ")], "use outside ref": [master + shared("B1")],
                 "use without r": [master + '<c><f t="shared" si="0"/></c>']}
        for name, rows in cases.items():  # each item is one row
            with self.subTest(case=name):
                self.refused(grid(*rows), "too_large:formula")
        self.passes(grid("", shared("B2", ref="B2", text="1")))  # a one-cell ref

    def test_shared_master_outside_ref_refused(self):
        for cell in (shared("A1", ref="A2:GR2", text="B1"), shared("C1", ref="A1:B1", text="B1"),
                     shared("A1", ref="B1:C1", text="B1"), '<c><f t="shared" ref="A1:A3" si="0">1</f></c>'):
            with self.subTest(cell=cell):
                self.refused(grid(cell), "too_large:formula")
        self.passes(grid(shared("B1", ref="A1:C1", text="B1")))  # inside, though not at a corner

    def test_shared_translated_growth_charged(self):
        refs = "A1+" * 30 + "A1"  # 31 relative refs, each can grow by 4 row digits and 1 column letter per copy
        quoted = '"%s"' % ("x" * (len(refs) - 2))  # the same length with nothing to translate
        self.refused(grid(shared("A1", ref="A1:A10000", text=refs)), "too_large:formula")
        self.passes(grid(shared("A1", ref="A1:A10000", text=quoted)))
        self.passes(grid(shared("A1", ref="A1:A10000", text="A1+A1")))
        # the worst copy in a MAX_ROWS x MAX_CELLS_PER_ROW grid (master A1, cell GR10000) fits the charge
        for text, worst in (("A1", "GR10000"), ("A1:B2", "GR10000:GS10001"), ("Z99", "HQ10098"), ("1:1", "10000:10000")):
            with self.subTest(text=text):
                self.assertGreaterEqual(studio_xlsx._shared_charge(text) - studio_xlsx._SHARED_CELL_CHARS, len(worst))

    def test_sst_part_from_content_types_override(self):
        decoy = '<sst xmlns="%s" count="99">%s</sst>' % (MAIN_NS, "<si><t>a</t></si>" * 99)
        real = '<sst xmlns="%s"><si><t>a</t></si></sst>' % MAIN_NS
        ct = content_types('<Override PartName="/xl/strs.xml" ContentType="%s"/>'  # openpyxl takes the first
                           '<Override PartName="/xl/sharedStrings.xml" ContentType="%s"/>' % (SST_TYPE, SST_TYPE))
        more = {"[Content_Types].xml": ct, "xl/strs.xml": real}
        cell = '<c r="A1" t="s"><v>%d</v></c>'
        self.refused(grid(cell % 1, strings=decoy, more=more), "not_xlsx:sst_index")
        self.passes(grid(cell % 0, strings=decoy, more=more))
        self.refused(grid(cell % 0, more={"xl/sharedStrings.xml": decoy}), "not_xlsx:sst_index")  # no override

    def test_sst_cell_without_v_refused(self):
        for cell in ('<c r="A1" t="s"/>', '<c r="A1" t="s"><f>1</f></c>', '<c r="A1" t="s"><is><v>0</v></is></c>'):
            with self.subTest(cell=cell):
                self.refused(grid(cell, strings=1), "not_xlsx:sst_index")
        self.refused(grid('<c r="A1" t="s"/>'), "not_xlsx:sst_index")

    def test_cell_order_per_physical_row(self):
        self.refused(grid('<c r="B1"/><c r="A2"/>'), "not_xlsx:cell_order")  # one row, column goes back
        self.refused(grid('<c r="A1"/>', '<c r="B1"/>'), "not_xlsx:cell_order")  # row 1 in two rows
        self.refused(xlsx_bytes(sheet_data('<row><c r="A1"/></row><row><c r="B1"/></row>')), "not_xlsx:cell_order")
        self.refused(xlsx_bytes(sheet_data('<row><c r="A1"/><c r="B2"/></row>')), "not_xlsx:cell_order")
        self.passes(xlsx_bytes(sheet_data('<row><c r="A1"/></row><row><c r="A2"/><c r="B2"/></row><row r="5"/>')))
        for rows in ('<row r="0"/>', '<row r="01"/>', '<row r="x"/>', '<row r="12345678"/>',
                     '<row r="2"/><row r="2"/>', '<row r="3"/><row r="2"/>', '<row r="2"/><row><c r="A1"/></row>'):
            with self.subTest(rows=rows):
                self.refused(xlsx_bytes(sheet_data(rows)), "not_xlsx:cell_order")
        self.refused(xlsx_bytes(sheet_data('<row><row r="1"/></row>')), "not_xlsx:cell")

    def test_sst_index_leading_zeros_ok(self):
        for v in ("0000000000", "01", "0001", "0" * 5000 + "1"):
            with self.subTest(v=v[-12:]):
                self.passes(grid('<c r="A1" t="s"><v>%s</v></c>' % v, strings=2))
        self.refused(grid('<c r="A1" t="s"><v>%s</v></c>' % ("0" * 5000 + "2"), strings=2), "not_xlsx:sst_index")
        body = '<sst xmlns="%s" count="001">%s</sst>' % (MAIN_NS, "<si><t>a</t></si>" * 2)  # a count of 1
        self.passes(grid('<c r="A1" t="s"><v>0</v></c>', strings=body))
        self.refused(grid('<c r="A1" t="s"><v>1</v></c>', strings=body), "not_xlsx:sst_index")

    def test_empty_master_and_second_f_refused(self):
        self.refused(grid(shared("A1", ref="A1:A3")), "too_large:formula")
        self.refused(grid('<c r="A1"><f>1</f><f>2</f></c>'), "not_xlsx:cell")
        self.refused(grid('<c r="A1"><f>1</f><f t="shared" ref="A1:A3" si="0">B1</f></c>'), "not_xlsx:cell")
        self.passes(grid('<c r="A1"><f>1</f><v>1</v></c>'))

    def test_duplicate_cell_coordinate_refused(self):
        self.refused(grid('<c r="A1"/><c r="A1"/>'), "not_xlsx:cell_order")
        self.refused(grid('<c r="A1"/>', '<c r="A1"/>'), "not_xlsx:cell_order")
        for r in ("a1", "A01", "A", "1", "AAAA1", "A1 ", "A12345678"):
            with self.subTest(r=r):
                self.refused(grid('<c r="%s"/>' % r), "not_xlsx:cell_order")

    def test_cell_coordinate_backwards_refused(self):
        self.refused(grid('<c r="B1"/><c r="A1"/>'), "not_xlsx:cell_order")
        self.refused(grid('<c r="A2"/>', '<c r="Z1"/>'), "not_xlsx:cell_order")
        self.passes(grid('<c r="A1"/><c/><c r="C1"/>', '<c r="A2"/>'))  # a cell without r is not checked

    def test_sst_index_negative_or_out_of_range_refused(self):
        for v in ("-1", "2", "1e3", "", " 1", "1234567890"):
            with self.subTest(v=v):
                self.refused(grid('<c r="A1" t="s"><v>%s</v></c>' % v, strings=2), "not_xlsx:sst_index")
        cell = '<c r="A1" t="s"><v>1</v></c>'
        self.passes(grid(cell, strings=2))
        for root in ('<sst xmlns="%s" count="1">', '<sst xmlns="%s" uniqueCount="1" count="9">'):
            with self.subTest(root=root):
                body = (root % MAIN_NS) + "<si><t>a</t></si>" * 2 + "</sst>"
                self.refused(grid(cell, strings=body), "not_xlsx:sst_index")
        body = '<sst xmlns="%s" count="x9">%s</sst>' % (MAIN_NS, "<si><t>a</t></si>" * 2)  # not a count: si decide
        self.passes(grid(cell, strings=body))
        self.refused(grid('<c r="A1" t="s"><v>0<x/>5</v></c>', strings=2), "not_xlsx:cell")
        self.refused(grid('<c r="A1"><f>1<x/>+2</f></c>'), "not_xlsx:cell")

    def test_sst_index_without_shared_strings_part_refused(self):
        self.refused(grid('<c r="A1" t="s"><v>0</v></c>'), "not_xlsx:sst_index")

    def test_existing_valid_workbooks_still_pass(self):
        self.passes(xlsx_bytes())
        self.passes(xlsx_bytes(sheets=3))
        self.passes(grid('<c r="A1" t="s"><v>0</v></c><c r="B1"><f>SUM(C1:C9)</f><v>3</v></c>'
                         '<c r="C1" t="str"><f t="array" ref="C1:C2">A1</f><v>x</v></c><c t="n"><v>-1e3</v></c>',
                         '<c r="A2" t="inlineStr"><is><t>a</t></is></c>' + shared("B2", ref="B2:C3", text="A1*2")
                         + shared("C2"), shared("B3") + shared("C3"), strings=1))


STEP = {"op": "set_cell", "sheet": "S1", "cell": "B2", "value": 7}
TABLE = '<table xmlns="%s" id="1" name="T" displayName="T" ref="A1:B2"><tableColumns count="2">' \
        '<tableColumn id="1" name="h"/><tableColumn id="2" name="v"/></tableColumns></table>' % MAIN_NS


def rels_part(*links):
    """A .rels part of (Type below REL_NS or a full one, Target) pairs; a third item is TargetMode."""
    return '<Relationships xmlns="%s">%s</Relationships>' % (PKG_REL_NS, "".join(
        '<Relationship Id="rId%d" Type="%s" Target="%s"%s/>' % (
            i, link[0] if ":" in link[0] else REL_NS + "/" + link[0], link[1],
            ' TargetMode="%s"' % link[2] if link[2:] else "") for i, link in enumerate(links, 1)))


def sheet_part(rows="", after="", before=""):
    return '<worksheet xmlns="%s" xmlns:r="%s" xmlns:x="urn:x">%s<sheetData>%s</sheetData>%s</worksheet>' % (
        MAIN_NS, REL_NS, before, rows, after)


def workbook_part(more="", sheets=("S1",)):
    decl = "".join('<sheet name="%s" sheetId="%d" r:id="rId%d"/>' % (name, i, i) for i, name in enumerate(sheets, 1))
    return '<workbook xmlns="%s" xmlns:r="%s"><sheets>%s</sheets>%s</workbook>' % (MAIN_NS, REL_NS, decl, more)


def shared_rows(*texts, kind="shared"):
    """One cell a row in column A, each the master of its own formula (kind "": a normal formula)."""
    return "".join('<row r="%d">%s</row>' % (at, shared("A%d" % at, str(at), "A%d" % at, text) if kind else
                                             '<c r="A%d"><f>%s</f></c>' % (at, text)) for at, text in enumerate(texts, 1))


def names_part(*names, more="", sheets=("S1",)):
    """The workbook part with defined names: (name, localSheetId or None, text, other attributes if any)."""
    return workbook_part("<definedNames>%s</definedNames>%s" % ("".join('<definedName name="%s"%s %s>%s</definedName>' % (
        name, "" if sheet is None else ' localSheetId="%s"' % sheet,
        other[0] if other else 'hidden="1"' if name == "_xlnm._FilterDatabase" else "", text)
        for name, sheet, text, *other in names), more), sheets)


def editable_bytes(changes=None, **parts):
    """A workbook derive_xlsx takes (one sheet, S1); sheet, book, rels and sheet_rels replace a part."""
    where = {"sheet": "xl/worksheets/sheet1.xml", "book": "xl/workbook.xml", "rels": "xl/_rels/workbook.xml.rels",
             "sheet_rels": "xl/worksheets/_rels/sheet1.xml.rels"}
    base = {"_rels/.rels": rels_part(("officeDocument", "xl/workbook.xml")),
            "xl/worksheets/sheet1.xml": sheet_part('<row r="1"><c r="A1"><v>1</v></c></row>')}
    base.update({where[key]: body for key, body in parts.items()})
    base.update(changes or {})
    return xlsx_bytes(base)


def custom_file(*properties):
    """A workbook derive_xlsx takes with custom properties P0, P1 ...: (more attributes, type, XML of the value)."""
    return editable_bytes({
        "_rels/.rels": rels_part(("officeDocument", "xl/workbook.xml"), ("custom-properties", "docProps/custom.xml")),
        "docProps/custom.xml": '<Properties xmlns="%s/custom-properties" xmlns:v="%s/docPropsVTypes">%s</Properties>' % (
            (REL_NS.replace("relationships", "").rstrip("/"),) * 2 + ("".join(
                '<property fmtid="{D5CDD505-2E9C-101B-9397-08002B2CF9AE}" pid="%d" name="P%d"%s><v:%s>%s</v:%s></property>'
                % (i + 2, i, more, kind, value, kind) for i, (more, kind, value) in enumerate(properties)),))},
        book=workbook_part("<calcPr/>"))


class DeriveRefusalTests(unittest.TestCase):  # XLSXDERIVE1: decided on the file, before openpyxl
    def refused(self, raw, reason):
        with mock.patch.object(studio_xlsx.studio_deps, "require") as require:
            self.assertEqual(studio_xlsx.derive_xlsx(raw, [STEP]), Refused(reason))
        require.assert_not_called()

    def scanned(self, raw):
        """What the scan of a file it accepts counts."""
        manifest = studio_xlsx.validate_zip(raw)
        self.assertIsInstance(manifest, dict)
        return studio_xlsx._editable(manifest)

    def test_refuses_a_sheet_that_repeats_a_single_element(self):  # CDX-XLSXDERIVE1RLFIX3 F3
        for name, more in (("sheetPr", ""), ("dimension", ' ref="A1"'), ("sheetViews", ""), ("sheetFormatPr", ""),
                           ("sheetData", ""), ("autoFilter", ' ref="A1:B2"'), ("mergeCells", ""), ("dataValidations", ""),
                           ("hyperlinks", ""), ("printOptions", ""), ("pageMargins", ""), ("pageSetup", "")):
            one = "<%s%s/>" % (name, more)
            with self.subTest(name=name):
                self.assertNotIsInstance(self.scanned(editable_bytes(sheet=sheet_part(after=one * (name != "sheetData")))),
                                         Refused)
                self.refused(editable_bytes(sheet=sheet_part(after=one * (1 + (name != "sheetData")))), "not_editable:content")
        self.refused(editable_bytes(sheet=sheet_part(after='<pageMargins/><x:y xmlns:x="%s"/><pageMargins/>' % MAIN_NS)),
                     "not_editable:content")
        self.assertNotIsInstance(self.scanned(editable_bytes(sheet=sheet_part(
            before="<cols/><cols/>", after='<conditionalFormatting sqref="A1"/><conditionalFormatting sqref="B1"/>'))), Refused)

    STYLES = (("fonts", "<font/>", 20_000), ("fills", "<fill/>", 20_000), ("borders", "<border/>", 20_000),
              ("cellStyleXfs", "<xf/>", 20_000), ("cellStyles", "<cellStyle/>", 20_000), ("numFmts", "<numFmt/>", 20_000),
              ("dxfs", "<dxf/>", 20_000), ("cellXfs", "<xf/>", 65_000))

    def styled(self, text, root='styleSheet xmlns="%s"' % MAIN_NS):
        return editable_bytes({"xl/styles.xml": "<%s>%s</%s>" % (root, text, root.split()[0])}, rels=rels_part(
            ("worksheet", "worksheets/sheet1.xml"), ("styles", "styles.xml")))

    def loads(self, raw):
        """(What derive_xlsx says, whether it called openpyxl's loader), with a stub for openpyxl."""
        stub = mock.Mock()
        stub.load_workbook.side_effect = ValueError("stub")
        with mock.patch.dict(sys.modules, {"openpyxl": stub}), \
                mock.patch.object(studio_xlsx.studio_deps, "require", return_value=None):
            got = studio_xlsx.derive_xlsx(raw, [STEP])
        return got, stub.load_workbook.called

    def test_derive_refuses_a_styles_table_over_its_cap_before_the_load(self):  # CLREV-XLSXDERIVE1FIX9 F1
        for table, one, cap in self.STYLES:
            with self.subTest(table=table):
                full = "<%s>%s</%s>" % (table, one * cap, table)
                self.assertTrue(self.loads(self.styled(full))[1])  # at the cap openpyxl gets it
                over = self.styled(full.replace("</", one + "</"))
                self.assertEqual(self.loads(over), (Refused("too_large:part"), False))
                self.assertIsInstance(studio_xlsx.validate_zip(over), dict)  # load_xlsx still takes the file

    def test_derive_refuses_styles_over_all_elements_before_the_load(self):  # CLREV-XLSXDERIVE1FIX9 F1
        text = "<colors><indexedColors>%s</indexedColors></colors>" % ("<rgbColor/>" * 399_997)  # a table of no cap
        self.assertTrue(self.loads(self.styled(text))[1])  # with the root 400,000
        self.assertEqual(self.loads(self.styled(text + "<x/>")), (Refused("too_large:part"), False))
        with mock.patch.object(studio_xlsx, "MAX_STYLE_ELEMENTS", 12):
            for text in ("<fonts>%s</fonts><x/>" % ("<font><b/><i/></font>" * 3),  # what is in a record counts too
                         "<x>%s</x>" % ("<y/>" * 10), "<extLst><ext>%s</ext></extLst>" % ("<y/>" * 9)):
                with self.subTest(text=text):
                    self.scanned(self.styled(text))
                    self.refused(self.styled(text + "<x/>"), "too_large:part")

    def test_derive_counts_style_records_as_openpyxl_finds_them(self):  # CLREV-XLSXDERIVE1FIX9 F1: odd forms
        with mock.patch.multiple(studio_xlsx, MAX_STYLE_RECORDS=3, MAX_CELL_FORMATS=4):
            for text in ("<fonts><font/><font/></fonts><fonts><font/>%s</fonts>",  # one table twice
                         '<y:fonts xmlns:y="urn:y"><font/><font/><font/>%s</y:fonts>',  # another namespace
                         '<fonts xmlns:y="urn:y"><y:a/><b/><font></font>%s</fonts>',  # not a font, but read as one
                         '<fonts count="1"><font><b/><i/></font><font/> <!-- --><font/>%s</fonts>',  # a false count
                         "<cellXfs><xf/><xf/><xf/><xf/>%s</cellXfs>"):
                with self.subTest(text=text):
                    self.scanned(self.styled(text % ""))
                    self.refused(self.styled(text % "<font/>"), "too_large:part")
                    self.refused(self.styled(text % "<font/>", root='q:any xmlns:q="urn:q"'), "too_large:part")
            self.scanned(self.styled("<fonts><font/></fonts><fills><fill/><fill/></fills><borders><border/><border/></borders>"))
            self.scanned(self.styled("<x><fonts>%s</fonts></x>" % ("<font/>" * 5)))  # openpyxl does not look there

    def test_derive_refuses_macro_file(self):
        self.refused(xlsx_bytes({"[Content_Types].xml": content_types().replace(WB_TYPE, MACRO_TYPE)}), "macro")
        self.refused(editable_bytes({"xl/vbaProject.bin": b"x"}), "macro")
        links = ("worksheet", "worksheets/sheet1.xml")
        for kind, target, name in (("http://schemas.microsoft.com/office/2006/relationships/vbaProject", "a.bin", "xl/a.bin"),
                                   ("http://schemas.microsoft.com/office/2006/relationships/VBAPROJECT", "/xl/b.bin", "xl/b.bin")):
            with self.subTest(target=target):  # a macro part under an innocent name
                self.refused(editable_bytes({name: b"x"}, rels=rels_part(links, (kind, target))), "macro")

    def test_derive_refuses_file_with_picture_or_chart(self):
        drawing = {"xl/drawings/drawing1.xml": "<wsDr/>", "xl/media/image1.png": b"\x89PNG"}
        element = sheet_part(after='<drawing r:id="rId1"/>')
        rel = rels_part(("drawing", "../drawings/drawing1.xml"))
        self.refused(editable_bytes(drawing, sheet=element, sheet_rels=rel), "not_editable:relation")
        self.refused(editable_bytes({"xl/charts/chart1.xml": "<chartSpace/>", **drawing}, sheet_rels=rel),
                     "not_editable:relation")
        self.refused(editable_bytes(sheet=element), "not_editable:content")
        for name in ("xl/media/image1.png", "xl/charts/chart1.xml", "xl/comments1.xml", "customXml/item1.xml",
                     "xl/printerSettings/p1.bin", "xl/worksheets/_rels/sheet9.xml.rels"):
            with self.subTest(name=name):  # a part nothing names
                body = rels_part() if name.endswith(".rels") else "<a/>"
                self.refused(editable_bytes({name: body}), "not_editable:part")

    def test_derive_refuses_bad_zip(self):
        for raw in (b"", b"PK", b"not a zip", editable_bytes()[:-1]):
            with self.subTest(raw=raw[:9]):
                self.refused(raw, "not_xlsx:eocd")
        for raw in (None, "text", 5, bytearray(b"x")):
            with self.subTest(raw=raw):
                self.refused(raw, "bad_input:data")

    def test_derive_refuses_unknown_relationship(self):
        sheet, root = ("worksheet", "worksheets/sheet1.xml"), ("officeDocument", "xl/workbook.xml")
        part = {"xl/p.xml": "<a/>"}
        self.refused(editable_bytes({**part, "_rels/.rels": rels_part(root, ("thumbnail", "xl/p.xml"))}),
                     "not_editable:relation")
        self.refused(editable_bytes({"_rels/.rels": rels_part(root, ("extended-properties", "http://x/", "External"))}),
                     "not_editable:relation")
        self.refused(editable_bytes(part, rels=rels_part(sheet, ("pivotCacheDefinition", "p.xml"))),
                     "not_editable:relation")
        self.refused(editable_bytes(part, rels=rels_part(sheet, ("styles", "p.xml"))),  # not where openpyxl reads it
                     "not_editable:relation")
        self.refused(editable_bytes(sheet_rels=rels_part(("hyperlink", "sheet1.xml"))), "not_editable:relation")
        self.refused(editable_bytes(sheet_rels=rels_part(("table", "http://x/", "External"))), "not_editable:relation")

    def test_derive_refuses_relationship_to_missing_part(self):
        self.refused(editable_bytes(rels=rels_part(("worksheet", "worksheets/sheet1.xml"), ("styles", "styles.xml"))),
                     "not_editable:relation")

    def test_derive_refuses_sheet_relations_that_do_not_match_the_sheets(self):
        one, two = ("worksheet", "worksheets/sheet1.xml"), ("worksheet", "worksheets/sheet2.xml")
        extra = {"xl/worksheets/sheet2.xml": sheet_part()}
        self.assertEqual(sorted(self.scanned(editable_bytes(
            extra, book=workbook_part(sheets=("S1", "S2")), rels=rels_part(one, two)))[0]), ["S1", "S2"])
        self.refused(editable_bytes(extra, rels=rels_part(one, two)), "not_editable:relation")  # a sheet not declared
        self.refused(editable_bytes(book=workbook_part(sheets=("S1", "S2")), rels=rels_part(one, one)),
                     "not_editable:relation")  # one part, two sheets
        self.refused(editable_bytes(extra, book=workbook_part(sheets=("S1", "S1")), rels=rels_part(one, two)),
                     "not_editable:relation")  # one name, two sheets

    def table(self, body=TABLE, count=1, **changes):
        tail = '<tableParts count="1">%s</tableParts>' % ('<tablePart r:id="rId1"/>' * count)
        return editable_bytes({"xl/tables/table1.xml": body, **changes}, sheet=sheet_part(after=tail),
                              sheet_rels=rels_part(("table", "../tables/table1.xml")))

    def test_derive_refuses_table_openpyxl_would_lose(self):
        self.assertEqual(self.scanned(self.table())[0]["S1"]["tables"], 1)
        self.refused(self.table(count=0), "not_editable:relation")
        self.refused(self.table(count=2), "not_editable:relation")
        self.refused(self.table(**{"xl/tables/_rels/table1.xml.rels": rels_part(("queryTable", "table1.xml"))}),
                     "not_editable:relation")
        self.refused(self.table(TABLE.replace("</table>", "<extLst/></table>")), "not_editable:content")
        self.refused(self.table(TABLE.replace('ref="A1:B2"', 'ref="?"')), "not_editable:content")

    def test_derive_refuses_sheet_content_openpyxl_drops(self):
        row = '<row r="1">%s</row>'
        for sheet in (sheet_part(after="<x:odd/>"), sheet_part(before="<sheetViews><x:odd/></sheetViews>"),
                      sheet_part(after="<extLst/>"), sheet_part(after="<ignoredErrors/>"),
                      sheet_part(after="<protectedRanges/>"), sheet_part(after='<legacyDrawing r:id="rId1"/>'),
                      sheet_part(after="<conditionalFormatting><cfRule><extLst/></cfRule></conditionalFormatting>"),
                      sheet_part("<c/>"), sheet_part(row % '<c r="A1"><extLst/></c>'),
                      sheet_part(row % '<c r="A1"><t>a</t></c>'),
                      sheet_part(row % '<c r="A1" t="inlineStr"><is><r><t>a</t></r></is></c>'),
                      sheet_part(row % '<c r="A1" t="inlineStr"><is><t>a</t><rPh/></is></c>')):
            with self.subTest(sheet=sheet[-90:]):
                self.refused(editable_bytes(sheet=sheet), "not_editable:content")

    def test_derive_refuses_formula_without_text(self):
        cells = '<row r="1"><c r="A1"><f%s>%s</f><v>1</v></c></row>'
        self.refused(editable_bytes(sheet=sheet_part(cells % ("", ""))), "not_editable:content")
        self.refused(editable_bytes(sheet=sheet_part(cells % (' t="array" ref="A1"', ""))), "not_editable:content")
        self.assertEqual(self.scanned(editable_bytes(sheet=sheet_part(cells % ("", "1+1"))))[0]["S1"]["cells"], 1)

    def test_derive_refuses_ranges_over_the_cell_cap_or_malformed(self):
        merge, link = '<mergeCells><mergeCell ref="%s"/></mergeCells>', '<hyperlinks><hyperlink ref="%s"/></hyperlinks>'
        for form in (merge, link):
            for ref in ("A1:GR1001", "A1:GR900"):  # 200,200 cells; 180,000
                with self.subTest(form=form[:12], ref=ref):
                    raw = editable_bytes(sheet=sheet_part(after=form % ref))
                    if ref == "A1:GR900":
                        self.scanned(raw)
                    else:
                        self.refused(raw, "too_large:cells")
            for ref in ("", "A1:", "B1:A1", "A2:A1", "A1:B2:C3", "a1", "A1 B1", "A0", "\u0661"):
                with self.subTest(form=form[:12], ref=ref):
                    self.refused(editable_bytes(sheet=sheet_part(after=form % ref)), "not_editable:content")
        self.refused(editable_bytes(sheet=sheet_part(after=merge % "A1:GR900" + link % "A1:GR900")), "too_large:cells")

    def test_derive_refuses_rich_or_phonetic_shared_strings(self):
        kind = content_types('<Override PartName="/xl/sharedStrings.xml" ContentType="%s"/>' % SST_TYPE)
        rels = rels_part(("worksheet", "worksheets/sheet1.xml"), ("sharedStrings", "sharedStrings.xml"))
        for item, ok in (("<t>a</t>", True), ("<r><t>a</t></r>", False), ("<t>a</t><rPh><t>b</t></rPh>", False),
                         ("<t>a</t><phoneticPr/>", False)):
            with self.subTest(item=item):
                raw = editable_bytes({"xl/sharedStrings.xml": '<sst xmlns="%s"><si>%s</si></sst>' % (MAIN_NS, item),
                                      "[Content_Types].xml": kind}, rels=rels)
                if ok:
                    self.scanned(raw)
                else:
                    self.refused(raw, "not_editable:content")

    def test_derive_refuses_custom_property_of_unknown_type(self):
        root = rels_part(("officeDocument", "xl/workbook.xml"), ("custom-properties", "docProps/custom.xml"))
        for kind in ("lpwstr", "i4", "r8", "bool", "filetime", "blob", "vector"):
            with self.subTest(kind=kind):
                raw = editable_bytes({"_rels/.rels": root, "docProps/custom.xml":
                                      '<Properties xmlns:v="urn:v"><property name="p"><v:%s>1</v:%s></property></Properties>'
                                      % (kind, kind)})
                if kind in ("blob", "vector"):
                    self.refused(raw, "not_editable:content")
                else:
                    self.assertEqual(self.scanned(raw)[1]["properties"], 1)

    def test_derive_refuses_a_custom_property_linked_to_a_cell(self):  # CDX-XLSXDERIVE1RL F2
        for kind, value in (("lpwstr", "hello"), ("r8", "5"), ("i4", "5"), ("lpwstr", "")):
            for link in ("N", ""):
                with self.subTest(kind=kind, value=value, link=link):
                    self.refused(custom_file((' linkTarget="%s"' % link, kind, value)), "not_editable:content")

    def test_derive_refuses_workbook_content_openpyxl_drops(self):
        for element in ("externalReferences", "pivotCaches", "customWorkbookViews", "webPublishing", "fileSharing"):
            with self.subTest(element=element):
                self.refused(editable_bytes(book=workbook_part("<%s/>" % element)), "not_editable:content")
        self.scanned(editable_bytes(book=workbook_part("<calcPr/><extLst><ext/></extLst>")))

    def test_derive_refuses_defined_names_openpyxl_drops(self):
        long = ",".join(["S1!$A$1"] * 250)  # 1,999 characters
        for name in (("N", "1", "S1!$A$1"), ("N", "-1", "1"), ("N", "x", "1"), ("N", "", "1"),
                     ("_xlnm.Print_Area", None, "S1!$A$1"), ("_xlnm.Print_Area", "0", "S1!A1"),
                     ("_xlnm.Print_Area", "0", "OFFSET(S1!$A$1,1,1)"), ("_xlnm.Print_Area", "0", "#REF!"),
                     ("_xlnm.Print_Area", "0", long + ",S1!$A$1"), ("_xlnm.Print_Titles", "0", "S1!$A$1"),
                     ("_xlnm.Print_Titles", "0", "'" * 5000), ("_xlnm.Print_Titles", "0", ""),
                     ("_xlnm.Criteria", "0", "S1!$A$1"), ("_XLNM.Print_Area", "0", "S1!$A$1")):
            with self.subTest(name=name[0], sheet=name[1], text=name[2][:20]):
                self.refused(editable_bytes(book=names_part(name)), "not_editable:names")
        self.assertEqual(self.scanned(editable_bytes(book=names_part(
            ("N", None, "S1!$A$1"), ("L", "0", "1"), ("_xlnm.Print_Area", "0", long),
            ("_xlnm.Print_Titles", "0", "'a''b'!$A:$B,S1!$1:$2"), ("_xlnm._FilterDatabase", "0", "S1!$A$1"))))[1],
            {"names": 2, "areas": 1, "titles": 2, "properties": 0})

    def test_scan_never_raises_past_the_public_function(self):
        with mock.patch.object(studio_xlsx, "_editable", side_effect=RuntimeError("SECRET")):
            self.assertEqual(studio_xlsx.derive_xlsx(editable_bytes(), [STEP]), Refused("edit_failed"))

    def test_derive_refuses_a_formula_longer_than_excel_takes(self):  # CLREV-XLSXDERIVE1FIX2 F1
        cell = '<row r="1"><c r="A1"><f%s>%%s</f><v>1</v></c></row>'
        rule = '<conditionalFormatting sqref="A1"><cfRule type="expression" priority="1"><formula>%s</formula></cfRule>' \
               '</conditionalFormatting>'
        check = '<dataValidations count="1"><dataValidation type="custom" sqref="A1"><formula%d>%%s</formula%d>' \
                '</dataValidation></dataValidations>'
        column = TABLE.replace('name="h"/>', 'name="h">\n <calculatedColumnFormula>%s</calculatedColumnFormula>\n </tableColumn>')
        files = {"table": lambda text: self.table(column % text),
                 "name": lambda text: editable_bytes(book=names_part(("N", None, text)))}
        for attrs in ("", ' t="array" ref="A1"', ' t="shared" si="0" ref="A1"', ' t="dataTable" ref="A1" r1="C1"'):
            files["cell" + attrs] = lambda text, attrs=attrs: editable_bytes(sheet=sheet_part(cell % attrs % text))
        for name, after in (("rule", rule), ("check 1", check % (1, 1)), ("check 2", check % (2, 2))):
            files[name] = lambda text, after=after: editable_bytes(sheet=sheet_part(after=after % text))
        for name, made in files.items():
            for letter in ("a", "&#97;"):  # the length is that of the text, not of the XML
                with self.subTest(name=name, letter=letter):
                    self.scanned(made('"%s"' % (letter * 8190)))
                    self.refused(made('"%s"' % (letter * 8191)), "too_large:formula")
        self.refused(editable_bytes(sheet=sheet_part(shared_rows("T[x]+" * 200_000 + "1"))), "too_large:formula")

    def test_derive_caps_the_work_of_all_shared_formulas(self):  # CLREV-XLSXDERIVE1FIX2 F1
        text = "T[x]+" * 400 + "1"  # 401 * 2001: three are under the cap, four are over it
        two = {"book": workbook_part(sheets=("S1", "S2")),
               "rels": rels_part(("worksheet", "worksheets/sheet1.xml"), ("worksheet", "worksheets/sheet2.xml"))}

        def made(first, second=None):
            other = {} if second is None else {"xl/worksheets/sheet2.xml": sheet_part(shared_rows(*second))}
            return editable_bytes(other, sheet=sheet_part(shared_rows(*first)), **(two if other else {}))

        for formula in (text, text.replace("[", "&#91;")):
            self.scanned(made([formula] * 3))
            self.refused(made([formula] * 4), "too_large:formulas")
            self.scanned(made([formula] * 2, [formula]))
            self.refused(made([formula] * 2, [formula] * 2), "too_large:formulas")
        self.scanned(editable_bytes(sheet=sheet_part(shared_rows(*[text] * 20, kind=""))))  # openpyxl does not read these
        few = made(["T[x]+1", "SUM(T[[a]:[b]])"], ["1+1"])  # 2 * 6 + 4 * 15 + 1 * 3
        with mock.patch.object(studio_xlsx, "MAX_FORMULA_WORK", 75):
            self.scanned(few)
        with mock.patch.object(studio_xlsx, "MAX_FORMULA_WORK", 74):
            self.refused(few, "too_large:formulas")

    def test_derive_charges_each_further_cell_like_its_master(self):  # CDX-XLSXDERIVE1RL F6
        master = shared("A1", "0", "A1:A4", "1+1") + shared("B1", "1", "B1:B4", "10+10")
        for more, work in (("", 8), (shared("A2"), 11), (shared("A2") + shared("B2", "1"), 16)):
            raw = editable_bytes(sheet=sheet_part('<row r="1">%s</row><row r="2">%s</row>' % (master, more)))
            with self.subTest(more=more):
                with mock.patch.object(studio_xlsx, "MAX_FORMULA_WORK", work):
                    self.scanned(raw)
                with mock.patch.object(studio_xlsx, "MAX_FORMULA_WORK", work - 1):
                    self.refused(raw, "too_large:formulas")


class FormatAndRelationTests(unittest.TestCase):  # XLSXDERIVE1: the limits of REVDOWN1 rows 287, 288 and the gaps
    def refused(self, raw, reason):
        with mock.patch.object(studio_xlsx.studio_deps, "require") as require:
            self.assertEqual(studio_xlsx.load_xlsx(raw), Refused(reason))
        require.assert_not_called()

    def styles(self, code, count, tag="cellXfs"):
        return xlsx_bytes({"xl/styles.xml": '<styleSheet xmlns="%s"><numFmts><numFmt numFmtId="164" formatCode="%s"/>'
                           '</numFmts><%s>%s</%s></styleSheet>' % (MAIN_NS, code, tag, '<xf numFmtId="164"/>' * count, tag)})

    def test_format_code_length_is_capped(self):
        self.assertIsInstance(studio_xlsx.validate_zip(self.styles("[" * 255, 1)), dict)
        self.refused(self.styles("[" * 256, 1), "too_large:format_code")
        self.refused(self.styles("[" * 200_000, 0), "too_large:format_code")

    def test_format_length_times_cell_formats_is_capped(self):
        most = studio_xlsx.MAX_FORMAT_WORK // 250
        self.assertIsInstance(studio_xlsx.validate_zip(self.styles("0" * 250, most)), dict)
        for tag in ("cellXfs", "cellStyleXfs"):
            with self.subTest(tag=tag):
                self.refused(self.styles("0" * 250, most + 1, tag), "too_large:formats")

    def test_only_worksheet_relationships_are_followed(self):
        links = xlsx_parts()["xl/_rels/workbook.xml.rels"]
        for kind in ("chartsheet", "dialogsheet", "drawing", "Worksheet", "worksheet/", ""):
            with self.subTest(kind=kind):
                self.refused(xlsx_bytes({"xl/_rels/workbook.xml.rels": links.replace(REL_NS + "/worksheet", (
                    REL_NS + "/" + kind) if kind else "")}), "not_xlsx:sheet_type")

    def test_chart_sheet_with_many_drawings_refused_before_the_library(self):  # XLSXLIB1 F2
        links = xlsx_parts()["xl/_rels/workbook.xml.rels"].replace("/worksheet\"", "/chartsheet\"")
        raw = xlsx_bytes({"xl/_rels/workbook.xml.rels": links, "xl/drawings/drawing1.xml": "<wsDr/>",
                          "xl/worksheets/_rels/sheet1.xml.rels":
                          rels_part(*[("drawing", "../drawings/drawing1.xml")] * 1500)})
        self.refused(raw, "not_xlsx:sheet_type")

    def test_malformed_extra_field_in_the_central_directory_refused(self):
        raw = hand_zip(m("a.xml"))
        start, end = raw.index(b"PK\x01\x02"), raw.index(b"PK\x05\x06")
        for extra, reason in ((b"\x02", "not_xlsx:extra"), (b"\x02\x00\x00", "not_xlsx:extra"),
                              (b"\x02\x00\x04\x00a", "not_xlsx:extra"), (b"\x01\x00\x00\x00", "not_xlsx:zip64"),
                              (b"\x02\x00\x01\x00a", "not_xlsx:content_types")):  # well formed: the next check decides
            with self.subTest(extra=extra):
                head = bytearray(raw[start:end])
                struct.pack_into("<H", head, 30, len(extra))
                tail = bytearray(raw[end:])
                struct.pack_into("<L", tail, 12, len(head) + len(extra))
                self.refused(raw[:start] + bytes(head) + extra + bytes(tail), reason)

    def test_content_type_and_relationship_records_are_capped(self):
        most = 2 * studio_xlsx.MAX_MEMBERS
        default = '<Default Extension="a" ContentType="b"/>'
        for count, reason in ((most - 2, None), (most - 1, "too_large:records")):  # and the two of content_types()
            with self.subTest(part="types", count=count):
                raw = xlsx_bytes({"[Content_Types].xml": content_types(default * count)})
                self.assertEqual(getattr(studio_xlsx.validate_zip(raw), "reason", None), reason)
        for count, reason in ((most, None), (most + 1, "too_large:records")):
            with self.subTest(part="rels", count=count):
                raw = xlsx_bytes({"xl/_rels/workbook.xml.rels": rels_part(
                    *[("worksheet", "worksheets/sheet1.xml")] * count)})
                self.assertEqual(getattr(studio_xlsx.validate_zip(raw), "reason", None), reason)


class DeriveTests(unittest.TestCase):  # XLSXDERIVE1: on the real openpyxl; without it one typed refusal
    def setUp(self):
        self.real = openpyxl_importable()

    def made(self, fill=lambda wb, ws: None):
        """The bytes openpyxl saves for a one-sheet workbook S1 (A1 = 1) after fill(workbook, sheet)."""
        import openpyxl
        wb = openpyxl.Workbook()
        wb.active.title = "S1"
        wb.active["A1"] = 1
        fill(wb, wb.active)
        out = io.BytesIO()
        wb.save(out)
        return out.getvalue()

    def absent(self):
        """Without openpyxl: say so, and check the one typed refusal instead."""
        if not self.real:
            self.assertEqual(studio_xlsx.derive_xlsx(editable_bytes(), [STEP]), MISSING)
        return not self.real

    def derived(self, raw, steps=(STEP,)):
        import openpyxl
        out = studio_xlsx.derive_xlsx(raw, list(steps))
        self.assertIsInstance(out, bytes, str(out)[:80])
        return out, openpyxl.load_workbook(io.BytesIO(out))

    def test_library_missing_is_one_typed_refusal(self):
        with library(False):
            self.assertEqual(studio_xlsx.derive_xlsx(editable_bytes(), [STEP]), MISSING)

    def test_derive_output_over_cap_refused(self):
        if self.absent():
            return
        raw = self.made()
        size = len(studio_xlsx.derive_xlsx(raw, [STEP]))
        with mock.patch.object(studio_xlsx, "MAX_OUTPUT", size):
            self.assertIsInstance(studio_xlsx.derive_xlsx(raw, [STEP]), bytes)
        with mock.patch.object(studio_xlsx, "MAX_OUTPUT", size - 1):
            self.assertEqual(studio_xlsx.derive_xlsx(raw, [STEP]), Refused("too_large"))

    def test_derive_bad_step_returns_no_bytes(self):
        if self.absent():
            return
        raw = self.made()
        for steps, reason in (([STEP, {"op": "SECRET"}], "unknown_step"), ([STEP, {**STEP, "sheet": "x"}], "unknown_sheet"),
                              ("zz", "bad_input:steps"), (None, "bad_input:steps"), ([None], "bad_input:step"),
                              ([{**STEP, "value": float("nan")}], "bad_input:value")):
            with self.subTest(reason=reason):
                self.assertEqual(studio_xlsx.derive_xlsx(raw, steps), Refused(reason))

    def test_derive_refuses_real_comment_and_chart_files(self):
        if self.absent():
            return

        def comment(wb, ws):
            from openpyxl.comments import Comment
            ws["A1"].comment = Comment("a", "b")

        def chart(wb, ws):
            from openpyxl.chart import BarChart, Reference
            made = BarChart()
            made.add_data(Reference(ws, min_col=1, min_row=1))
            ws.add_chart(made, "D4")
        for fill in (comment, chart):
            with self.subTest(fill=fill.__name__):
                self.assertEqual(studio_xlsx.derive_xlsx(self.made(fill), [STEP]), Refused("not_editable:relation"))
        self.assertEqual(studio_xlsx.derive_xlsx(self.made(lambda wb, ws: wb.create_chartsheet()), [STEP]),
                         Refused("not_xlsx:sheet_type"))

    def test_derive_keeps_formulas_styles_and_widths(self):
        if self.absent():
            return

        def fill(wb, ws):
            from openpyxl.styles import Font
            ws["A2"] = "=SUM(A1:A1)"
            ws["A1"].font = Font(bold=True)
            ws["A3"], ws["A4"] = datetime.date(2024, 1, 2), datetime.timedelta(hours=1, minutes=30)
            ws.column_dimensions["A"].width = 33
            ws.merge_cells("D1:E2")
            ws.freeze_panes = "A2"
            ws.print_area = "A1:C3"
            ws.print_title_rows = "1:1"
            wb.create_sheet("B b'c")["A1"] = "kept"
            wb.calculation.fullCalcOnLoad = False
        raw = self.made(fill)
        out, wb = self.derived(raw)
        ws = wb["S1"]
        self.assertEqual([ws["A1"].value, ws["A2"].value, ws["B2"].value], [1, "=SUM(A1:A1)", 7])
        self.assertEqual([ws["A1"].font.b, ws.column_dimensions["A"].width, ws.freeze_panes], [True, 33, "A2"])
        self.assertEqual([str(r) for r in ws.merged_cells.ranges], ["D1:E2"])
        self.assertEqual([ws.print_area, ws.print_title_rows], ["'S1'!$A$1:$C$3", "$1:$1"])
        self.assertEqual([ws["A3"].value, ws["A3"].number_format], [datetime.datetime(2024, 1, 2), "yyyy-mm-dd"])
        self.assertEqual(wb["B b'c"]["A1"].value, "kept")
        self.assertTrue(wb.calculation.fullCalcOnLoad)  # a kept formula shows a fresh value
        self.assertEqual(studio_xlsx.derive_xlsx(raw, [STEP]), out)  # the same bytes again
        self.assertIsInstance(studio_xlsx.derive_xlsx(out, [STEP]), bytes)

    def test_derived_template_is_a_workbook(self):
        if self.absent():
            return
        out, _ = self.derived(self.made(lambda wb, ws: setattr(wb, "template", True)))
        with zipfile.ZipFile(io.BytesIO(out)) as z:
            self.assertIn(WB_TYPE.encode(), z.read("[Content_Types].xml"))

    def test_date_cell_reads_as_iso_text(self):
        if self.absent():
            return
        values = (datetime.date(2024, 1, 2), datetime.datetime(2024, 1, 2, 3, 4, 5), datetime.time.fromisoformat("03:04"),
                  datetime.timedelta(hours=1, minutes=30), -datetime.timedelta(minutes=5), datetime.timedelta(days=2))
        out = studio_xlsx.load_xlsx(self.made(lambda wb, ws: ws.append(values)))
        self.assertEqual(out["sheets"][0]["rows"][-1], ["2024-01-02", "2024-01-02T03:04:05", "03:04:00", "PT1H30M0S",
                                                        "-PT0H5M0S", "PT48H0M0S"])

    def test_derive_refuses_what_the_library_lost(self):
        if self.absent():
            return
        import openpyxl
        load, raw = openpyxl.load_workbook, self.made(lambda wb, ws: setattr(ws, "print_area", "A1:B2"))
        for lose in (lambda ws: ws.delete_rows(1), lambda ws: setattr(ws, "print_area", None)):
            def losing(*args, **kwargs):
                wb = load(*args, **kwargs)
                lose(wb["S1"])
                return wb
            with self.subTest(lose=lose), mock.patch.object(openpyxl, "load_workbook", losing):
                self.assertEqual(studio_xlsx.derive_xlsx(raw, [STEP]), Refused("not_editable:lost"))

    LOST = Refused("not_editable:lost")

    def cell_file(self, cell, code="General", strings=(), after="", epoch=""):
        """A one-sheet file as another program may write it: one cell A1, one number format, shared strings."""
        kind = '<Override PartName="/xl/%s.xml" ContentType="application/vnd.openxmlformats-officedocument.' \
               'spreadsheetml.%s+xml"/>'
        styles = '<styleSheet xmlns="%s"><numFmts><numFmt numFmtId="164" formatCode="%s"/></numFmts><fonts><font/>' \
                 '</fonts><fills><fill><patternFill/></fill></fills><borders><border/></borders><cellStyleXfs><xf/>' \
                 '</cellStyleXfs><cellXfs><xf/><xf numFmtId="164" applyNumberFormat="1"/></cellXfs></styleSheet>' % (MAIN_NS, code)
        changes = {"xl/styles.xml": styles, "[Content_Types].xml": content_types(
            kind % ("styles", "styles") + kind % ("sharedStrings", "sharedStrings")),
            "xl/sharedStrings.xml": '<sst xmlns="%s">%s</sst>' % (
                MAIN_NS, "".join('<si><t xml:space="preserve">%s</t></si>' % text for text in strings or ("x",)))}
        parts = {"xl/worksheets/sheet1.xml": sheet_part('<row r="1">%s</row>' % cell, after=after),
                 "xl/workbook.xml": workbook_part("<calcPr/>").replace("<sheets>", epoch + "<sheets>")}
        return editable_bytes({**changes, **parts}, rels=rels_part(
            ("worksheet", "worksheets/sheet1.xml"), ("styles", "styles.xml"), ("sharedStrings", "sharedStrings.xml")))

    def header_file(self, tag, text):
        return self.cell_file('<c r="A1"><v>1</v></c>', after="<headerFooter><%s>%s</%s></headerFooter>" % (
            tag, text.replace("&", "&amp;").replace('"', "&quot;"), tag))

    def test_derive_refuses_a_header_or_footer_openpyxl_would_change(self):  # CLREV-XLSXDERIVE1 F1
        if self.absent():
            return
        for tag, text in (("oddHeader", "Confidential"), ("oddHeader", "Page &P"), ("oddHeader", "Page &P of &N"),
                          ("oddHeader", "Title&RRight"), ("evenHeader", "Even"), ("firstFooter", "x"),
                          ("oddFooter", '&La&"A"b "c" d'), ("oddFooter", "&L&&12"), ("evenFooter", "&L&12\nfoo"),
                          ("firstHeader", 'x&"A"&LLeft'), ("oddHeader", "&Lsee &[Tab]")):
            with self.subTest(tag=tag, text=text):
                self.assertEqual(studio_xlsx.derive_xlsx(self.header_file(tag, text), [STEP]), self.LOST)

    def test_derive_keeps_the_header_and_footer_texts_it_accepts(self):
        if self.absent():
            return
        for text, read in (('&L&"Arial,Bold"Title&C&12Text&RPage &P', ("Title", "Text", "Page &P")),
                           ("&LTitle", ("Title", None, None)), ("&C&KFF0000Page &P of &N", (None, "Page &P of &N", None)),
                           ("&CA &amp B".replace("&amp", "&&"), (None, "A && B", None)), ("&RRight&LLeft", (None, None, "Right&LLeft")),
                           ("&Lone&Ltwo", ("one&Ltwo", None, None)), ("&Lone\ntwo", ("one\ntwo", None, None)),
                           ("&Lone_x000a_two", ("one\ntwo", None, None)), ("", (None, None, None))):
            with self.subTest(text=text):
                out, wb = self.derived(self.header_file("oddFooter", text))
                item = wb["S1"].oddFooter
                self.assertEqual((item.left.text, item.center.text, item.right.text), read)
                self.derived(out)

    def test_derive_refuses_a_long_or_repeated_header(self):  # openpyxl's pattern is cubic; decided on the file
        for body, ok in (("<oddHeader>&amp;L%s</oddHeader>" % ("x" * 253), True),
                         ("<oddHeader>&amp;L%s</oddHeader>" % ("x" * 254), False),
                         ("<oddHeader>&amp;La</oddHeader><oddHeader>&amp;Lb</oddHeader>", False),
                         ("<oddHeader>&amp;L<b/></oddHeader>", False), ("<other/>", False)):
            with self.subTest(body=body[:80]):
                raw = self.cell_file("", after="<headerFooter>%s</headerFooter>" % body)
                out = studio_xlsx.derive_xlsx(raw, [STEP])
                if not ok:
                    self.assertEqual(out, Refused("not_editable:content"))
                elif self.real:
                    self.assertIsInstance(out, bytes)

    def test_derive_refuses_a_cell_value_openpyxl_would_change(self):  # CLREV-XLSXDERIVE1 F2
        if self.absent():
            return
        for text in ("1E999", "1E+400", "-1E999", "9" * 400, "nan", "inf", "1_0", "0x1"):
            with self.subTest(number=text[:80]):
                self.assertIsInstance(studio_xlsx.derive_xlsx(self.cell_file('<c r="A1"><v>%s</v></c>' % text), [STEP]), Refused)
        for code in ("yyyy-mm-dd", "d mmm", "h:mm"):
            for serial in ("60", "60.5", "60.99", "2958466", "-1E999"):
                with self.subTest(code=code, serial=serial):
                    raw = self.cell_file('<c r="A1" s="1"><v>%s</v></c>' % serial, code)
                    self.assertEqual(studio_xlsx.derive_xlsx(raw, [STEP]), self.LOST)
        for text in ("_x005F_x000D_", "a_x005F_x000D_b", "_x005F_x0041_", "_x005f_x005F_x0041_", "a&#13;b"):
            with self.subTest(shared=text):
                raw = self.cell_file('<c r="A1" t="s"><v>0</v></c>', strings=(text,))
                self.assertEqual(studio_xlsx.derive_xlsx(raw, [STEP]), self.LOST)
        for cell in ('<c r="A1" t="d"><v>2024-01-02</v></c>', '<c r="A1" t="b"><v>7</v></c>', '<c r="A1" t="zz"><v>7</v></c>'):
            with self.subTest(cell=cell):
                self.assertIsInstance(studio_xlsx.derive_xlsx(self.cell_file(cell), [STEP]), Refused)

    def test_derive_keeps_the_cell_values_it_accepts(self):
        if self.absent():
            return

        def value(raw):
            with zipfile.ZipFile(io.BytesIO(raw)) as z:
                return z.read("xl/worksheets/sheet1.xml").decode().split("<v>")[1].split("</v>")[0]

        for epoch in ("", '<workbookPr date1904="1"/>'):
            for code in ("General", "yyyy-mm-dd", "h:mm", "[h]:mm"):
                for serial in ("0", "0.5", "1", "59", "61", "45000", "45000.123", "45000.123456789012"):
                    with self.subTest(epoch=epoch, code=code, serial=serial):
                        out, _ = self.derived(self.cell_file('<c r="A1" s="1"><v>%s</v></c>' % serial, code, epoch=epoch))
                        self.assertEqual(float(value(out)), float(serial))
                        self.derived(out)
        for text in ("-3", "1e-300", "9.99999999999999e307", "0.1", "12345678901234567890", "0.30000000000000004",
                     "1.2100000000000002", "10000000000000002", "-10000000000000002", "1e-7", "7", "-0", "-0.0", "5e-324",
                     "1.797693134862315708e308"):  # CDX-XLSXDERIVE1FIX4 F1
            with self.subTest(number=text):
                out, _ = self.derived(self.cell_file('<c r="A1"><v>%s</v></c>' % text))
                self.assertEqual(repr(float(value(out))), repr(float(text)))
        for text in ("a", " a ", "one\ntwo", "_x005F_abc", "_x000D_", "_x0041_", "x005F", "1E999"):
            with self.subTest(shared=text):
                out, wb = self.derived(self.cell_file('<c r="A1" t="s"><v>0</v></c>', strings=(text,)))
                self.assertEqual(studio_xlsx._decoded(wb["S1"]["A1"].value), studio_xlsx._decoded(text))
        for cell, read in (('<c r="A1" t="b"><v>1</v></c>', True), ('<c r="A1" t="e"><v>#N/A</v></c>', "#N/A"),
                           ('<c r="A1" t="str"><v>x</v></c>', "x"), ('<c r="A1"><f>1+1</f><v>1E999</v></c>', "=1+1"),
                           ('<c r="A1" t="inlineStr"><is><t xml:space="preserve"> x </t></is></c>', " x ")):
            with self.subTest(cell=cell):
                self.assertEqual(self.derived(self.cell_file(cell))[1]["S1"]["A1"].value, read)

    def shared_file(self, text, cell="D3", ref="D3:E4", names=(), more=("E3", "D4", "E4")):
        """A master with this text and cells that share it, by default one down and one to the right."""
        cells = {ref: "" for ref in more}
        cells[cell] = shared(cell, ref=ref, text=text)
        rows = {}
        for at in sorted(cells, key=lambda at: studio_xlsx._coordinate(at)):
            rows.setdefault(at.lstrip("ABCDEFGHIJKLMNOPQRSTUVWXYZ"), []).append(cells[at] or shared(at))
        names = "".join('<definedName name="%s">S1!$A$1</definedName>' % name for name in names)
        return editable_bytes(
            sheet=sheet_part("".join('<row r="%s">%s</row>' % (row, "".join(found)) for row, found in rows.items())),
            book=workbook_part("<definedNames>%s</definedNames><calcPr/>" % names if names else "<calcPr/>"))

    def lost(self, raw):
        self.assertEqual(studio_xlsx.derive_xlsx(raw, [STEP]), self.LOST)

    def kept_or_lost(self, raw, text, mark, refuses):
        """openpyxl writes a cell with its lxml writer when lxml is installed, else with its etree one, and only the first
        marks a text of spaces. With the writer of this machine and with each of the two, derive_xlsx refuses, or the text
        of A1 and its xml:space are in the file as they were. `refuses` is the one of the two whose save is a loss."""
        import openpyxl
        from openpyxl.cell import _writer as cells
        from openpyxl.worksheet import _writer as sheets
        refused = []
        for name, write in (("installed", sheets.write_cell), ("etree", cells.etree_write_cell), ("lxml", cells.lxml_write_cell)):
            with self.subTest(text=text, mark=mark, writer=name):
                with mock.patch.object(sheets, "write_cell", write):
                    out = studio_xlsx.derive_xlsx(raw, [STEP])
                if out == self.LOST:
                    refused.append(name)
                    continue
                self.assertIsInstance(out, bytes, out)
                self.assertEqual(openpyxl.load_workbook(io.BytesIO(out))["S1"]["A1"].value, text)
                with zipfile.ZipFile(io.BytesIO(out)) as z:
                    cell = fromstring(z.read("xl/worksheets/sheet1.xml")).find(".//{%s}c[@r='A1']" % MAIN_NS)
                self.assertEqual([(t.text, t.get("{http://www.w3.org/XML/1998/namespace}space"))
                                  for t in cell.iter("{%s}t" % MAIN_NS)], [(text, mark)])
        self.assertEqual([name for name in refused if name != "installed"], [refuses])

    def test_derive_refuses_a_shared_formula_with_a_name(self):  # CLREV-XLSXDERIVE1FIX F1 (a)
        if self.absent():
            return
        for text, names in (("B1*YTD2020", ("YTD2020", "YTD2021")), ("B1*ytd2020", ("ytd2020",)), ("B1*XFE1", ("XFE1",)),
                            ("B1*A1048577", ("A1048577",)), ("B1*Rate", ("Rate",)), ("S1!Rate", ("Rate",)),
                            ("SUM(B1:YTD2020)", ("YTD2020",)), ("B1*Oran_\u0131", ("Oran_\u0131",)), ("1+S1!YTD2020", ("YTD2020",))):
            with self.subTest(text=text):
                self.lost(self.shared_file(text, names=names))

    def test_derive_refuses_a_shared_formula_openpyxl_would_change(self):  # the class of F1, no name
        if self.absent():
            return
        for text in ("A1  +1", "A1\n+1", "S1!A1:S1!B2", "S1!#REF!", "A1:INDEX(B:B,2)", "T[x!A1]", "T[[a]:A1]", "@A1", "A1*INF", "1_0+A1",
                     "A:A1048577", "1:1048577", "A:XFE", "$XFE$1", "$A$1048577", '"a\nb"&amp;A1'):
            with self.subTest(text=text):
                self.lost(self.shared_file(text))
        self.lost(self.shared_file("B1*XFE1", ref="D3", more=()))  # no copy at all
        for text, more in (("A1048576", ("D4",)), ("1:1048576", ("D4",)), ("XFD1", ("E3",)), ("XFC:XFD", ("E3",)),
                           ("$XFD1048576", ("D4",))):  # the copy would leave the grid
            with self.subTest(text=text, more=more):
                self.lost(self.shared_file(text, more=more))
        self.assertEqual(studio_xlsx.derive_xlsx(self.shared_file("A5", ref="C3:E4", more=("C4",)), [STEP]),
                         Refused("load_failed"))  # left of A: openpyxl refuses by itself

    def test_derive_refuses_a_carriage_return_in_a_formula(self):  # CLREV-XLSXDERIVE1FIX F1 (b)
        if self.absent():
            return
        for text in ('"a&#13;b"', "1+&#13;1", '"a&#13;&#10;b"'):
            for attrs in ("", ' t="array" ref="A1"', ' t="shared" si="0" ref="A1"'):
                with self.subTest(text=text, attrs=attrs):
                    self.lost(self.cell_file('<c r="A1"><f%s>%s</f></c>' % (attrs, text)))
        rule = '<conditionalFormatting sqref="A1"><cfRule type="expression" priority="1"><formula>%s</formula></cfRule>' \
               '</conditionalFormatting>'
        check = '<dataValidations count="1"><dataValidation type="custom" sqref="A1"><formula1>%s</formula1>' \
                '</dataValidation></dataValidations>'
        table = TABLE.replace("</table>", "<other>%s</other></table>")
        for text, refused in (('"a&#13;b"', True), ('"ab"', False)):
            for after in (rule, check):
                with self.subTest(text=text, after=after[:20]):
                    out = studio_xlsx.derive_xlsx(self.cell_file('<c r="A1"><v>1</v></c>', after=after % text), [STEP])
                    self.assertEqual(out if refused else type(out), self.LOST if refused else bytes, str(out)[:80])
            book = workbook_part('<definedNames><definedName name="n">%s</definedName></definedNames><calcPr/>' % text)
            with self.subTest(text=text, part="name"):
                out = studio_xlsx.derive_xlsx(editable_bytes(book=book), [STEP])
                self.assertEqual(out if refused else type(out), self.LOST if refused else bytes, str(out)[:80])
            with self.subTest(text=text, part="table"):
                if refused:
                    with self.assertRaises(studio_xlsx._No) as caught:
                        studio_xlsx._table((table % text).encode(), lambda ref: None)
                    self.assertEqual(caught.exception.args, ("not_editable:lost",))
                else:
                    studio_xlsx._table((table % text).encode(), lambda ref: None)

    EMPTY = (("shared", '<c r="%s" t="s"><v>0</v></c>'), ("inline", '<c r="%s" t="inlineStr"><is><t></t></is></c>'),
             ("str", '<c r="%s" t="str"><v></v></c>'))
    RULE = '<conditionalFormatting sqref="%s"><cfRule type="expression" priority="1"><formula>A1&gt;1</formula></cfRule>' \
           '</conditionalFormatting>'
    CHECK = '<dataValidations count="1"><dataValidation type="custom" sqref="%s"><formula1>A1&gt;1</formula1>' \
            '</dataValidation></dataValidations>'
    ONE = '<c r="A1"><v>1</v></c>'

    def test_derive_refuses_an_empty_text_openpyxl_would_drop(self):  # CDX-XLSXDERIVE1FIX3 F2
        if self.absent():
            return
        for kind, cell in self.EMPTY:
            with self.subTest(kind=kind):
                raw = self.cell_file(cell % "A1", strings=("", "x"))
                self.lost(raw)
                sheet = self.derived(raw, [{**STEP, "cell": "A1"}])[1]["S1"]  # the step replaces it
                self.assertEqual(sheet["A1"].value, STEP["value"])
        for cell in ('<c r="A1"/>', '<c r="A1" s="1"/>'):  # no value
            with self.subTest(cell=cell):
                self.derived(self.cell_file(cell))
        self.kept_or_lost(self.cell_file('<c r="A1" t="str"><v> </v></c>'), " ", None, "lxml")

    def test_derive_refuses_a_text_of_spaces_that_loses_its_mark(self):  # openpyxl without lxml leaves xml:space out
        if self.absent():
            return
        inline = '<c r="A1" t="inlineStr"><is><t%s>%s</t></is></c>'
        for text in (" ", "   ", "&#9;", " \u00a0 "):
            for raw in (self.cell_file('<c r="A1" t="s"><v>0</v></c>', strings=(text,)),
                        self.cell_file(inline % (' xml:space="preserve"', text))):
                self.kept_or_lost(raw, text.replace("&#9;", "\t"), "preserve", "etree")
        self.kept_or_lost(self.cell_file(inline % ("", " ")), " ", None, "lxml")  # here a mark would be the change
        for mark, text in ((' xml:space="preserve"', " x "), (' xml:space="preserve"', "\u00a0"), ("", " x ")):
            with self.subTest(mark=mark, text=text):
                self.assertEqual(self.derived(self.cell_file(inline % (mark, text)))[1]["S1"]["A1"].value, text)

    def test_derive_keeps_a_tint_of_17_digits(self):  # openpyxl writes 16 of them
        if self.absent():
            return
        with zipfile.ZipFile(io.BytesIO(self.cell_file('<c r="A1" s="1"><v>1</v></c>'))) as z:
            parts = {name: z.read(name).decode() for name in z.namelist()}
        line = '<border><left style="thin"><color theme="0" tint="%s"/></left></border>'
        parts["xl/styles.xml"] = parts["xl/styles.xml"].replace("<border/>", "<border/>" + line % "-0.14996795556505021").replace(
            '<xf numFmtId="164"', '<xf numFmtId="164" borderId="1"')
        side = self.derived(xlsx_bytes(parts))[1]["S1"]["A1"].border.left
        self.assertEqual((side.style, side.color.theme, round(side.color.tint, 9)), ("thin", 0, -0.149967956))

    def test_equal_parts_of_two_style_sheets_are_one_object(self):  # else a large fill is compared for each cell
        fill = '<fill><gradientFill>%s</gradientFill></fill>' % "".join(
            '<stop position="%s"><color rgb="FF%06X"/></stop>' % (at / 8, at) for at in range(9))
        styles = '<styleSheet xmlns="%s"><fonts><font><b/></font></fonts><fills>%s</fills><borders><border/></borders>' \
                 '<cellXfs>%s</cellXfs></styleSheet>'
        xf, plain, known = '<xf fillId="%s"/>', "<fill><patternFill/></fill>", {}
        one = studio_xlsx._formats((styles % (MAIN_NS, fill + plain, xf % 0 + xf % 0 + xf % 1)).encode(), known)
        two = studio_xlsx._formats((styles % (MAIN_NS, plain + fill, xf % 1 + xf % 0)).encode(), known)
        self.assertEqual(len(one[0][2]), 17)  # nine colors and eight positions: 0 is the default
        for a, b in ((one[0], one[1]), (one[0], two[0]), (one[2], two[1])):
            self.assertTrue(all(x is y for x, y in zip(a[1:], b[1:])))
        self.assertIsNot(one[0][2], one[2][2])

    def test_the_reader_refuses_a_sheet_it_cannot_place(self):  # a guess would compare the wrong cells
        def read(rows='<row r="1"><c r="A1"/><c r="B1"/></row>', cols='<col min="1" max="2" style="1"/>', after=""):
            return studio_xlsx._sheet_facts(sheet_part(rows, after, "<cols>%s</cols>" % cols).encode(), [])

        merged = '<mergeCells count="1"><mergeCell ref="%s"/></mergeCells>'
        good = read(cols='<col min="1" max="2" style="1"/><col min="3" max="3" style="2"/>', after=merged % "A1:B1")
        self.assertEqual((set(good["cells"]), good["columns"], set(good["merged"])),
                         ({(1, 1), (1, 2)}, {1: 1, 2: 1, 3: 2}, {(1, 1), (1, 2)}))
        for case in ({"rows": '<row r="1"><c r="A2"/></row>'}, {"rows": '<row r="1"><c r="A1"/><c r="A1"/></row>'},
                     {"cols": '<col min="1" max="2" style="1"/><col min="2" max="3" style="2"/>'},
                     {"cols": '<col min="3" max="3" style="1"/><col min="1" max="1" style="2"/>'},
                     {"cols": '<col min="-3" max="2" style="1"/>'}, {"cols": '<col min="-3" max="-1" style="1"/>'},
                     {"cols": '<col min="0" max="2" style="1"/>'}, {"cols": '<col min="1" max="-2" style="1"/>'},
                     {"cols": '<col min="1" max="0"/>'}, {"cols": '<col min="3" max="2" style="1"/>'},
                     {"after": merged % "A1:"}, {"after": merged % "A:B"}):
            with self.subTest(**case), self.assertRaises(ValueError):
                read(**case)

    def test_derive_refuses_ranges_openpyxl_would_reorder(self):  # CDX-XLSXDERIVE1FIX3 F6
        if self.absent():
            return
        for kind, part in (("rule", self.RULE), ("validation", self.CHECK)):
            for ranges in ("C3 A1", "B9 A1", "A1 C3 B2", "C1:C3 A1:A3"):
                with self.subTest(kind=kind, ranges=ranges):
                    self.lost(self.cell_file(self.ONE, after=part % ranges))
            for ranges in ("A1", "A1 C3", "A2:A5 A10", "A1:A3 C1:C3"):
                with self.subTest(kind=kind, ranges=ranges):
                    sheet = self.derived(self.cell_file(self.ONE, after=part % ranges))[1]["S1"]
                    kept = [r.sqref for r in sheet.conditional_formatting] + [
                        r.sqref for r in sheet.data_validations.dataValidation]
                    self.assertEqual([str(sqref) for sqref in kept], [ranges])

    def dxf_file(self, *looks, number=0):
        """A file with one rule, which has the dxf of that number."""
        with zipfile.ZipFile(io.BytesIO(self.cell_file(self.ONE, after=(self.RULE % "A1").replace(
                "<cfRule", '<cfRule dxfId="%s"' % number)))) as z:
            parts = {name: z.read(name).decode() for name in z.namelist()}
        parts["xl/styles.xml"] = parts["xl/styles.xml"].replace("</styleSheet>", '<dxfs count="%s">%s</dxfs></styleSheet>' % (
            len(looks), "".join("<dxf>%s</dxf>" % look for look in looks)))
        return xlsx_bytes(parts)

    def test_derive_refuses_a_rule_whose_dxf_loses_an_off(self):  # CDX-XLSXDERIVE1FIX6 F1
        if self.absent():
            return
        for look in ('<font><b val="0"/><i val="1"/></font>', '<font><b val="0"/></font>', '<font><b val="false"/></font>',
                     '<font><b/><i val="0"/></font>', '<font><u val="none"/></font>',
                     '<fill><patternFill patternType="none"/></fill>', '<alignment wrapText="0"/>'):
            with self.subTest(look=look):
                self.lost(self.dxf_file(look))
                self.lost(self.dxf_file("<font><b/></font>", look, number=1))
                self.derived(self.dxf_file("<font><b/></font>", look), [STEP])  # no rule has it
        for number in ("-1", "x"):
            with self.subTest(number=number):
                self.assertIsInstance(studio_xlsx.derive_xlsx(self.dxf_file("<font><b/></font>", number=number), [STEP]), Refused)

    def test_derive_keeps_the_dxf_of_a_rule(self):  # CDX-XLSXDERIVE1FIX6 F1: the ordinary ones pass
        if self.absent():
            return
        import openpyxl
        fill = '<fill><patternFill><bgColor rgb="FFFFC7CE"/></patternFill></fill>'
        for look in ('<font><strike val="0"/></font>', '<font><color rgb="FF9C0006"/></font>' + fill, fill, "",
                     '<font><b/><i/><u/><color theme="1" tint="-0.14996795556505021"/></font>',
                     '<font><b val="true"/></font><numFmt numFmtId="165" formatCode="0.0%"/>',
                     '<fill><patternFill patternType="solid"><fgColor indexed="10"/></patternFill></fill>',
                     '<fill><gradientFill degree="90"><stop position="0"><color theme="0"/></stop><stop position="1">'
                     '<color theme="4"/></stop></gradientFill></fill>',
                     '<border><left style="thin"><color auto="1"/></left><right/><vertical/><horizontal/></border>'):
            with self.subTest(look=look):
                raw = self.dxf_file(look)
                rules = [next(iter(book["S1"].conditional_formatting)).rules[0].dxf for book in (
                    self.derived(raw)[1], openpyxl.load_workbook(io.BytesIO(raw)))]
                self.assertEqual(rules[0], rules[1])
                if look.startswith("<font><strike"):
                    self.assertIs(rules[0].font.strike, False)

    def test_derive_reads_a_deep_dxf_in_bounded_memory(self):  # CDX-XLSXDERIVE1FIX7R2 F4
        if self.absent():
            return
        attrs = " ".join('a%d="%d"' % (k, k) for k in range(60))
        self.derived(self.made())  # the imports are not part of the peak
        for depth, leaves in ((55, 8000), (30, 1900)):  # the file of the finding, and one within both limits
            raw = self.dxf_file("<extLst>%s%s%s</extLst>" % ("".join("<e%d %s>" % (k, attrs) for k in range(depth)), "".join(
                '<x v="%d"/>' % k for k in range(leaves)), "".join("</e%d>" % k for k in reversed(range(depth)))))
            with self.subTest(depth=depth, leaves=leaves):
                tracemalloc.start()
                try:
                    got = studio_xlsx.derive_xlsx(raw, [STEP])
                    peak = tracemalloc.get_traced_memory()[1]
                finally:
                    tracemalloc.stop()
                self.assertEqual(got, self.LOST)
                self.assertLess(peak, 30 * 1024 * 1024)  # memory, not time

    def test_derive_reads_many_dxfs_in_bounded_memory(self):  # CLREV-XLSXDERIVE1FIX8 F1
        if self.absent():
            return
        attrs = " ".join('a%d="%d"' % (k, k % 10) for k in range(58))
        raw = self.dxf_file(*("<extLst>%s</extLst>" % "".join(
            '<x v="%d" %s/>' % (k, attrs) for k in range(1998)) for _ in range(15)))
        self.derived(self.made())  # the imports are not part of the peak
        tracemalloc.start()
        try:
            got = studio_xlsx.derive_xlsx(raw, [STEP])
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertEqual(got, self.LOST)
        self.assertLess(peak, 120 * 1024 * 1024)  # memory, not time; openpyxl's own load has 97 MB of it

    def test_derive_refuses_dxfs_over_their_limits(self):  # CLREV-XLSXDERIVE1FIX8 F1: one count for all
        if self.absent():
            return

        def look(stops, tint=""):  # with its dxf 4 + 4 * stops elements and attributes, as openpyxl writes them
            return '<fill><gradientFill type="linear">%s</gradientFill></fill>' % "".join(
                '<stop position="%s"><color rgb="FF%06X"%s/></stop>' % (k / 10000, k, "" if k else tint) for k in range(stops))
        tint = ' tint="0.5"'
        for number in (0, 1):  # used by a rule or not
            with self.subTest(number=number):
                self.derived(self.dxf_file(look(2498), look(2500), number=number))  # 20,000
                self.lost(self.dxf_file(look(2498), look(2500, tint), number=number))  # one attribute more
                self.lost(self.dxf_file(look(2498), look(2500), "", number=number))  # one element more, an empty dxf
                self.derived(self.dxf_file(look(2), look(3, tint), "", number=number))  # nothing else refuses them

        def nested(levels):
            dxf = "<dxf>%s%s</dxf>" % ("<x>" * levels, "</x>" * levels)
            return ('<styleSheet xmlns="%s"><dxfs>%s</dxfs></styleSheet>' % (MAIN_NS, dxf)).encode()
        found = {}
        studio_xlsx._formats(nested(32), {}, found)
        self.assertEqual(len(found[0]), 33)  # the dxf and 32 levels in it
        with self.assertRaises(ValueError):
            studio_xlsx._formats(nested(33), {}, {})

    def test_derive_refuses_styles_over_their_limit(self):  # the class of CLREV-XLSXDERIVE1FIX8 F1
        if self.absent():
            return

        def look(**sections):
            return ('<styleSheet xmlns="%s">%s</styleSheet>' % (MAIN_NS, "".join(
                "<%s>%s</%s>" % (name, text, name) for name, text in sections.items()))).encode()
        # the font 1; b 2; the two y 2 and 3; x 4 and its attribute 1
        font = "<font><b/><y><y><x v='1'/></y></y></font>"
        with mock.patch.object(studio_xlsx, "MAX_STYLE_WORK", 26):
            studio_xlsx._formats(look(fonts=font * 2), {})  # 26
            for section, one, taken in (("fonts", font, 2), ("fills", font, 2), ("borders", font, 2), ("cellXfs", font, 2),
                                        ("cellXfs", '<xf numFmtId="0"/>', 13)):
                with self.subTest(section=section, one=one):
                    studio_xlsx._formats(look(**{section: one * taken}), {})
                    with self.assertRaises(ValueError):
                        studio_xlsx._formats(look(**{section: one * taken + "<font/>"}), {})
            with self.assertRaises(ValueError):  # one count for all sections
                studio_xlsx._formats(look(fonts=font, fills=font, borders="<border/>"), {})
            studio_xlsx._formats(look(fonts=font, fills=font, dxfs="<dxf/>", cellStyleXfs="<xf/>"), {})  # not these

        flat = "".join('<x v="%d"/>' % k for k in range(900))  # 13 of these fonts took 200 MB, 40 took 600
        fonts = "".join("<font>%s<z v='%d'/>%s%s</font>" % ("<y>" * 58, k, flat, "</y>" * 58) for k in range(13))
        with zipfile.ZipFile(io.BytesIO(self.dxf_file("<font><b/></font>"))) as z:
            parts = {name: z.read(name).decode() for name in z.namelist()}
        parts["xl/styles.xml"] = parts["xl/styles.xml"].replace("</fonts>", fonts + "</fonts>", 1)
        tracemalloc.start()
        try:
            got = studio_xlsx.derive_xlsx(xlsx_bytes(parts), [STEP])
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertEqual(got, self.LOST)
        self.assertLess(peak, 120 * 1024 * 1024)

    def test_derive_refuses_many_small_styles_in_bounded_memory(self):  # CLREV-XLSXDERIVE1FIX9 F1: its file
        if self.absent():
            return
        with zipfile.ZipFile(io.BytesIO(self.made())) as z:
            parts = {name: z.read(name).decode() for name in z.namelist()}
        parts["xl/styles.xml"] = parts["xl/styles.xml"].replace("</borders>", "<border/>" * 499_000 + "</borders>", 1)
        raw = xlsx_bytes(parts)
        self.derived(self.made())  # the imports are not part of the peak
        tracemalloc.start()
        try:
            got = studio_xlsx.derive_xlsx(raw, [STEP])
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertEqual(got, Refused("too_large:part"))
        self.assertLess(peak, 120 * 1024 * 1024)  # memory, not time

    def test_derive_keeps_a_workbook_with_hundreds_of_styles(self):  # CLREV-XLSXDERIVE1FIX9 F1: no ordinary file refuses
        if self.absent():
            return
        from openpyxl.styles import Border, Font, PatternFill, Side

        def fill(wb, ws):
            for k in range(1, 401):
                cell = ws.cell(k, 2, k)
                cell.font = Font(name="Arial", size=8 + k % 200 / 4, bold=k % 2 == 0)
                cell.fill = PatternFill("solid", fgColor="FF%06X" % (k * 997))
                cell.border = Border(left=Side("thin", color="FF%06X" % k))
                cell.number_format = '0.0"%d"' % k
        sheet = self.derived(self.made(fill))[1]["S1"]
        self.assertEqual(sheet["B2"].value, STEP["value"])
        for k in (1, 200, 400):
            cell = sheet.cell(k, 2)
            self.assertEqual((cell.value, cell.font.size, cell.fill.fgColor.rgb, cell.border.left.color.rgb, cell.number_format),
                             (k, 8 + k % 200 / 4, "FF%06X" % (k * 997), "FF%06X" % k, '0.0"%d"' % k))

    def test_derive_names_a_missing_calc_pr(self):  # CDX-XLSXDERIVE1FIX3 F7
        if self.absent():
            return
        for book, added in ((None, ("calc_pr",)), (workbook_part("<calcPr/>"), ())):  # XLSXREAL2: made, not refused
            with self.subTest(added=added):
                raw = editable_bytes(book=book) if book else editable_bytes()
                done = studio_xlsx.derive_report(raw, [STEP])
                self.assertIsInstance(done, studio_xlsx.Derived, str(done)[:80])
                self.assertEqual((done.added, done.dropped), (added, ()))
                out, copy = self.derived(raw)
                self.assertTrue(copy.calculation.fullCalcOnLoad)
                self.assertIn(b'fullCalcOnLoad="1"', studio_xlsx.validate_zip(out)["xl/workbook.xml"])

    def test_derive_compares_the_saved_file_with_the_source(self):  # the class of F2 and F6, whatever the save does
        if self.absent():
            return
        import openpyxl
        from openpyxl.styles import Font, PatternFill
        from openpyxl.worksheet.datavalidation import DataValidation
        save = openpyxl.Workbook.save

        def fill(wb, ws):
            ws["A2"], ws["A3"], ws["A4"] = "text", "=1+1", datetime.date(2024, 1, 2)
            ws["B2"], ws["A2"].hyperlink, ws.column_dimensions["C"].width = 5, "https://example.com/a", 20.5
            ws["C1"].font = Font(bold=True)
            ws.row_dimensions[9].font = Font(bold=True)
            ws.merge_cells("D1:E2")
            ws.conditional_formatting.add("A1:A3", openpyxl.formatting.rule.CellIsRule("equal", ["1"], font=Font(bold=True)))
            check = DataValidation("whole", formula1="1", formula2="5")
            check.add("A1:A3")
            ws.add_data_validation(check)

        def put(cell, value):
            return lambda ws: setattr(ws[cell], "value", value)

        def rule(ws):
            next(iter(ws.conditional_formatting)).rules[0].formula = ["2"]

        def look(ws):
            next(iter(ws.conditional_formatting)).rules[0].dxf.font = Font(bold=True, italic=True)

        changes = {
            "nothing": None, "number": put("A1", 2), "text": put("A2", "Text"), "gone": put("A2", None), "kind": put("A1", "1"),
            "formula": put("A3", "=1+2"), "date": put("A4", datetime.date(2024, 1, 3)), "new": put("F9", 1),
            "font": lambda ws: setattr(ws["A1"], "font", Font(italic=True)),
            "fill": lambda ws: setattr(ws["C1"], "fill", PatternFill("solid", "FF0000")),
            "code": lambda ws: setattr(ws["A1"], "number_format", "0.00"),
            "row": lambda ws: setattr(ws.row_dimensions[9], "font", Font(italic=True)),
            "column": lambda ws: setattr(ws.column_dimensions["B"], "font", Font(italic=True)),
            "merge": lambda ws: ws.merge_cells("G1:H2"), "rule": rule, "dxf": look,
            "check": lambda ws: setattr(ws.data_validations.dataValidation[0], "formula2", "6"),
            "ranges": lambda ws: ws.data_validations.dataValidation[0].add("C9"),
            "last digit": lambda ws: setattr(ws["A1"], "_value", "1.0000000000000002"),
            "link": lambda ws: setattr(ws["A2"].hyperlink, "target", "https://example.com/b"),
            "no link": lambda ws: setattr(ws["A2"], "hyperlink", None),
            "width": lambda ws: setattr(ws.column_dimensions["C"], "width", 20.6),
            "new width": lambda ws: setattr(ws.column_dimensions["F"], "width", 9),
            "written code": lambda ws: setattr(ws["B2"], "number_format", "0.00")}
        raw = self.made(fill)
        for name, change in changes.items():
            def saving(wb, target):
                if change:
                    change(wb["S1"])
                return save(wb, target)
            with self.subTest(change=name), mock.patch.object(openpyxl.Workbook, "save", saving):
                out = studio_xlsx.derive_xlsx(raw, [STEP])
                self.assertEqual(out if change else type(out), self.LOST if change else bytes, str(out)[:80])

    def test_derive_keeps_the_look_of_styled_lines(self):
        if self.absent():
            return
        columns = '<cols><col min="2" max="3" width="9" style="%s"/></cols>'
        row = '<row r="5" s="%s" customFormat="1"><c r="A5" s="1"><v>1</v></c></row>'
        for style, line, cell, taken in ((1, row % 1, "", True), (0, row % 0, "", True), (1, row % 0, "", False),
                                         (1, "", '<c r="C1"/>', False), (0, "", '<c r="C1"/>', True)):
            with self.subTest(style=style, line=line[:20], cell=cell):  # C1 without a style clears the column's
                raw = self.cell_file(cell or self.ONE, "0.00")
                with zipfile.ZipFile(io.BytesIO(raw)) as z:
                    parts = {name: z.read(name).decode() for name in z.namelist()}
                sheet = parts["xl/worksheets/sheet1.xml"].replace("<sheetData>", columns % style + "<sheetData>")
                parts["xl/worksheets/sheet1.xml"] = sheet.replace("</sheetData>", line + "</sheetData>")
                out = studio_xlsx.derive_xlsx(xlsx_bytes(parts), [STEP])
                self.assertEqual(type(out) if taken else out, bytes if taken else self.LOST, str(out)[:80])

    def test_derive_keeps_the_format_of_a_written_cell(self):  # CDX-XLSXDERIVE1FIX4 F2
        if self.absent():
            return
        for code, taken in (("mm-dd-yy", False), ("0.00", True), ("General", True)):
            for cell in ('<c r="A1" s="1"><v>1</v></c>', '<c r="A1" s="1"/>'):
                with self.subTest(code=code, cell=cell):
                    out = studio_xlsx.derive_xlsx(self.cell_file(cell, code), [{**STEP, "cell": "A1", "value": "x"}])
                    self.assertEqual(type(out) if taken else out, bytes if taken else self.LOST, str(out)[:80])

    def test_derive_refuses_a_second_value_in_a_cell(self):  # CDX-XLSXDERIVE1FIX5 F3
        if self.absent():
            return
        text = "<is><t>a</t></is>"
        for cell in ('<c r="A1" s="1"><v>45000</v><v>45000.000000004</v></c>', '<c r="A1"><v/><v>1</v></c>',
                     '<c r="A1"><v>1</v><v>1</v></c>', '<c r="A1"><f>1+1</f><v>2</v><v>3</v></c>',
                     '<c r="A1" t="inlineStr">%s%s</c>' % (text, text)):
            with self.subTest(cell=cell):
                self.assertEqual(studio_xlsx.derive_xlsx(self.cell_file(cell, "yyyy-mm-dd"), [STEP]),
                                 Refused("not_editable:content"))

    def test_derive_keeps_the_links_or_refuses(self):  # CDX-XLSXDERIVE1FIX4 F14
        if self.absent():
            return
        one, two, place = ('<hyperlink ref="%s" r:id="rId1"/>', '<hyperlink ref="%s" r:id="rId2"/>',
                           '<hyperlink ref="%s" location="S1!A1"/>')
        rels = rels_part(("hyperlink", "https://example.com/a", "External"), ("hyperlink", "https://example.com/b", "External"))
        merge = '<mergeCells count="1"><mergeCell ref="A1:B1"/></mergeCells>'
        cells = self.ONE + '<c r="B1"><v>2</v></c>'
        for links, before, taken in ((one % "A1" + two % "A1", "", False), (one % "A1:B1" + place % "B1", "", False),
                                     (place % "A1" + place % "A1", "", False), (one % "A1" + two % "B1", "", True),
                                     (one % "A1:B1", "", True), (place % "A1", "", True), (one % "A1:B1", merge, True)):
            with self.subTest(links=links, before=before):
                sheet = sheet_part('<row r="1">%s</row>' % (self.ONE if before else cells),
                                   before + "<hyperlinks>%s</hyperlinks>" % links)
                raw = editable_bytes(sheet=sheet, book=workbook_part("<calcPr/>"), sheet_rels=rels)
                out = studio_xlsx.derive_xlsx(raw, [STEP])
                self.assertEqual(type(out) if taken else out, bytes if taken else self.LOST, str(out)[:80])
        self.assertIsInstance(studio_xlsx.derive_xlsx(raw, [{**STEP, "cell": "A1"}]), bytes)  # its link goes: xlsx_edit

    def test_derive_refuses_a_link_that_starts_under_a_merged_range(self):  # CDX-XLSXDERIVE1FIX5 F1
        if self.absent():
            return
        merge = '<mergeCells count="1"><mergeCell ref="A1:C2"/></mergeCells>'
        rels = rels_part(("hyperlink", "https://example.com/a", "External"))
        for ref, taken in (("B1:C1", False), ("B1", False), ("C1", False), ("A2:A3", False), ("C2:D2", False),
                           ("A2", False), ("A1", True), ("A1:C2", True), ("D1", True)):
            for link in ('<hyperlink ref="%s" r:id="rId1"/>', '<hyperlink ref="%s" location="S1!A1"/>'):
                for parts in ((merge, "<hyperlinks>%s</hyperlinks>" % link % ref),
                              ("<hyperlinks>%s</hyperlinks>" % link % ref, merge))[:1 if taken else 2]:
                    with self.subTest(ref=ref, parts=parts):
                        sheet = sheet_part('<row r="1">%s<c r="D1"><v>2</v></c></row>' % self.ONE, "".join(parts))
                        raw = editable_bytes(sheet=sheet, book=workbook_part("<calcPr/>"), sheet_rels=rels)
                        out = studio_xlsx.derive_xlsx(raw, [{**STEP, "cell": "B5"}])
                        self.assertEqual(type(out) if taken else out, bytes if taken else self.LOST, str(out)[:80])
                        if taken:
                            with zipfile.ZipFile(io.BytesIO(out)) as z:
                                self.assertIn(b"<hyperlink ", z.read("xl/worksheets/sheet1.xml"))

    def test_derive_gives_a_new_cell_the_number_format_of_its_line(self):  # CDX-XLSXDERIVE1FIX5 F2
        if self.absent():
            return
        import openpyxl
        column, row = '<cols><col min="2" max="3" width="9" style="1"/></cols>', '<row r="3" s="1" customFormat="1"/>'
        date, outside = "yyyy-mm-dd", Refused("number_outside_dates")
        append = {"op": "append_rows", "sheet": "S1", "rows": [[None, 0.5, None, 0.5]]}
        for lines, code, epoch, step, cell, want in (
                ((column, ""), "0%", "", {"cell": "C2", "value": 0.5}, "C2", "0%"),
                ((column, ""), "0%", "", {"cell": "D2", "value": 0.5}, "D2", "General"),
                (("", row), "0%", "", {"cell": "D3", "value": 0.5}, "D3", "0%"),
                (("", row), "0%", "", {"cell": "D4", "value": 0.5}, "D4", "General"),
                ((column, '<row r="3" ht="20" customHeight="1"/>'), "0%", "", {"cell": "C3", "value": 3000000}, "C3", "0%"),
                (("", row.replace("/>", '><c r="C3"/></row>')), "0%", "", {"cell": "C3", "value": 1}, "C3", "General"),
                ((column, ""), "0%", "", {"cell": "A2", "value": 0.5}, "A2", "General"),
                ((column, row), "0%", "", {"cell": "C3", "value": "x"}, "C3", "0%"),
                ((column, ""), "0%", "", append, "B2", "0%"), ((column, ""), "0%", "", append, "D2", "General"),
                ((column, ""), "0%", "", {"cell": "C2", "value": None}, "C2", None),
                ((column, ""), "mm-dd-yy", "", {"cell": "C2", "value": 1}, "C2", self.LOST),
                ((column, ""), date, "", {"cell": "C2", "value": 45000}, "C2", date),
                ((column, ""), date, "", {"cell": "C2", "value": "x"}, "C2", date),
                ((column, ""), date, "", {"cell": "C2", "value": -700000}, "C2", outside),
                (("", row), date, "", {"cell": "C3", "value": 2958466}, "C3", outside),
                ((column, ""), date, "", {"cell": "C2", "value": 2958000}, "C2", date),
                ((column, ""), date, '<workbookPr date1904="1"/>', {"cell": "C2", "value": 2958000}, "C2", outside)):
            with self.subTest(lines=lines, code=code, epoch=epoch, step=step):
                with zipfile.ZipFile(io.BytesIO(self.cell_file(self.ONE, code, epoch=epoch))) as z:
                    parts = {name: z.read(name).decode() for name in z.namelist()}
                name = "xl/worksheets/sheet1.xml"
                parts[name] = parts[name].replace("<sheetData>", lines[0] + "<sheetData>").replace(
                    "</sheetData>", lines[1] + "</sheetData>")
                out = studio_xlsx.derive_xlsx(xlsx_bytes(parts), [step if "op" in step else {**STEP, **step}])
                if isinstance(want, Refused):
                    self.assertEqual(out, want)
                    continue
                self.assertIsInstance(out, bytes, str(out)[:80])
                cells = openpyxl.load_workbook(io.BytesIO(out))["S1"]._cells
                at = int(cell[1:]), ord(cell[0]) - 64
                self.assertEqual(cells[at].number_format if at in cells else None, want)
        wb = openpyxl.Workbook()
        wb.active.title = "S1"
        wb.active.column_dimensions["B"].number_format = "0.00"
        wb.active.merge_cells("B2:C3")  # no cell in the file, openpyxl makes one on loading
        wb.active.merge_cells("B5:C5")
        wb.active["B5"].number_format = "0%"
        raw = io.BytesIO()
        wb.save(raw)
        out = studio_xlsx.derive_xlsx(raw.getvalue(), [{**STEP, "cell": "B2"}, {**STEP, "cell": "B5"}])
        self.assertIsInstance(out, bytes, str(out)[:80])
        ws = openpyxl.load_workbook(io.BytesIO(out))["S1"]
        self.assertEqual((ws["B2"].number_format, ws["B5"].number_format), ("0.00", "0%"))
        merge = '<mergeCells count="1"><mergeCell ref="B2:C2"/></mergeCells>'
        with zipfile.ZipFile(io.BytesIO(self.cell_file(self.ONE, "0%", after=merge))) as z:  # CDX-XLSXDERIVE1RL F5
            source = {name: z.read(name).decode() for name in z.namelist()}
        for cells, want in (('<c r="B2"><v>2</v></c>', "General"), ('<c r="B2"/>', "General"), ("", "0%"),
                            ("<c/><c><v>2</v></c>", "General"), ('<c r="C2"/>', "0%")):
            with self.subTest(cells=cells):
                sheet = source["xl/worksheets/sheet1.xml"].replace("<sheetData>", column + "<sheetData>").replace(
                    "</sheetData>", '<row r="2">%s</row></sheetData>' % cells)
                cell = self.derived(xlsx_bytes({**source, "xl/worksheets/sheet1.xml": sheet}))[1]["S1"]["B2"]
                self.assertEqual((cell.value, cell.number_format), (7, want))
        with mock.patch.object(studio_xlsx, "_inherit", return_value=True):  # the comparison sees it too
            self.assertEqual(studio_xlsx.derive_xlsx(xlsx_bytes(parts), [{**STEP, "cell": "C2"}]), self.LOST)
        parts["xl/styles.xml"] = parts["xl/styles.xml"].replace('<xf numFmtId="164"', '<xf numFmtId="170"')
        out = studio_xlsx.derive_xlsx(xlsx_bytes(parts), [{**STEP, "cell": "A5"}])
        self.assertIsInstance(out, bytes, str(out)[:80])  # an unknown format stops no step elsewhere

    LOOK, OFF = '<font><b val="1"/><color rgb="FF9C0006"/></font>', '<font><b val="0"/><color rgb="FF9C0006"/></font>'

    def table_file(self, *looks, style="", table=(), sheet=("", ""), fill=lambda wb, ws: None):
        """A saved workbook with a table T on A1:B3 and these dxfs; style: the elements of its custom table
        style; table and sheet: (old, new) texts of the two parts."""
        def both(wb, ws):
            from openpyxl.worksheet.table import Table, TableStyleInfo
            for row, pair in enumerate((("h", "v"), (1, 2), (3, 4)), 1):
                ws.cell(row, 1).value, ws.cell(row, 2).value = pair
            ws.add_table(Table(name="T", displayName="T", ref="A1:B3", tableStyleInfo=TableStyleInfo(name="Own")))
            fill(wb, ws)
        with zipfile.ZipFile(io.BytesIO(self.made(both))) as z:
            parts = {name: z.read(name).decode().replace(" />", "/>") for name in z.namelist()}  # two spellings
        styles, dxfs = parts["xl/styles.xml"], "".join("<dxf>%s</dxf>" % look for look in looks)
        styles = re.sub("<(dxfs|tableStyles)[^>]*?(/>|>.*?</\\1>)", "", styles, flags=re.S)
        self.assertEqual(styles.count("</styleSheet>"), 1)
        parts["xl/styles.xml"] = styles.replace("</styleSheet>", (
            '<dxfs count="%d">%s</dxfs><tableStyles count="1" defaultTableStyle="TableStyleMedium9" '
            'defaultPivotStyle="PivotStyleLight16"><tableStyle name="Own" pivot="0" count="1">%s</tableStyle>'
            '</tableStyles></styleSheet>') % (len(looks), dxfs, style or '<tableStyleElement type="wholeTable"/>'))
        for name, change in (("xl/tables/table1.xml", table), ("xl/worksheets/sheet1.xml", sheet)):
            if change and change[0]:
                self.assertIn(change[0], parts[name])
                parts[name] = parts[name].replace(*change, 1)
        return xlsx_bytes(parts)

    def test_table_style_that_lost_bold_off_is_refused(self):  # CDX-XLSXDERIVE1FIX10R2 F5
        if self.absent():
            return
        for element in ("wholeTable", "headerRow", "firstRowStripe"):
            style = '<tableStyleElement type="%s" dxfId="1"/>' % element
            with self.subTest(element=element):
                self.derived(self.table_file(self.OFF, self.LOOK, style=style))  # nothing refers to the first
                self.lost(self.table_file(self.LOOK, self.OFF, style=style))

    def test_every_dxf_reference_is_compared(self):  # F5 as a class
        if self.absent():
            return
        import openpyxl
        color = '<filterColumn colId="0"><colorFilter dxfId="0"/></filterColumn></autoFilter>'
        sort = '<sortState ref="A2:B3"><sortCondition ref="A2:A3" sortBy="cellColor" dxfId="0"/></sortState>'
        column, filtered = '<tableColumn id="1" ', '<autoFilter ref="A1:B3"/>'
        files = {"style": {"style": '<tableStyleElement type="wholeTable" dxfId="0"/>'},
                 "sheet color": {"sheet": ("</sheetData>", '</sheetData><autoFilter ref="D1:E3">' + color)},
                 "sheet sort": {"sheet": ("</sheetData>", '</sheetData><autoFilter ref="D1:E3">' + sort.replace(
                     "A2", "D2").replace("B3", "E3").replace("A3", "D3") + "</autoFilter>")},
                 "table color": {"table": (filtered, filtered.replace("/>", ">") + color)},
                 "table sort": {"table": (filtered, filtered + sort)}}
        for name in ("headerRowDxfId", "dataDxfId", "totalsRowDxfId", "headerRowBorderDxfId", "tableBorderDxfId",
                     "totalsRowBorderDxfId"):
            files["table " + name] = {"table": ('ref="A1:B3"', 'ref="A1:B3" %s="0"' % name)}
        for name in ("headerRowDxfId", "dataDxfId", "totalsRowDxfId"):
            files["column " + name] = {"table": (column, column + '%s="0" ' % name)}
        save = openpyxl.Workbook.save

        def moved(wb, target):
            wb._differential_styles.styles.reverse()
            return save(wb, target)
        for name, places in files.items():
            with self.subTest(place=name):
                raw = self.table_file(self.LOOK, "<font><i/></font>", **places)
                self.derived(raw)
                self.lost(self.table_file(self.OFF, **places))
                with mock.patch.object(openpyxl.Workbook, "save", moved):  # the number stays, the dxf does not
                    self.lost(raw)

    def test_a_dxf_reference_is_found_by_its_name_alone(self):
        def looks(text):
            return dict(studio_xlsx._looks(('<a xmlns="urn:a" xmlns:p="urn:p">%s</a>' % text).encode(), {0: "x"}))
        self.assertEqual([(key[1], key[4], count) for key, count in looks('<b p:laterDxfId="0"/><b p:laterDxfId="0"/>').items()],
                         [("laterDxfId", "x", 2)])
        self.assertEqual([key[4] for key in looks('<b dxfId="7"/>')], [None])
        self.assertEqual(looks('<extLst><b dxfId="0"/></extLst><b dxf="0"/>'), {})  # an extension has its own dxfs
        self.assertNotEqual(looks('<b type="q" dxfId="0"/><b type="r"/>'), looks('<b type="q"/><b type="r" dxfId="0"/>'))
        self.assertNotEqual(looks('<b name="q" dxfId="0"/>'), looks('<b name="r" dxfId="0"/>'))
        with self.assertRaises(ValueError):
            looks('<b dxfId="x"/>')

    def test_a_dxf_reference_in_a_relations_part_is_compared(self):  # CDX-XLSXDERIVE1RL F3
        if self.absent():
            return
        with zipfile.ZipFile(io.BytesIO(self.table_file(self.LOOK))) as z:
            parts = {name: z.read(name).decode() for name in z.namelist()}
        self.derived(xlsx_bytes(parts))
        for part in ("_rels/.rels", "xl/_rels/workbook.xml.rels"):
            with self.subTest(part=part):
                self.lost(xlsx_bytes({**parts, part: parts[part].replace(
                    "<Relationships ", '<Relationships xmlns:p="urn:p" p:laterDxfId="0" ', 1)}))

    FORMAT = ("font", "fill", "border", "alignment", "protection", "number_format")

    def dressed(self, line, name, code):
        """Gives a cell, row or column a look that differs from the default in each part of FORMAT."""
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Protection, Side
        line.font, line.fill = Font(name=name, bold=True), PatternFill("solid", fgColor="FFFFC7CE")
        line.border, line.alignment = Border(left=Side("thin"), top=Side("thick")), Alignment("center", wrap_text=True)
        line.protection, line.number_format = Protection(locked=False), code

    def format_of(self, cell):
        return [repr(getattr(cell, part)) for part in self.FORMAT]

    def test_new_cell_takes_the_whole_line_style(self):  # CDX-XLSXDERIVE1FIX10R2 F6
        if self.absent():
            return

        def fill(wb, ws):
            self.dressed(ws.column_dimensions["B"], "Arial", "0.00")
            self.dressed(ws.column_dimensions["C"], "Courier", "General")  # no code, still a look
            self.dressed(ws.row_dimensions[4], "Verdana", "0%")
        append = {"op": "append_rows", "sheet": "S1", "rows": [[1, 2, 3], ["x", "y", None, "z"]]}
        steps = [{**STEP, "cell": cell} for cell in ("B3", "C3", "D3", "B4", "D4")] + [append]
        raw = self.made(fill)
        ws = self.derived(raw, steps)[1]["S1"]
        lines = {"A": None, "B": ws.column_dimensions["B"], "C": ws.column_dimensions["C"], "D": None}
        for cell in ("B3", "C3", "D3", "B4", "D4", "A5", "B5", "C5", "A6", "B6", "D6"):
            with self.subTest(cell=cell):
                self.assertIsNotNone(ws[cell].value)
                line = ws.row_dimensions[4] if cell[1] == "4" else lines[cell[0]]
                self.assertEqual(self.format_of(ws[cell]), self.format_of(line or ws["A1"]))
        self.assertEqual([ws[cell].font.name for cell in ("B3", "C3", "D3", "B4")], ["Arial", "Courier", "Calibri", "Verdana"])

    def test_neg_new_cell_with_another_style_is_refused(self):
        if self.absent():
            return
        import openpyxl
        save = openpyxl.Workbook.save
        for line in ("column", "row"):
            raw = self.made(lambda wb, ws: self.dressed(
                ws.column_dimensions["B"] if line == "column" else ws.row_dimensions[2], "Arial", "0.00"))
            self.derived(raw)
            for part in (*self.FORMAT, "quotePrefix"):
                def saving(wb, target):
                    cell = wb["S1"]["B2"]
                    if part == "quotePrefix":
                        cell._style.quotePrefix = 1
                    else:
                        setattr(cell, part, twin(getattr(wb["S1"]["A1"], part)))
                    return save(wb, target)
                with self.subTest(line=line, part=part), mock.patch.object(openpyxl.Workbook, "save", saving):
                    self.lost(raw)

    def seen(self, raw):
        """What a workbook says, read without the module: {(sheet, cell): value and format}, and the rest."""
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(raw))
        cells = {(ws.title, cell.coordinate): (cell.value, *self.format_of(cell))
                 for ws in wb for row in ws.iter_rows() for cell in row
                 if cell.value is not None or getattr(cell, "has_style", False)}
        rest = {ws.title: [
            {key: (line.width, *self.format_of(line)) for key, line in ws.column_dimensions.items()},
            {key: (line.height, *self.format_of(line)) for key, line in ws.row_dimensions.items() if line.has_style or line.height},
            sorted(map(str, ws.merged_cells.ranges)), [repr(table) for table in ws.tables.values()],
            [(str(area.sqref), [repr(rule) for rule in area.rules]) for area in ws.conditional_formatting],
            repr(ws.freeze_panes), [repr(check) for check in ws.data_validations.dataValidation], ws.print_area,
            [(cell.coordinate, cell.hyperlink.target, cell.hyperlink.location) for row in ws for cell in row
             if getattr(cell, "hyperlink", None)], ws.oddHeader.center.text, ws.oddFooter.left.text] for ws in wb}
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            styles = canonicalize(z.read("xl/styles.xml").decode())  # quotes and blanks say nothing
        names = {name: value.attr_text for name, value in wb.defined_names.items()}
        return cells, rest, (names, styles[styles.index("<dxfs"):styles.index("</tableStyles>")])

    def test_round_trip_changes_only_the_named_cells(self):
        if self.absent():
            return
        from openpyxl.comments import Comment
        from openpyxl.formatting.rule import CellIsRule
        from openpyxl.workbook.defined_name import DefinedName
        from openpyxl.worksheet.datavalidation import DataValidation

        def fill(wb, ws):
            self.dressed(ws.column_dimensions["E"], "Arial", "0.00")
            ws["F1"], ws["F2"], ws.print_area = datetime.datetime(2026, 3, 4, 5, 6), "site", "A1:H8"
            ws["F2"].hyperlink = "https://example.com/a"
            ws.add_data_validation(DataValidation("list", formula1='"a,b"', sqref="F4:F5", allow_blank=True))
            ws.oddHeader.center.text, ws.oddFooter.left.text = "Report &P", "kept"
            self.dressed(ws.row_dimensions[6], "Verdana", "0%")
            self.dressed(ws["A8"], "Courier", "#,##0.0")
            ws["A8"], ws["G1"], ws["B8"] = 1234.5, "wide", "=SUM(A2:A3)"
            ws.merge_cells("G1:H2")
            ws.column_dimensions["G"].width, ws.row_dimensions[2].height, ws.freeze_panes = 22.5, 30, "A2"
            ws.conditional_formatting.add("A2:A3", CellIsRule("greaterThan", ["2"]))
            wb.defined_names["Total"] = DefinedName("Total", attr_text="'S1'!$A$8")
            wb.create_sheet("S2")["A1"] = "other"
        italic, whole = '<font><i val="1"/></font>', '<tableStyleElement type="wholeTable" dxfId="0"/>'
        rule = ("<cfRule ", '<cfRule dxfId="1" ')
        raw = self.table_file(self.LOOK, italic, style=whole, sheet=rule, fill=fill)
        before = self.seen(raw)
        self.assertIn('<b val="1"', before[2][1])
        self.assertEqual(before[0]["S1", "F1"][0], datetime.datetime(2026, 3, 4, 5, 6))
        self.assertEqual((len(before[1]["S1"][6]), before[1]["S1"][7:]), (1, [
            "'S1'!$A$1:$H$8", [("F2", "https://example.com/a", None)], "Report &P", "kept"]))
        for step, named in ((STEP, {"B2": 7}), ({**STEP, "cell": "A8", "value": 2}, {"A8": 2}),
                            ({**STEP, "cell": "G1", "value": "x"}, {"G1": "x"}),
                            ({**STEP, "cell": "E4"}, {"E4": 7}), ({**STEP, "cell": "J6", "value": 0.5}, {"J6": 0.5}),
                            ({**STEP, "cell": "B8", "value": None}, {"B8": None}),
                            ({"op": "append_rows", "sheet": "S1", "rows": [[1, None, "x"], [2]]},
                             {"A9": 1, "C9": "x", "A10": 2}),
                            ({"op": "add_sheet", "name": "S3"}, {})):
            with self.subTest(step=str(step)[:80]):
                after = self.seen(self.derived(raw, [step])[0])
                if step["op"] == "add_sheet":
                    self.assertIn("S3", after[1])
                    del after[1]["S3"]
                changed = {key for key in before[0].keys() | after[0].keys() if before[0].get(key) != after[0].get(key)}
                self.assertEqual(changed, {("S1", cell) for cell in named})
                self.assertEqual(after[1:], before[1:])
                for cell, value in named.items():
                    now = after[0].get(("S1", cell), (None,))[0]
                    self.assertEqual((type(now), now), (type(value), value), cell)
                for cell in named.keys() - {"E4", "J6", "A9", "C9", "A10"}:  # a cell that was there keeps its format
                    self.assertEqual(after[0].get(("S1", cell), before[0]["S1", cell])[1:], before[0]["S1", cell][1:])
        # what openpyxl would change, or the module does not carry, refuses instead of coming back changed
        self.lost(self.table_file(self.OFF, italic, style=whole, sheet=rule, fill=fill))

        def noted(wb, ws):
            fill(wb, ws)
            ws["A8"].comment = Comment("a", "b")
        self.assertEqual(studio_xlsx.derive_xlsx(self.table_file(self.LOOK, italic, style=whole, sheet=rule, fill=noted),
                                                 [STEP]), Refused("not_editable:relation"))

    def test_derive_keeps_the_column_widths_or_refuses(self):  # CDX-XLSXDERIVE1FIX4 F15
        if self.absent():
            return
        for col, taken in (('style="0"', False), ('hidden="1"', False), ('width="0"', False), ('width="9.140625"', True),
                           ('width="8.7109375" style="0" customWidth="1"', True), ('width="0" hidden="1"', True),
                           ('width="10.85546875" bestFit="1"', True), ('width="9.1406250000000071"', True)):
            with self.subTest(col=col):
                sheet = sheet_part('<row r="1">%s</row>' % self.ONE, before='<cols><col min="2" max="3" %s/></cols>' % col)
                out = studio_xlsx.derive_xlsx(editable_bytes(sheet=sheet, book=workbook_part("<calcPr/>")), [STEP])
                self.assertEqual(type(out) if taken else out, bytes if taken else self.LOST, str(out)[:80])

    def test_derive_takes_only_parts_of_the_workbook_namespace(self):  # CDX-XLSXDERIVE1FIX4 F18
        if self.absent():
            return
        for more in ('<z:calcPr xmlns:z="urn:z"/>', '<calcPr/><z:bookViews xmlns:z="urn:z"/>', '<calcPr xmlns="urn:z"/>'):
            with self.subTest(more=more):
                self.assertEqual(studio_xlsx.derive_xlsx(editable_bytes(book=workbook_part(more)), [STEP]),
                                 Refused("not_editable:content"))
        own = '<calcPr/><a:revisionPtr xmlns:a="urn:a"/><a:AlternateContent xmlns:a="urn:a"/>'
        self.assertIsInstance(studio_xlsx.derive_xlsx(editable_bytes(book=workbook_part(own)), [STEP]), bytes)

    def test_derive_keeps_a_box_around_a_merged_range(self):  # openpyxl moves its borders between the cells
        if self.absent():
            return

        def fill(wb, ws):
            from openpyxl.styles import Border, Side
            line = Side("thin")
            for row in ws["D1:F2"]:
                for cell in row:
                    cell.border = Border(top=line if cell.row == 1 else None, bottom=line if cell.row == 2 else None,
                                         left=line if cell.column == 4 else None, right=line if cell.column == 6 else None)
            ws["D1"] = "box"
            ws.merge_cells("D1:F2")
        sheet = self.derived(self.made(fill))[1]["S1"]
        self.assertEqual([sheet["D1"].border.left.style, sheet["F2"].border.right.style], ["thin", "thin"])

    def test_derive_takes_the_accepted_losses(self):  # CDX-XLSXDERIVE1FIX3 F1, F3, F4, F5: in the docstring
        if self.absent():
            return
        merge = '<mergeCells count="1"><mergeCell ref="A1:B1"/></mergeCells>'
        book = workbook_part("<calcPr/>").replace("<sheets>", '<workbookPr backupFile="1" filterPrivacy="1" updateLinks="never" '
                                                       'defaultThemeVersion="124226"/><sheets>')
        for name, raw in (("double", self.cell_file('<c r="A1"><v>9007199254740993</v></c>')),
                          ("workbookPr", editable_bytes(book=book)),
                          ("merged", self.cell_file(self.ONE + '<c r="B1" s="1"/>', after=merge))):
            with self.subTest(name=name):
                self.assertEqual(self.derived(raw)[1]["S1"]["B2"].value, 7)

    def named(self, *names, sheets=("S1",), after=""):
        """derive_xlsx of a workbook with these defined names (names_part), each sheet with the XML after."""
        parts = {"xl/worksheets/sheet%d.xml" % at: sheet_part('<row r="1"><c r="A1"><v>1</v></c></row>', after)
                 for at in range(1, len(sheets) + 1)}
        return studio_xlsx.derive_xlsx(editable_bytes(
            parts, book=names_part(*names, more="<calcPr/>", sheets=sheets),
            rels=rels_part(*(("worksheet", part[3:]) for part in parts))), [{**STEP, "sheet": sheets[0]}])

    def test_derive_refuses_a_defined_name_saved_another_way(self):  # CDX-XLSXDERIVE1RLFIXR2 F11
        if self.absent():
            return
        area, titles = "_xlnm.Print_Area", "_xlnm.Print_Titles"
        for why, name, text in (
                ("two ranges out of order", area, "'S1'!$D$1:$F$10,'S1'!$A$1:$B$10"),
                ("three columns C, B, A", area, "S1!$C$1:$C$9,S1!$B$1:$B$9,S1!$A$1:$A$9"),
                ("a range twice", area, "S1!$A$1:$B$2,S1!$A$1:$B$2"),
                ("a range twice, apart", area, "S1!$A$1:$B$2,S1!$D$1,S1!$A$1:$B$2"),
                ("another sheet", area, "S2!$A$1:$B$2"), ("columns before rows", titles, "S1!$A:$B,S1!$1:$2"),
                ("a reserved word", "Criteria", "S1!$A$1")):
            with self.subTest(why=why):  # no filter: each refuses for its own name
                self.assertEqual(self.named((name, "0", text), sheets=("S1", "S2")), self.LOST)
        self.assertEqual(self.named((area, "0", "S1!$A$1:$B$2"), (area, "1", "S2!$D$1,S2!$A$1"), sheets=("S1", "S2")),
                         self.LOST)

    def test_derive_refuses_a_filter_name_the_library_drops_or_changes(self):  # CDX-XLSXDERIVE1RLFIX2 F1
        if self.absent():
            return
        name, one, on = "_xlnm._FilterDatabase", "S1!$A$1:$B$2", '<autoFilter ref="A1:B2"/>'
        for why, names, after in (
                ("no filter", [(name, "0", one)], ""), ("no filter, two areas", [(name, "0", one + ",S1!$D$1:$E$2")], ""),
                ("no filter, no text", [(name, "0", "")], ""), ("no filter, a lost range", [(name, "0", "S1!#REF!")], ""),
                ("no filter, the second sheet", [(name, "1", "S2!$A$1:$B$2")], ""),
                ("no filter, a print area is kept", [(name, "0", one), ("_xlnm.Print_Area", "0", one)], ""),
                ("not the range of the filter", [(name, "0", "S1!$A$1:$B$3")], on),
                ("two areas, one filter", [(name, "0", one + ",S1!$D$1:$E$2")], on),
                ("the name twice", [(name, "0", one), (name, "0", one)], on), ("no text", [(name, "0", "")], on),
                ("the range on another sheet", [(name, "0", "S2!$A$1:$B$2")], on)):
            with self.subTest(why=why):
                self.assertEqual(self.named(*names, sheets=("S1", "S2"), after=after), self.LOST)
        self.assertEqual(self.named((name, "0", "'a$b,c'!$A$1:$B$2"), sheets=("ab,c",), after=on), self.LOST)  # F2

    def test_derive_takes_the_filter_name_the_library_adds(self):  # the source has the filter and no name for it
        if self.absent():
            return
        out = self.named(sheets=("S1", "S2"), after='<autoFilter ref="A1:B2"/>')
        self.assertIsInstance(out, bytes, str(out)[:80])
        with zipfile.ZipFile(io.BytesIO(out)) as z:
            saved = fromstring(z.read("xl/workbook.xml")).iter("{%s}definedName" % MAIN_NS)
        self.assertEqual([(one.get("name"), one.get("localSheetId"), one.text) for one in saved],
                         [("_xlnm._FilterDatabase", "0", "'S1'!$A$1:$B$2"), ("_xlnm._FilterDatabase", "1", "'S2'!$A$1:$B$2")])

    def test_names_splits_no_reference_in_a_sheet_name(self):  # CDX-XLSXDERIVE1RLFIX2 F2
        def said(text):
            return studio_xlsx._names([("_xlnm._FilterDatabase", "0", text)])[0, "_xlnm._FilterDatabase"]
        for text, want in (("'a$b,c'!$A$1", [("a$b,c", "A1")]), ("'ab,c'!$A$1", [("ab,c", "A1")]),
                           ("'a,$b'!$A$1,'a,$b'!$C$1", [("a,$b", "A1"), ("a,$b", "C1")]),
                           ("'it''s, $'!A1,S1!B2", [("it''s, $", "A1"), ("S1", "B2")]),
                           ("S1!$A$1,,S1!$B$1,", [("S1", "A1"), ("", ""), ("S1", "B1"), ("", "")]),
                           ("'a,b!$A$1", [("", "'a"), ("b", "A1")]), ("", [("", "")])):
            with self.subTest(text=text):
                self.assertEqual(said(text), [want])

    def test_derive_keeps_the_references_of_a_defined_name(self):  # CDX-XLSXDERIVE1RLFIXR2 F11
        if self.absent():
            return
        area, titles, after = "_xlnm.Print_Area", "_xlnm.Print_Titles", '<autoFilter ref="A1:B2"/>'
        for names, sheet, after in (
                ([(area, "0", "S1!$A$1:$C$9")], "S1", ""), ([(area, "0", "'S1'!$B$2")], "S1", ""),
                ([(area, "0", "S1!$A$1:$B$9,S1!$D$1:$F$9")], "S1", ""),
                ([(titles, "0", "S1!$1:$2,S1!$A:$B")], "S1", ""), ([(titles, "0", "S1!$A:$B")], "S1", ""),
                ([(area, "0", "'a''b $c'!$A$1:$B$2"), (titles, "0", "'a''b $c'!$1:$1")], "a'b $c", ""),
                ([("_xlnm._FilterDatabase", "0", "S1!$A$1:$B$2"), (area, "0", "S1!$A$1:$B$2")], "S1", after),
                ([(area, "0", "S1!$A$1")], "S1", after),
                ([("_xlnm._FilterDatabase", "0", "S1!A1:B2")], "S1", after),
                ([("_xlnm._FilterDatabase", "0", "'a$b,c'!$A$1:$B$2")], "a$b,c", after),
                ([("Two", None, "S1!$D$1:$E$2,S1!$A$1:$B$2,S1!$A$1:$B$2"), ("Two", "0", "S1!$B$1,S1!$A$1"),
                  ("Rate", None, "0.19")], "S1", "")):
            with self.subTest(names=names):
                out = self.named(*names, sheets=(sheet,), after=after)
                self.assertIsInstance(out, bytes, str(out)[:80])
                with zipfile.ZipFile(io.BytesIO(out)) as z:
                    saved = fromstring(z.read("xl/workbook.xml")).iter("{%s}definedName" % MAIN_NS)
                got = {(one.get("name"), one.get("localSheetId")): one.text for one in saved}
                for name, at, text, *_ in names:
                    self.assertEqual(got[name, at].replace("'S1'", "S1").replace("$", ""),
                                     text.replace("'S1'", "S1").replace("$", ""))

    def test_derive_compares_every_attribute_of_a_defined_name(self):  # CDX-XLSXDERIVE1RLFIX3 F2, F1
        if self.absent():
            return
        filtered, area, titles = "_xlnm._FilterDatabase", "_xlnm.Print_Area", "_xlnm.Print_Titles"
        text, on = "S1!$A$1:$B$2", '<autoFilter ref="A1:B2"/>'
        for name, where, more in (
                (filtered, text, 'hidden="1" comment="Keep me"'), (filtered, text, 'hidden="0"'), (filtered, text, 'comment=""'),
                (area, text, 'comment="Keep me"'), (area, text, 'comment="0"'), (area, text, 'hidden="1"'),
                (area, text, 'hidden="true"'), (area, text, 'description="d"'), (titles, "S1!$1:$2", 'comment="Keep me"'),
                (filtered, text + "$", 'hidden="1"'), (filtered, "S1!$$A$1:$B$2", 'hidden="1"')):  # a "$" that marks nothing
            with self.subTest(name=name, where=where, more=more):
                self.assertEqual(self.named((name, "0", where, more), after=on), self.LOST)
        for name, sheet, more in ((filtered, "0", 'function="false" hidden="true" vbProcedure="false"'),  # LibreOffice
                                  (area, "0", 'function="false" hidden="false" vbProcedure="false"'), (area, "0", 'xlm="0"'),
                                  ("Rate", None, 'comment="Keep me" hidden="1"'), ("Rate", "0", 'comment="true"')):
            with self.subTest(name=name, more=more):
                out = self.named((name, sheet, text, more), after=on)
                with zipfile.ZipFile(io.BytesIO(out)) as z:
                    saved = {n.get("name"): n for n in fromstring(z.read("xl/workbook.xml")).iter("{%s}definedName" % MAIN_NS)}
                self.assertEqual(saved[name].get("comment"), re.search('comment="(.*?)"|$', more)[1])

    def test_derive_refuses_a_row_or_column_saved_another_way(self):  # CDX-XLSXDERIVE1RLFIX3 F7
        if self.absent():
            return
        import openpyxl
        def file(row="", col='width="9"'):
            return editable_bytes(book=workbook_part("<calcPr/>"), sheet=sheet_part(
                '<row r="1"><c r="A1"><v>1</v></c></row><row r="3" %s/>' % row, before='<cols><col min="2" max="3" %s/></cols>' % col))
        for more in ('ht="0" customHeight="1"', 'ht="0"', 'ht="0.0" customHeight="1" outlineLevel="1"', 'customHeight="1"',
                     'ht="0" hidden="0"'):
            with self.subTest(row=more):
                self.lost(file(more))
        for more, want in (('ht="30" customHeight="1"', (30, False, 0, False)), ('ht="15.75"', (15.75, False, 0, False)),
                           ('hidden="1"', (None, True, 0, False)), ('ht="0" hidden="1" customHeight="1"', (None, True, 0, False)),
                           ('ht="12" hidden="true" outlineLevel="2"', (12, True, 2, False)),
                           ('outlineLevel="1" collapsed="1"', (None, False, 1, True)),
                           ('hidden="0" customHeight="0" collapsed="false"', (None, False, 0, False))):
            with self.subTest(row=more):
                line = self.derived(file(more))[1]["S1"].row_dimensions[3]
                self.assertEqual((line.ht, bool(line.hidden), line.outlineLevel or 0, bool(line.collapsed)), want)
        for more in ('width="9.5"', 'width="9.5" customWidth="1" hidden="1"', 'width="0" hidden="1" customWidth="1"',
                     'width="9" outlineLevel="1" collapsed="1"'):
            with self.subTest(col=more):
                self.derived(file(col=more))
        self.derived(raw := file('ht="30" customHeight="1" hidden="1" outlineLevel="1"', 'width="9" hidden="1" outlineLevel="1"'))
        save = openpyxl.Workbook.save
        for lines, at, name, value in (("row", 3, "height", 31), ("row", 3, "hidden", False), ("row", 3, "outlineLevel", 2),
                                       ("row", 1, "hidden", True), ("column", "B", "hidden", False),
                                       ("column", "B", "outlineLevel", 0), ("column", "B", "collapsed", True)):
            def saving(wb, target):
                setattr(getattr(wb["S1"], lines + "_dimensions")[at], name, value)
                return save(wb, target)
            with self.subTest(lines=lines, name=name), mock.patch.object(openpyxl.Workbook, "save", saving):
                self.lost(raw)

    def test_derive_refuses_a_user_name_the_library_changed(self):  # CDX-XLSXDERIVE1RLFIXR2 F11
        if self.absent():
            return
        import openpyxl
        load, save, raw = openpyxl.load_workbook, openpyxl.Workbook.save, editable_bytes(
            book=names_part(("Two", None, "S1!$D$1,S1!$A$1"), more="<calcPr/>"))
        for text, sheet, taken in (("S1!$D$1,S1!$A$1", None, True), ("S1!$A$1,S1!$D$1", None, False),
                                   ("S1!$D$1", None, False), ("S1!$D$1,S1!A$1", None, False),
                                   ("S1!$D$1,S1!$A$1", "S1", False), (None, None, False), ("", None, False)):
            def change(wb):
                name = wb.defined_names["Two"] if text == "" else wb.defined_names.pop("Two")
                if text is not None:  # None: the name is gone; "": a second one is there
                    (wb[sheet] if sheet else wb).defined_names.add(type(name)(
                        "Two" if text else "More", attr_text=text or "S1!$A$1"))
                return wb
            for owner, name, changing in ((openpyxl, "load_workbook", lambda *a, **k: change(load(*a, **k))),
                                          (openpyxl.Workbook, "save", lambda wb, to: save(change(wb), to))):
                with self.subTest(text=text, sheet=sheet, when=name), mock.patch.object(owner, name, changing):
                    out = studio_xlsx.derive_xlsx(raw, [STEP])
                    self.assertEqual(type(out) if taken else out, bytes if taken else self.LOST, str(out)[:80])

    def settings_file(self, book="", view="", calc=""):
        return editable_bytes(book=workbook_part("<calcPr %s/>" % calc).replace(
            "<sheets>", "<workbookPr %s/><bookViews><workbookView %s/></bookViews><sheets>" % (book, view)))

    def test_derive_refuses_a_workbook_setting_openpyxl_drops(self):  # CDX-XLSXDERIVE1RL F1
        if self.absent():
            return
        for said, default in (('showObjects="none"', "all"),
                              ('showObjects="placeholders"', "all"), ('autoCompressPictures="0"', "1"),
                              ('showInkAnnotation="0"', "true"), ('saveExternalLinkValues="0"', "1"),
                              ('hidePivotFieldList="1"', "0"), ('showBorderUnselectedTables="false"', "1"),
                              ('promptedSolutions="1"', "false"), ('publishItems="1"', "0")):
            with self.subTest(said=said):
                self.lost(self.settings_file(said))
                self.derived(self.settings_file('%s="%s"' % (said.split("=")[0], default)))

    def test_derive_takes_the_settings_excel_writes(self):
        if self.absent():
            return
        import openpyxl
        view = 'xWindow="-120" yWindow="-120" windowWidth="29040" windowHeight="15840" tabRatio="700"'
        book, calc = 'date1904="1" codeName="ThisWorkbook" defaultThemeVersion="166925"', 'calcId="191029" iterate="1"'
        raw = self.settings_file(book, view + ' xr2:uid="{0}" xmlns:xr2="urn:q"', calc)
        wb = self.derived(raw)[1]
        self.assertEqual((wb.code_name, wb.epoch.year, wb.views[0].xWindow, wb.views[0].tabRatio, wb.calculation.iterate),
                         ("ThisWorkbook", 1904, -120, 700, True))
        self.derived(self.settings_file(calc='calcId="191029"', view=view, book='defaultThemeVersion="166925"'))
        save = openpyxl.Workbook.save
        for place, name, value in (("calculation", "iterate", False), ("calculation", "calcMode", "manual"),
                                   ("view", "tabRatio", 600), ("view", "xWindow", 0), ("book", "code_name", "x")):
            def saving(wb, target):
                setattr({"calculation": wb.calculation, "view": wb.views[0], "book": wb}[place], name, value)
                return save(wb, target)
            with self.subTest(name=name), mock.patch.object(openpyxl.Workbook, "save", saving):
                self.lost(raw)

    def test_derive_keeps_the_custom_properties_or_refuses(self):  # CDX-XLSXDERIVE1RL F2
        if self.absent():
            return
        import openpyxl
        raw = custom_file(("", "lpwstr", "a  b"), ("", "i4", "5"), ("", "r8", "0.1"), ("", "bool", "true"),
                          ("", "filetime", "2026-01-02T03:04:05Z"))
        kept = [(each.name, each.value) for each in self.derived(raw)[1].custom_doc_props.props]
        self.assertEqual(kept, [("P0", "a  b"), ("P1", 5), ("P2", 0.1), ("P3", True),
                                ("P4", datetime.datetime(2026, 1, 2, 3, 4, 5))])
        self.lost(custom_file(("", "filetime", "2026-01-02T03:04:05.5Z")))  # openpyxl drops the fraction
        for value in ("0.3", "1.50", "1E3", "-2", "0.30000000000000004", "-1.0000000000000002E-5", "12345678901234567"):
            with self.subTest(r8=value):  # CDX-XLSXDERIVE1RLFIX3 F6: openpyxl writes 16 digits
                (self.lost if len(value) > 16 else self.derived)(custom_file(("", "r8", value)))
        save = openpyxl.Workbook.save
        for at, name, value in ((0, "value", "a b"), (1, "value", 6), (2, "name", "Q"), (3, "value", False)):
            def saving(wb, target):
                setattr(wb.custom_doc_props.props[at], name, value)
                return save(wb, target)
            with self.subTest(at=at), mock.patch.object(openpyxl.Workbook, "save", saving):
                self.lost(raw)

    def test_derive_compares_only_what_no_step_names(self):
        if self.absent():
            return
        steps = [{"op": "append_rows", "sheet": "S1", "rows": [[1, None, "x"], ["y"]]}, {"op": "add_sheet", "name": "New"},
                 {"op": "set_cell", "sheet": "New", "cell": "C3", "value": "z"}, {**STEP, "cell": "A1", "value": "over"}]
        wb = self.derived(self.made(lambda wb, ws: ws.append(["kept"])), steps)[1]
        self.assertEqual([[cell.value for cell in row] for row in wb["S1"]["A1:C4"]],
                         [["over", None, None], ["kept", None, None], [1, None, "x"], ["y", None, None]])
        self.assertEqual(wb["New"]["C3"].value, "z")

    def test_derive_refuses_text_in_a_data_table_formula(self):  # openpyxl keeps only the attributes
        if self.absent():
            return
        cell = '<c r="A1"><f t="dataTable" ref="A1" dt2D="0" dtr="0" r1="C1">%s</f><v>1</v></c>'
        self.lost(self.cell_file(cell % "1+1"))
        self.derived(self.cell_file(cell % ""))

    def test_derive_keeps_the_formulas_it_accepts(self):
        if self.absent():
            return
        for text, copy in (
                ("SUM(A1:B2)", "SUM(B2:C3)"), ("LOG10(A1)", "LOG10(B2)"), ("$A$1+$A1+A$1", "$A$1+$A2+B$1"),
                ("'My sheet'!B2", "'My sheet'!C3"), ("SUM(A:A,1:1,$A:B)", "SUM(B:B,2:2,$A:C)"), ("S1!A1:B2", "S1!B2:C3"),
                ("SUM(S1:S2!A1)", "SUM(S1:S2!B2)"), ("LOG10+1", "LOH11+1"), ("XFC1048575", "XFD1048576"),
                ("$XFD$1048576", "$XFD$1048576"), ("A$1:B$1048576", "B$1:C$1048576"), ("SUM(T[x],T[[a]:[b]],[y])", "SUM(T[x],T[[a]:[b]],[y])"),
                ("IF(A1&lt;&gt;1.5E-3,TRUE,#N/A)", "IF(B2&lt;&gt;1.5E-3,TRUE,#N/A)"), ('A1&amp;"YTD2020  Rate"', 'B2&amp;"YTD2020  Rate"'),
                ("-A1%+{1,2;3,4} * 2", "-B2%+{1,2;3,4} * 2"), ("_xlfn.CONCAT(A1,\nB1)", "_xlfn.CONCAT(B2,\nC2)")):
            with self.subTest(text=text):
                sheet = self.derived(self.shared_file(text))[1]["S1"]
                read = [value.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&") for value in (text, copy)]
                self.assertEqual([sheet["D3"].value, sheet["E4"].value], ["=" + value for value in read])
        for text in ("B1*YTD2020", "1  +  1", "S1!Rate", '"a\nb"', " 1+1 "):  # not copied, so any text
            with self.subTest(plain=text):
                self.assertEqual(self.derived(self.cell_file('<c r="A1"><f>%s</f></c>' % text))[1]["S1"]["A1"].value, "=" + text)
                array = self.derived(self.cell_file('<c r="A1"><f t="array" ref="A1">%s</f></c>' % text))[1]["S1"]["A1"].value
                self.assertEqual((array.ref, array.text), ("A1", "=" + text))

    def test_derive_compares_the_formula_text_with_the_load(self):  # whatever the library does to it
        if self.absent():
            return
        import openpyxl
        load = openpyxl.load_workbook
        for attrs in ("", ' t="array" ref="A1"', ' t="shared" si="0" ref="A1"'):
            def changing(*args, **kwargs):
                wb = load(*args, **kwargs)
                cell = wb["S1"]["A1"]
                if attrs.startswith(' t="a'):
                    cell.value.text = "=1+2"
                else:
                    cell.value = "=1+2"
                return wb

            with self.subTest(attrs=attrs), mock.patch.object(openpyxl, "load_workbook", changing):
                self.lost(self.cell_file('<c r="A1"><f%s>1+1</f></c>' % attrs))

    def test_derive_keeps_ordinary_structured_references(self):  # CLREV-XLSXDERIVE1FIX2 F1
        if self.absent():
            return
        texts = ["SUM(T[v])", "T[[#Totals],[v]]/SUM(T[[h]:[v]])", "SUMIFS(T[v],T[h],A1)+T[v]*2"] * 20
        table = TABLE.replace('name="v"/>', 'name="v">\n<calculatedColumnFormula>T[h]*2</calculatedColumnFormula></tableColumn>')
        rows = '<row r="1"><c r="A1" t="str"><v>h</v></c><c r="B1" t="str"><v>v</v></c></row>' + "".join(
            '<row r="%d">%s%s</row>' % (at, shared("D%d" % at, str(at), "D%d:E%d" % (at, at), text), shared("E%d" % at, str(at)))
            for at, text in enumerate(texts, 3))
        raw = editable_bytes({"xl/tables/table1.xml": table}, sheet_rels=rels_part(("table", "../tables/table1.xml")),
                             book=workbook_part("<calcPr/>"), sheet=sheet_part(rows, after='<tableParts count="1"><tablePart r:id="rId1"/></tableParts>'))
        sheet = self.derived(raw)[1]["S1"]
        self.assertEqual([sheet["D%d" % at].value for at in range(3, 63)], ["=" + text for text in texts])
        self.assertEqual(sheet["E5"].value, "=SUMIFS(T[v],T[h],B1)+T[v]*2")
        self.assertEqual(sheet.tables["T"].tableColumns[1].calculatedColumnFormula.attr_text, "T[h]*2")

    def test_shared_formula_work_is_bounded(self):  # CLREV-XLSXDERIVE1FIX2 F1: characters scanned, not a clock
        if self.absent():
            return
        from openpyxl.formula.tokenizer import Tokenizer
        parse, scanned = Tokenizer._parse_brackets, []

        def counted(tokenizer):
            scanned.append(len(tokenizer.formula) - tokenizer.offset)
            return parse(tokenizer)

        for count, takes in ((3, True), (4, False)):
            del scanned[:]
            raw = editable_bytes(sheet=sheet_part(shared_rows(*["T[x]+" * 400 + "1"] * count)), book=workbook_part("<calcPr/>"))
            with self.subTest(count=count), mock.patch.object(Tokenizer, "_parse_brackets", counted):
                out = studio_xlsx.derive_xlsx(raw, [STEP])
                self.assertEqual(isinstance(out, bytes), takes, str(out)[:80])
                self.assertEqual(bool(scanned), takes)  # a refused file never reaches the tokenizer
                self.assertLessEqual(sum(scanned), 2 * studio_xlsx.MAX_FORMULA_WORK)  # the load and _span

    def test_no_library_warning_names_a_cell(self):  # CLREV-XLSXDERIVE1 F3
        if self.absent():
            return
        files = [self.cell_file('<c r="A1" s="1"><v>%s</v></c>' % serial, "yyyy-mm-dd") for serial in ("2958466", "-9999999")]
        files += [self.header_file("oddHeader", "Confidential"), self.header_file("evenFooter", "x")]
        for call in (lambda raw: studio_xlsx.derive_xlsx(raw, [STEP]), studio_xlsx.load_xlsx):
            for index, raw in enumerate(files):
                noise = io.StringIO()
                with self.subTest(index=index), warnings.catch_warnings(), contextlib.redirect_stderr(noise):
                    warnings.simplefilter("always")
                    call(raw)
                    self.assertEqual(noise.getvalue()[:80], "")

    def test_library_errors_are_typed_and_quiet(self):
        if self.absent():
            return
        import openpyxl
        raw, noise = self.made(), io.StringIO()
        with contextlib.redirect_stderr(noise), contextlib.redirect_stdout(noise):
            with mock.patch.object(openpyxl, "load_workbook", side_effect=ValueError("SECRET")):
                self.assertEqual(studio_xlsx.derive_xlsx(raw, [STEP]), Refused("load_failed"))
            with mock.patch.object(openpyxl.Workbook, "save", side_effect=ValueError("SECRET")):
                self.assertEqual(studio_xlsx.derive_xlsx(raw, [STEP]), Refused("edit_failed"))
        self.assertEqual(noise.getvalue(), "")

    def test_coordinates_and_string_indexes_on_the_real_library(self):  # CDX-XLSXLOAD2RRB F5, F6
        if self.absent():
            return
        import openpyxl
        twice = xlsx_parts()
        twice.update({"_rels/.rels": rels_part(("officeDocument", "xl/workbook.xml")), "xl/worksheets/sheet1.xml":
                      sheet_part('<row r="1"><c r="C1"><v>3</v></c><c r="A1"><v>1</v></c><c r="A1"><v>2</v></c></row>')})
        minus = {**xlsx_parts(), "xl/sharedStrings.xml":
                 '<sst xmlns="%s"><si><t>first</t></si><si><t>last</t></si></sst>' % MAIN_NS, "[Content_Types].xml":
                 content_types('<Override PartName="/xl/sharedStrings.xml" ContentType="%s"/>' % SST_TYPE), "_rels/.rels": rels_part(("officeDocument", "xl/workbook.xml")),
                 "xl/worksheets/sheet1.xml": sheet_part('<row r="1"><c r="A1" t="s"><v>-1</v></c></row>')}
        for parts in (twice, minus):
            raw = xlsx_bytes(parts)
            self.assertIsInstance(studio_xlsx.validate_zip(raw), Refused)
            self.assertIsInstance(studio_xlsx.derive_xlsx(raw, [STEP]), Refused)
        self.assertEqual(openpyxl.load_workbook(io.BytesIO(xlsx_bytes(twice)))["S1"]["A1"].value, 2)  # one is lost
        self.assertEqual(openpyxl.load_workbook(io.BytesIO(xlsx_bytes(minus)))["S1"]["A1"].value, "last")


class LandingTests(unittest.TestCase):  # XLSXFROM1RL: where the steps wrote, and the cells of a file as stored
    setUp, made, absent = DeriveTests.setUp, DeriveTests.made, DeriveTests.absent

    def landed(self, raw, *steps):
        """(sheet, cell, kind, value) of every landing; the copy holds what the landings say."""
        found = studio_xlsx.derive_report(raw, list(steps))
        self.assertIsInstance(found, studio_xlsx.Derived, found)
        self.assertEqual(studio_xlsx.derive_xlsx(raw, list(steps)), found.data)  # its answer is still the bytes
        cells = studio_xlsx.read_cells(found.data)
        last = {(one.sheet, one.cell): one for one in found.landed}
        for (sheet, cell), one in last.items():
            if one.kind == "text":
                self.assertTrue(studio_xlsx.text_landed(one.value, cells[sheet].get(cell)))
            elif one.kind not in ("sheet", "empty"):
                self.assertEqual(cells[sheet][cell], (one.kind, one.value))
            else:
                self.assertIsNone(cells[sheet].get(cell))
        return [(one.sheet, one.cell, one.kind, one.value) for one in found.landed]

    def test_every_step_says_where_it_wrote_in_order(self):
        if self.absent():
            return

        def fill(wb, ws):
            ws["B1"].number_format = "yyyy-mm-dd"
            ws["C1"].number_format = "0.00"
        put = [{"op": "set_cell", "sheet": "S1", "cell": cell, "value": value} for cell, value in
               (("A1", "x"), ("A1", None), ("B1", 45000), ("C1", 1.5), ("D1", True), ("A1", ""))]
        add = [{"op": "append_rows", "sheet": "S1", "rows": [[1.1, None, "z", 7]]},
               {"op": "add_sheet", "name": "S2"}, {"op": "append_rows", "sheet": "S2", "rows": [[False]]}]
        found = self.landed(self.made(fill), *put, *add)
        self.assertEqual(found, [
            ("S1", (1, 1), "text", "x"), ("S1", (1, 1), "empty", None), ("S1", (1, 2), "date", 45000.0),
            ("S1", (1, 3), "number", 1.5), ("S1", (1, 4), "bool", True), ("S1", (1, 1), "text", ""),
            ("S1", (2, 1), "number", 1.1), ("S1", (2, 3), "text", "z"), ("S1", (2, 4), "number", 7.0),
            ("S2", None, "sheet", None), ("S2", (1, 1), "bool", False)])
        self.assertEqual([type(row[3]) for row in found], [str, type(None), float, float, bool, str, float, str,
                                                           float, type(None), bool])

    def test_an_appended_row_lands_below_a_merged_range_and_an_empty_text(self):
        if self.absent():
            return
        add = {"op": "append_rows", "sheet": "S1", "rows": [["t"]]}
        self.assertEqual(self.landed(self.made(lambda wb, ws: ws.merge_cells("C1:C3")), add),
                         [("S1", (4, 1), "text", "t")])
        self.assertEqual(self.landed(self.made(), {**STEP, "value": ""}, add),
                         [("S1", (2, 2), "text", ""), ("S1", (3, 1), "text", "t")])

    def test_a_text_of_spaces_alone_lands_as_it_was_asked(self):
        """With the writer of this machine and with each of the two of openpyxl (see kept_or_lost): the etree one
        shortens such a text, the lxml one keeps it."""
        if self.absent():
            return
        from openpyxl.cell import _writer as cells
        from openpyxl.worksheet import _writer as sheets
        writers = {"installed": sheets.write_cell, "etree": cells.etree_write_cell, "lxml": cells.lxml_write_cell}
        for text, short in ((" ", None), ("\n\t", None), ("\xa0", "\xa0"), (" \xa0 ", "\xa0"), (" x ", " x ")):
            for writer, write in writers.items():
                with self.subTest(text=text, writer=writer), mock.patch.object(sheets, "write_cell", write):
                    step = {**STEP, "value": text}
                    self.assertEqual(self.landed(self.made(), step), [("S1", (2, 2), "text", text)])
                    if writer != "installed":
                        held = text if writer == "lxml" else short
                        self.assertEqual(studio_xlsx.read_cells(studio_xlsx.derive_xlsx(self.made(), [step]))["S1"]
                                         .get((2, 2)), None if held is None else ("text", held))

    def test_a_landed_text_has_two_forms_in_a_file(self):
        """Hand-made bytes, so that no writer is asked: the text whole (marked), or shortened (no mark)."""
        if self.absent():
            return
        for text, short in ((" ", None), ("\n\t", None), (" \xa0 ", "\xa0"), ("\xa0", "\xa0"), (" x ", " x ")):
            for mark, held in ((' xml:space="preserve"', text), ("", short)):
                with self.subTest(text=text, mark=mark):
                    row = '<row r="1"><c r="A1" t="inlineStr"><is><t%s>%s</t></is></c></row>' % (mark, text)
                    cell = studio_xlsx.read_cells(editable_bytes(sheet=sheet_part(row)))["S1"].get((1, 1))
                    self.assertEqual(cell, None if held is None else ("text", held))
                    self.assertTrue(studio_xlsx.text_landed(text, cell))
        self.assertTrue(studio_xlsx.text_landed("", None))

    def test_neg_a_landed_text_has_no_third_form(self):
        for text, held in ((" ", "  "), ("  ", " "), ("\n\t", "\n"), (" \xa0 ", " \xa0"), (" \xa0 ", None), ("\xa0", None),
                           ("\xa0", " \xa0"), ("\xa0", " "), (" x ", "x"), (" x ", " x"), ("x", " x "), ("x", None),
                           ("", " "), (" \u2003 ", None), ("\xa0 \xa0", "\xa0\xa0"), ("x", "X")):
            with self.subTest(text=text, held=held):
                self.assertFalse(studio_xlsx.text_landed(text, None if held is None else ("text", held)))
        for kind in ("error", "formula", "number", "bool"):
            with self.subTest(kind=kind):
                self.assertFalse(studio_xlsx.text_landed("1", (kind, "1")))

    def test_a_number_in_a_date_format_lands_as_a_date(self):
        if self.absent():
            return
        for code, kind in (("dd/mm/yy", "date"), ("h:mm", "date"), ("0.00", "number"), ("General", "number"),
                           ('"d" 0', "number")):
            raw = self.made(lambda wb, ws: setattr(ws["B2"], "number_format", code))
            with self.subTest(code=code):
                self.assertEqual(self.landed(raw, STEP), [("S1", (2, 2), kind, 7.0)])

    def test_an_east_asian_date_format_is_read_as_a_date(self):
        """Built-in formats 27 to 36 and 50 to 58 have no text in a file."""
        if self.absent():
            return
        for number, kind in ((14, "date"), (26, None), (27, "date"), (36, "date"), (37, None), (49, None),
                             (50, "date"), (58, "date"), (59, None), (2, "number")):
            styles = ('<styleSheet xmlns="%s"><fonts count="1"><font/></fonts><fills count="1"><fill><patternFill/>'
                      '</fill></fills>'
                      '<borders count="1"><border/></borders><cellStyleXfs count="1"><xf numFmtId="0" fontId="0" '
                      'fillId="0" borderId="0"/></cellStyleXfs><cellXfs count="2"><xf numFmtId="0" fontId="0" '
                      'fillId="0" borderId="0"/><xf numFmtId="%d" fontId="0" fillId="0" borderId="0"/></cellXfs>'
                      '</styleSheet>' % (MAIN_NS, number))
            raw = editable_bytes({"xl/styles.xml": styles, "[Content_Types].xml": content_types(
                '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.'
                'spreadsheetml.styles+xml"/>')}, sheet=sheet_part('<row r="1"><c r="A1" s="1"><v>5</v></c></row>'),
                rels=rels_part(("worksheet", "worksheets/sheet1.xml"), ("styles", "styles.xml")))
            with self.subTest(number=number):
                got = studio_xlsx.read_cells(raw)
                self.assertEqual(got, {"S1": {(1, 1): (kind or "number", 5.0)}})
                self.assertEqual(self.landed(raw, {**STEP, "cell": "A1"}), [("S1", (1, 1), kind or "number", 7.0)])

    def test_the_cells_of_a_file_are_read_with_their_kinds(self):
        if self.absent():
            return
        rows = ('<row r="1"><c r="A1"><v>1</v></c><c r="B1" t="b"><v>1</v></c><c r="C1" t="b"><v>0</v></c>'
                '<c r="D1" t="e"><v>#N/A</v></c><c r="E1" t="inlineStr"><is><t>a b</t></is></c>'
                '<c r="F1" t="inlineStr"><is><t></t></is></c><c r="G1"/><c r="H1"><f>A1+1</f><v>9</v></c></row>')
        self.assertEqual(studio_xlsx.read_cells(editable_bytes(sheet=sheet_part(rows))), {"S1": {
            (1, 1): ("number", 1.0), (1, 2): ("bool", True), (1, 3): ("bool", False), (1, 4): ("error", "#N/A"),
            (1, 5): ("text", "a b"), (1, 8): ("formula", "A1+1")}})

    def test_a_shared_formula_is_read_with_its_own_text(self):
        rows = "".join('<row r="%d"><c r="A%d"><v>%d</v></c>%s</row>' % (n, n, n, shared(
            "B%d" % n, **({"ref": "B1:B3", "text": "A1*2"} if n == 1 else {}))) for n in (1, 2, 3))
        raw = editable_bytes(sheet=sheet_part(rows))
        if self.absent():
            return
        cells = studio_xlsx.read_cells(raw)["S1"]
        self.assertEqual([cells[n, 2] for n in (1, 2, 3)], [("formula", "A%d*2" % n) for n in (1, 2, 3)])

    def test_what_cannot_be_read_is_a_typed_refusal(self):
        for raw in (b"PK-SECRET", b"", None, "x", editable_bytes()[:-9]):
            got = studio_xlsx.read_cells(raw)
            self.assertIsInstance(got, Refused)
            self.assertNotIn("SECRET", got.reason)
        with library({"openpyxl"}):
            self.assertEqual(studio_xlsx.read_cells(b"PK-SECRET"), Refused("not_xlsx:eocd"))
        with library(False):
            self.assertEqual(studio_xlsx.read_cells(editable_bytes()), MISSING)
        with library({"openpyxl"}), mock.patch.object(studio_xlsx, "_facts", side_effect=ValueError("SECRET")):
            self.assertEqual(studio_xlsx.read_cells(editable_bytes()), Refused("cells_unread"))


class ExactTests(unittest.TestCase):  # PK4XLSX1: numbers and dates as the file has them, nothing dropped unsaid
    setUp, made, absent = DeriveTests.setUp, DeriveTests.made, DeriveTests.absent
    cell_file, landed = DeriveTests.cell_file, LandingTests.landed
    TAIL = {"op": "set_cell", "sheet": "S1", "cell": "C9", "value": 1}

    def text_of(self, raw, cell="A1"):
        """The <v> of a cell, as the file spells it."""
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            sheet = z.read("xl/worksheets/sheet1.xml").decode()
        return re.search(r'<c r="%s"[^>]*><v>([^<]*)</v>' % cell, sheet)[1]

    def test_integer_above_2_53_that_differs_is_refused(self):
        """2**53 + 1 is no float: read as one it is the number beside it, and a copy with that one passed."""
        if self.absent():
            return
        for text in ("9007199254740993", "-9007199254740993", "9007199254740993.0", "9007199254740993."):
            with self.subTest(text=text):
                raw = self.cell_file('<c r="A1"><v>%s</v></c>' % text)
                whole = int(text.partition(".")[0])
                self.assertEqual(studio_xlsx.read_cells(raw), {"S1": {(1, 1): ("number", whole)}})
                out = studio_xlsx.derive_xlsx(raw, [self.TAIL])
                self.assertIs(type(out), bytes, out)
                self.assertEqual(self.text_of(out), str(whole))
                with mock.patch.object(studio_xlsx, "_written", lambda number: "%.16g" % number):  # as it was
                    self.assertIsInstance(studio_xlsx.derive_xlsx(raw, [self.TAIL]), Refused)

    def test_neg_an_exponent_does_not_hide_a_whole_number(self):  # PK4XLSX1FIX2 F2
        """2**53 + 1 with an exponent or a shifted point is the same number, not the float beside it."""
        whole = 9007199254740993
        for text in ("9007199254740993e0", "9007199254740993E+0", "9007199254740993.0e0", "900719925474099.3e1",
                     "90071992547409930e-1", "9.007199254740993E+15", "0.9007199254740993e16"):
            for sign, number in (("", whole), ("-", -whole)):
                with self.subTest(text=sign + text):
                    found = studio_xlsx._number(sign + text)
                    self.assertEqual((type(found), found), (int, number))
        if self.absent():
            return
        raw = self.cell_file('<c r="A1"><v>9007199254740993e0</v></c>')
        beside = self.cell_file('<c r="A1"><v>9007199254740992</v></c>')
        self.assertEqual(studio_xlsx.read_cells(raw), {"S1": {(1, 1): ("number", whole)}})
        self.assertNotEqual(studio_xlsx.read_cells(raw), studio_xlsx.read_cells(beside))
        self.assertEqual(self.text_of(studio_xlsx.derive_xlsx(raw, [self.TAIL])), str(whole))

    def test_neg_a_cell_of_an_unknown_type_is_not_read(self):  # PK4XLSX1FIX2 F5
        """It is no formula: nothing names what it holds. The same for a bool that is neither true nor false."""
        if self.absent():
            return
        for cell in ('<c r="A1" t="d"><v>2024-01-02</v></c>', '<c r="A1" t="zz"><v>7</v></c>',
                     '<c r="A1" t="b"><v>7</v></c>', '<c r="A1" t="b"><v>TRUE</v></c>'):
            with self.subTest(cell=cell):
                self.assertEqual(studio_xlsx.read_cells(self.cell_file(cell)), Refused("cells_unread"))
        for text, value in (("0", False), ("1", True), ("false", False), ("true", True)):
            with self.subTest(text=text):
                raw = self.cell_file('<c r="A1" t="b"><v>%s</v></c>' % text)
                self.assertEqual(studio_xlsx.read_cells(raw), {"S1": {(1, 1): ("bool", value)}})

    def test_the_parts_of_an_inline_text_are_read_in_order(self):  # PK4XLSX1FIX2 F4
        if self.absent():
            return
        parts = ["%d " % number for number in range(300)]
        cell = '<c r="%s1" t="inlineStr"><is>%s</is></c>'
        raw = self.cell_file(cell % ("A", "".join('<t xml:space="preserve">%s</t>' % part for part in parts))
                             + cell % ("B", "<t>b</t>") + cell % ("C", "") + cell % ("D", "<t></t>"))
        self.assertEqual(studio_xlsx.read_cells(raw), {"S1": {(1, 1): ("text", "".join(parts)), (1, 2): ("text", "b")}})

    def test_a_number_a_float_holds_stays_a_float(self):
        for text, number in (("9007199254740992", 2.0 ** 53), ("9007199254740994", 2.0 ** 53 + 2), ("1e300", 1e300),
                             ("9.0071992547409920E+15", 2.0 ** 53), ("65536.01", 65536.01), (" 7 ", 7.0),
                             ("1e23", 1e23), ("1E+23", 1e23), ("9.9999999999999992E+22", 1e23)):
            with self.subTest(text=text):
                found = studio_xlsx._number(text)
                self.assertEqual((type(found), found), (float, number))

    def test_too_many_cells_are_refused(self):
        if self.absent():
            return
        merged = '<mergeCells count="1"><mergeCell ref="B2:C3"/></mergeCells>'
        linked = '<hyperlinks><hyperlink ref="B2:C3" location="S1!A1"/></hyperlinks>'
        values = "".join('<c r="%s1"><v>1</v></c>' % column for column in "ABCD")
        for name, raw in (("values", self.cell_file(values)), ("merged", self.cell_file("", after=merged)),
                          ("linked", self.cell_file("", after=linked))):
            with self.subTest(name=name):
                with mock.patch.object(studio_xlsx, "MAX_TOTAL_CELLS", 3):
                    self.assertEqual(studio_xlsx.read_cells(raw), Refused("too_large:cells"))
                with mock.patch.object(studio_xlsx, "MAX_TOTAL_CELLS", 4):
                    self.assertIsInstance(studio_xlsx.read_cells(raw), dict)

    def test_the_cells_of_all_sheets_are_counted_together(self):
        if self.absent():
            return

        def fill(wb, ws):
            ws.append([1, 2])
            wb.create_sheet("S2").append([3, 4])
        raw = self.made(fill)
        with mock.patch.object(studio_xlsx, "MAX_TOTAL_CELLS", 4):
            self.assertEqual(studio_xlsx.read_cells(raw), Refused("too_large:cells"))
        with mock.patch.object(studio_xlsx, "MAX_TOTAL_CELLS", 5):
            self.assertEqual({name: len(cells) for name, cells in studio_xlsx.read_cells(raw).items()}, {"S1": 3, "S2": 2})

    def test_a_formula_is_read_with_its_format(self):
        if self.absent():
            return

        def fill(wb, ws):
            for cell, code in (("A1", "General"), ("B1", "yyyy-mm-dd"), ("C1", "0.00")):
                ws[cell] = "=1+1"
                ws[cell].number_format = code
        self.assertEqual(studio_xlsx.read_cells(self.made(fill)), {"S1": {
            (1, 1): ("formula", "1+1"), (1, 2): ("formula", "1+1", "yyyy-mm-dd"), (1, 3): ("formula", "1+1", "0.00")}})
        shared = self.cell_file('<c r="A1" s="1"><f t="shared" ref="A1:B1" si="0">C1+1</f></c>'
                                '<c r="B1" s="1"><f t="shared" si="0"/></c>', code="0.0")
        self.assertEqual([cell[2:] for cell in studio_xlsx.read_cells(shared)["S1"].values()], [("0.0",)] * 2)

    def test_65536_01_is_accepted(self):
        if self.absent():
            return
        for value, text in ((65536.01, "65536.01"), (0.1 + 0.2, "0.30000000000000004"), (1.5, "1.5"), (7, "7"),
                            (1e300, "1e+300"), (-65536.01, "-65536.01")):
            with self.subTest(value=value):
                raw = self.made(lambda wb, ws: None)
                self.landed(raw, {**STEP, "value": value})
                self.assertEqual(self.text_of(studio_xlsx.derive_xlsx(raw, [{**STEP, "value": value}]), "B2"), text)
                self.assertEqual(self.landed(raw, {**STEP, "value": value}), [("S1", (2, 2), "number", float(value))])

    def test_hand_set_height_is_reported(self):
        """A height the program fitted is one set by hand in the copy: said. One the user set is no change."""
        if self.absent():
            return
        for attrs, said in (('ht="30"', (("S1", 1),)), ('ht="30" customHeight="0"', (("S1", 1),)),
                            ('ht="30" customHeight="1"', ()), ('ht="30" customHeight="true"', ()), ("", ())):
            with self.subTest(attrs=attrs):
                raw = editable_bytes({"xl/worksheets/sheet1.xml": sheet_part(
                    '<row r="1" %s><c r="A1"><v>1</v></c></row>' % attrs)})
                found = studio_xlsx.derive_report(raw, [STEP])
                self.assertIsInstance(found, studio_xlsx.Derived, found)
                self.assertEqual(found.heights, said)
                with zipfile.ZipFile(io.BytesIO(found.data)) as z:
                    self.assertEqual(b'customHeight="1"' in z.read("xl/worksheets/sheet1.xml"), "ht=" in attrs)

    def test_inline_text_beside_value_is_named(self):
        if self.absent():
            return
        for cell in ('<c r="A1"><v>5</v><is><t>secret</t></is></c>', '<c r="A1"><is><t>secret</t></is></c>',
                     '<c r="A1" t="inlineStr"><v>5</v><is><t>secret</t></is></c>', '<c r="A1" t="inlineStr"><v>5</v></c>'):
            with self.subTest(cell=cell):
                raw = self.cell_file(cell)
                self.assertEqual(studio_xlsx.derive_report(raw, [self.TAIL]), Refused("not_editable:content"))
                self.assertEqual(studio_xlsx.read_cells(raw), Refused("cells_unread"))
        plain = self.cell_file('<c r="A1" t="inlineStr"><is><t>open</t></is></c>')
        self.assertEqual(studio_xlsx.read_cells(plain), {"S1": {(1, 1): ("text", "open")}})
        self.assertIsInstance(studio_xlsx.derive_report(plain, [self.TAIL]), studio_xlsx.Derived)

    def refused(self, raw, derived="not_editable:lost", read="cells_unread"):
        self.assertEqual(studio_xlsx.read_cells(raw), Refused(read))
        self.assertEqual(studio_xlsx.derive_report(raw, [self.TAIL]), Refused(derived))

    def test_neg_inline_text_beside_a_formula_is_refused(self):  # PK4XLSX1FIX F8
        if self.absent():
            return
        for mark, formula in (("inlineStr", "<f>1+1</f>"), ("str", "<f>1+1</f>"), ("inlineStr", "<f/>"),
                              ("inlineStr", '<f t="shared" ref="A1:A2" si="0">1+1</f>')):
            for text in ("<is><t>secret</t></is>", "<is><r><t>secret</t></r></is>"):
                with self.subTest(mark=mark, formula=formula, text=text):
                    self.refused(self.cell_file('<c r="A1" t="%s">%s%s</c>' % (mark, formula, text)), "not_editable:content")

    def test_neg_no_text_of_a_cell_is_left_out(self):  # PK4XLSX1FIX F9: the runs of a rich text, a second value
        if self.absent():
            return
        for inner in ("<is><r><t>secret</t></r></is>", "<is><t>open</t><r><t>secret</t></r></is>",
                      '<is><t>open</t><rPh sb="0" eb="1"><t>secret</t></rPh></is>',
                      "<is><t>open</t></is><is><t>secret</t></is>", "<is><t>open</t><x:t>secret</x:t></is>"):
            with self.subTest(inner=inner):
                self.assertEqual(studio_xlsx.read_cells(self.cell_file('<c r="A1" t="inlineStr">%s</c>' % inner)),
                                 Refused("cells_unread"))
        for inner in ("<is>secret<t>open</t></is>", "<is><t>open</t>secret</is>"):
            with self.subTest(inner=inner):
                self.assertEqual(studio_xlsx.read_cells(self.cell_file('<c r="A1" t="inlineStr">%s</c>' % inner)),
                                 Refused("cells_unread"))
        for cells in ('secret<c r="A1"/>', '<c r="A1"/>secret'):
            with self.subTest(cells=cells):
                self.assertEqual(studio_xlsx.read_cells(self.cell_file(cells)), Refused("cells_unread"))
        self.assertEqual(studio_xlsx.read_cells(self.cell_file('\n <c r="A1">\n <v>1</v>\n </c>\n ')),
                         {"S1": {(1, 1): ("number", 1.0)}})  # the line breaks of a file written to be read
        for inner in ("<v>1</v><v>2</v>", "<v>1</v><x:v>2</x:v>", "<v>1</v>secret", "secret<v>1</v>", "secret",
                      "<v>1</v><foo>secret</foo>", '<v>1</v><foo val="secret"/>'):
            with self.subTest(inner=inner):
                self.assertEqual(studio_xlsx.read_cells(self.cell_file('<c r="A1">%s</c>' % inner)), Refused("cells_unread"))

    def test_neg_a_number_no_float_holds_is_refused(self):  # PK4XLSX1FIX F2
        if self.absent():
            return
        for text in ("1e-400", "\u0661e-400", "-0.0001E-400", "0." + "0" * 400 + "1", "1e400", "-1E+400"):
            with self.subTest(text=text[:20]):
                self.refused(self.cell_file('<c r="A1"><v>%s</v></c>' % text))
        for text, value in (("0e-400", 0.0), ("0.000", 0.0), ("5e-324", 5e-324), ("1e308", 1e308)):
            with self.subTest(text=text):
                self.assertEqual(studio_xlsx.read_cells(self.cell_file('<c r="A1"><v>%s</v></c>' % text)),
                                 {"S1": {(1, 1): ("number", value)}})

    def test_neg_a_range_that_runs_backwards_is_refused(self):  # PK4XLSX1FIX F5
        """Its count was below zero and gave the cells back that the next range then took."""
        if self.absent():
            return
        merge = '<mergeCells count="2"><mergeCell ref="%s"/><mergeCell ref="A5:J9"/></mergeCells>'
        link = '<hyperlinks><hyperlink ref="%s" location="S1!A1"/><hyperlink ref="A5:J9" location="S1!A1"/></hyperlinks>'
        for form in (merge, link):
            for ref in ("D1:A1", "A4:A1", "D1:A4", "A4:D1"):
                with self.subTest(form=form[:12], ref=ref):
                    self.assertEqual(studio_xlsx.read_cells(self.cell_file("", after=form % ref)), Refused("cells_unread"))
        with mock.patch.object(studio_xlsx, "MAX_TOTAL_CELLS", 40):
            for ref, code in (("D1:A100", "cells_unread"), ("A1:D1", "too_large:cells")):
                self.assertEqual(studio_xlsx.read_cells(self.cell_file("", after=merge % ref)), Refused(code))

    def test_neg_empty_cells_are_counted(self):  # PK4XLSX1FIX F7
        if self.absent():
            return
        for cells in ('<c r="A1"/><c r="B1"/><c r="C1" s="1"/>', '<c r="A1"><v>1</v></c><c r="B1"><v/></c><c r="C1"/>'):
            with self.subTest(cells=cells):
                with mock.patch.object(studio_xlsx, "MAX_TOTAL_CELLS", 2):
                    self.assertEqual(studio_xlsx.read_cells(self.cell_file(cells)), Refused("too_large:cells"))
                with mock.patch.object(studio_xlsx, "MAX_TOTAL_CELLS", 3):
                    self.assertIsInstance(studio_xlsx.read_cells(self.cell_file(cells)), dict)

    def test_neg_two_sheets_on_one_part_are_refused(self):  # PK4XLSX1FIX F7
        if self.absent():
            return
        for second in ("worksheets/sheet1.xml", "/xl/worksheets/sheet1.xml", "../xl/worksheets/sheet1.xml"):
            with self.subTest(second=second):
                raw = editable_bytes(book=workbook_part("<calcPr/>", ("S1", "S2")), rels=rels_part(
                    ("worksheet", "worksheets/sheet1.xml"), ("worksheet", second)))
                self.assertIsInstance(studio_xlsx.read_cells(raw), Refused)
                self.assertIsInstance(studio_xlsx.derive_report(raw, [self.TAIL]), Refused)

    def test_a_shared_string_is_decoded_once(self):  # PK4XLSX1FIX F6
        if self.absent():
            return
        cells = "".join('<c r="%s1" t="s"><v>0</v></c>' % column for column in "ABC")
        found = studio_xlsx.read_cells(self.cell_file(cells, strings=("_x0041_" + "b" * 50,)))["S1"]
        self.assertEqual(found[1, 1], ("text", "A" + "b" * 50))
        self.assertIs(found[1, 1][1], found[1, 2][1])
        self.assertIs(found[1, 1][1], found[1, 3][1])

    def test_neg_the_characters_of_all_texts_have_a_cap(self):  # PK4XLSX1FIX F6
        if self.absent():
            return
        shared = '<c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>0</v></c>'  # one text, however often it is shown
        inline = '<c r="A1" t="inlineStr"><is><t>abc</t></is></c><c r="B1" t="str"><v>defg</v></c>'
        for name, raw in (("shared", self.cell_file(shared, strings=("abcdefg",))),
                          ("own", self.cell_file(inline, strings=("",)))):
            with self.subTest(name=name):
                with mock.patch.object(studio_xlsx, "MAX_TOTAL_CHARS", 6):
                    self.assertEqual(studio_xlsx.read_cells(raw), Refused("too_large:chars"))
                with mock.patch.object(studio_xlsx, "MAX_TOTAL_CHARS", 7):
                    self.assertIsInstance(studio_xlsx.read_cells(raw), dict)

    def test_neg_a_built_in_date_format_is_not_its_code(self):  # PK4XLSX1FIX F11
        """Excel shows the built-in formats 14 and 22 in the order of the locale, a custom one as it is spelled."""
        if self.absent():
            return
        for code, builtin in (("mm-dd-yy", 14), ("m/d/yy h:mm", 22)):
            with self.subTest(code=code):
                def fill(wb, ws):
                    ws["A1"] = "=1+1"
                    ws["A1"].number_format = code
                raw = self.made(fill)
                cell = ("formula", "1+1", code, builtin)
                self.assertEqual(studio_xlsx.read_cells(raw), {"S1": {(1, 1): cell}})
                self.assertEqual(studio_xlsx.read_cells(self.cell_file('<c r="A1" s="1"><f>1+1</f></c>', code=code)),
                                 {"S1": {(1, 1): cell[:3]}})
                made = studio_xlsx.derive_xlsx(raw, [self.TAIL])
                self.assertEqual(studio_xlsx.read_cells(made)["S1"][1, 1], cell)


if __name__ == "__main__":
    unittest.main()
