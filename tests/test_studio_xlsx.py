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
import datetime
import importlib
import importlib.util
import io
import math
import os
import pathlib
import struct
import sys
import tempfile
import time
import tracemalloc
import types
import unittest
import zipfile
import zlib
from unittest import mock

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
            module = importlib.reload(studio_xlsx)
            self.assertEqual(module.render_xlsx(book(rows=[[float("inf")]])), Refused("bad_input:cell"))
        self.assertNotIn("openpyxl", vars(module))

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


if __name__ == "__main__":
    unittest.main()
