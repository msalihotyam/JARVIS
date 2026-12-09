"""XLSXOUT1: Excel producer from structured tables, no formulas.

Runs without the studio extra: the refusal path and validation use a patched find_spec, the
code after the lazy import uses a fake openpyxl module. The real round-trip tests take an
in-body branch when openpyxl is not installed and assert the exact studio-missing refusal for the
same input (no skip decorator, no vacuous pass).
"""

import ast
import builtins
import contextlib
import datetime
import importlib
import importlib.util
import io
import math
import os
import pathlib
import sys
import tempfile
import types
import unittest
import zipfile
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


def fake_library(workbook=FakeWorkbook, register=None):
    fake = types.ModuleType("openpyxl")
    fake.Workbook = workbook
    styles = types.ModuleType("openpyxl.styles")
    styles.Font = Font
    modules = {"openpyxl": fake, "openpyxl.styles": styles}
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


if __name__ == "__main__":
    unittest.main()
