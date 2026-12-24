"""XLSXVERIFY1: the asked book against the read-back book. Pure values; files are built in memory."""

import datetime
import decimal
import io
import unittest
import zipfile
from unittest import mock

from jarvis import office_zip, xlsx_edit, xlsx_verify
from jarvis.xlsx_verify import MATCH, MISMATCH, Refused, compare_books
from tests import test_xlsx_edit as editor


def book(*rows, name="S"):
    return {"sheets": [{"name": name, "rows": [list(row) for row in rows]}]}


class MismatchTests(unittest.TestCase):
    def differs(self, asked, read):
        self.assertEqual(compare_books(asked, read), MISMATCH)

    def test_changed_cell_is_mismatch(self):
        asked = book(["a", 1], ["b", 2.5])
        self.differs(asked, book(["a", 1], ["b", 2.25]))
        self.differs(asked, book(["a", 2], ["b", 2.5]))
        self.differs(asked, book(["A", 1], ["b", 2.5]))
        self.differs(asked, book(["a", None], ["b", 2.5]))
        self.differs(asked, book(["a", 1, "new"], ["b", 2.5]))
        self.differs(book([None]), book(["new"]))

    def test_missing_row_or_sheet_is_mismatch(self):
        asked = book(["a"], ["b"], ["c"])
        self.differs(asked, book(["a"], ["b"]))
        self.differs(asked, book(["a"], ["c"]))
        self.differs(asked, book(["a"], ["b"], ["c"], ["d"]))
        one, two = book(["a"], name="One")["sheets"], book(["b"], name="Two")["sheets"]
        self.differs({"sheets": one + two}, {"sheets": one})
        self.differs({"sheets": one}, {"sheets": one + two})
        self.differs({"sheets": one + two}, {"sheets": two + one})
        self.differs(book(["a"], name="One"), book(["a"], name="Two"))

    def test_number_read_as_text_is_mismatch(self):
        for value in (1, 2.5, True):
            self.differs(book([value]), book([str(value)]))
            self.differs(book([str(value)]), book([value]))

    def test_bool_is_not_a_number(self):
        self.differs(book([True]), book([1]))
        self.differs(book([0]), book([False]))
        self.differs(book([1.0]), book([True]))

    def test_formula_cell_is_mismatch(self):
        for value in (2, "2", None, "1+1"):
            self.differs(book([value]), book(["=1+1"]))
        self.differs(book(["=1+1"]), book([2]))

    def test_neg_formula_read_as_number_or_bool_is_mismatch(self):
        for mark in ("formula", "text", "stored"):
            for value in (2, 2.5, 0, -1, True, False):  # what the formula showed, not the formula
                with self.subTest(mark=mark, value=value):
                    self.differs(book([(mark, "=1+1")]), book([value]))
                    self.differs(book(["a", (mark, "=1\r\n+1")]), book(["a", value]))

    def test_neg_formula_read_as_another_kind_is_mismatch(self):
        for value in (None, "", "2", "1+1", ("text", "=1+1"), datetime.timedelta(1),
                      datetime.datetime(2023, 3, 15), datetime.datetime(2023, 3, 15, 1).time()):
            for system in (False, True):
                with self.subTest(value=value, date1904=system):
                    self.differs(book([("formula", "=1+1")]), {**book([value]), "date1904": system})

    def test_equal_formula_text_is_never_match(self):
        same = book(["a"], [1, "=1+1"])
        self.assertEqual(compare_books(same, same), Refused("unverifiable:formula"))
        self.differs(book(["=1+1", "a"]), book(["=1+1", "b"]))  # a real difference wins

    def test_neg_first_refusal_is_kept(self):
        formula, date = Refused("unverifiable:formula"), Refused("unverifiable:date")
        leap = datetime.datetime(1900, 2, 28)
        two = {"sheets": book(["=1+1"], name="A")["sheets"] + book([1], name="B")["sheets"]}
        for same in (book(["=1+1", 1]), book(["=1+1"], [1]), two):  # a match after it: cell, row, sheet
            self.assertEqual(compare_books(same, same), formula)
        for asked, read, want in (([59, 1], [leap, 1], date), ([59, "=1"], [leap, "=1"], date),
                                  (["=1", 59], ["=1", leap], formula)):
            self.assertEqual(compare_books(book(asked), {**book(read), "date1904": False}), want)

    def test_unescaped_text_is_mismatch(self):
        self.differs(book(["_x0041_"]), book(["_x0041_"]))
        self.differs(book(["_x0041_"]), book(["A"]))

    def test_unescaped_text_mismatch_reported(self):
        """A text the edit wrote has to come back escaped; one that was kept has to come back as it was."""
        for text in ("a_x000D_\nb", "_x0041_", "=_x0041_"):
            with self.subTest(text=text):
                read = ("text", text) if text.startswith("=") else text
                escaped = text.replace("_x", "_x005F_x")
                self.differs(book([text]), book([read]))
                self.differs(book([("stored", text)]), book([("text", escaped) if text[0] == "=" else escaped]))
                self.differs(book([("stored", text)]), book([text.replace("0", "1")]))
                self.differs(book([("stored", text), 1]), book([read, 2]))
                self.assertEqual(compare_books(book([("stored", text)]), book([read])), MATCH)
        self.differs(book([("stored", "=1")]), book([("formula", "=1")]))
        self.differs(book([("stored", "1")]), book([1]))
        self.assertEqual(compare_books(book([("stored", "a\r\nb")]), book(["a\nb"])), MATCH)

    def test_stored_text_reads_the_same_with_and_without_lxml(self):
        """A kept text -> how openpyxl reads it back after a save with lxml, and without it.

        The exception is CRLF on Windows without lxml: the file gets two line breaks, so it is no match
        (test_neg_crlf_without_lxml_is_mismatch); its second form here is that of the other systems."""
        for text, forms in {"a\rb": ("a\rb", "a\nb"), "a\r\nb": ("a\r\nb", "a\nb"), "\r": ("\r", "\n"),
                            "a\rb\nc": ("a\rb\nc", "a\nb\nc"), "_x0041_": ("_x0041_", "_x0041_"),
                            "_x000D_\r": ("_x000D_\r", "_x000D_\n"), "=a\rb": ("=a\rb", "=a\nb"),
                            "=_x0041_\r": ("=_x0041_\r", "=_x0041_\n")}.items():
            others = (text.replace("\r", ""), text.replace("\r", "\r\r"), text.replace("\r", "\n\n"),
                      text.replace("\r", "_x000D_"), text.replace("_x", "_x005F_x"), text + "\n", text + "c")
            formula = text.startswith("=")
            for form in forms:
                with self.subTest(text=text, form=form):
                    asked = book([("stored", text)])
                    self.assertEqual(compare_books(asked, book([("text", form) if formula else form])), MATCH)
                    self.differs(book([("stored", text), 1]), book([("text", form) if formula else form, 2]))
                    if formula:  # nobody said that it is a text, or it is none
                        self.assertEqual(compare_books(asked, book([form])), Refused("unverifiable:formula"))
                        self.differs(asked, book([("formula", form)]))
            for other in set(others) - {text, *forms}:
                with self.subTest(text=text, other=other):
                    self.differs(book([("stored", text)]), book([("text", other) if formula else other]))
        self.differs(book([("stored", "a\nb")]), book(["a\rb"]))  # no way of storing makes a CR
        self.differs(book([("stored", "a\r\nb")]), book(["a\rb"]))

    def test_neg_crlf_without_lxml_is_mismatch(self):
        """Windows without lxml: the saved file really holds a second line break."""
        for text, form in (("a\r\nb", "a\n\nb"), ("\r\n", "\n\n"), ("a\r\nb\r\n", "a\n\nb\n\n"),
                           ("=a\r\nb", "=a\n\nb")):
            for read in (form, ("text", form), ("formula", form)) if text[0] == "=" else (form,):
                with self.subTest(text=text, read=read):
                    self.differs(book([("stored", text)]), book([read]))
        factories = editor.FACTORIES[1:]  # empty without openpyxl
        if factories:
            editor.ReloadTests.setUp(self)
        for factory in factories:
            wb = factory()
            wb.active.title, wb.active["A1"] = "S", "a\r\nb"
            actual = read_form(editor.ReloadTests.reload(self, wb))
            [[form]] = actual["sheets"][0]["rows"]
            self.assertIn(form, ("a\r\nb", "a\nb", "a\n\nb"))
            want = MISMATCH if form == "a\n\nb" else MATCH
            self.assertEqual(compare_books(book([("stored", "a\r\nb")]), actual), want)

    def test_neg_stored_formula_text_with_another_line_end_is_mismatch(self):
        """Only two formulas are the same with another line end; a text never comes back with a new CR."""
        for end in ("\r", "\r\n"):
            for asked in (("stored", "=a\nb"), ("text", "=a\nb")):
                with self.subTest(asked=asked, end=end):
                    self.differs(book([asked]), book(["=a" + end + "b"]))
        self.differs(book([("stored", "=a\r\nb")]), book(["=a\rb"]))
        self.differs(book([("stored", "=a\rb")]), book(["=a\r\nb"]))
        self.differs(book(["=_x0041_\n"]), book(["=_x005F_x0041_\r"]))  # escaped is a text, and that has no CR
        # a formula still may have the other line end, on either side
        for one, two in (("=a\nb", "=a\rb"), ("=a\r\nb", "=a\nb"), ("=a\rb", "=a\r\nb")):
            for asked in (one, ("formula", one)):
                for read in (two, ("formula", two)):
                    with self.subTest(asked=asked, read=read):
                        self.assertEqual(compare_books(book([asked]), book([read])),
                                         Refused("unverifiable:formula"))

    def test_stored_mark_is_for_the_asked_book_only(self):
        self.assertEqual(compare_books(book(["a"]), book([("stored", "a")])), Refused("bad_input:cell"))

    def test_stored_mark_needs_a_text(self):
        for bad in ("", 1, None, b"a", ("stored", "a")):
            with self.subTest(bad=bad):
                self.assertEqual(compare_books(book([("stored", bad)]), book(["a"])), Refused("bad_input:cell"))

    def test_stored_text_has_the_length_cap(self):
        longest = "a" * xlsx_verify.MAX_STR
        self.assertEqual(compare_books(book([("stored", longest)]), book([longest])), MATCH)
        self.assertEqual(compare_books(book([("stored", longest + "a")]), book([longest])), Refused("bad_input:cell"))


class BadInputTests(unittest.TestCase):
    def refused(self, bad, field):
        good = book(["a"])
        want = Refused("bad_input:" + field)
        self.assertEqual(compare_books(bad, good), want)
        self.assertEqual(compare_books(good, bad), want)
        self.assertEqual(compare_books(bad, bad), want)

    def test_bad_input_is_not_match(self):
        for bad in (None, [], "x", Refused("load_failed"), {}, {"sheets": [], "more": 1}, {1: 2}):
            self.refused(bad, "sheets")

    def test_sheets_must_be_a_non_empty_list(self):
        for sheets in (None, (), "ab", [], {}):
            self.refused({"sheets": sheets}, "sheets")

    def test_odd_key_is_refused_before_it_is_compared(self):
        class Key:
            def __hash__(self):
                return hash("sheets")

            def __eq__(self, other):
                raise RuntimeError("compared")

        self.refused({Key(): []}, "sheets")

        class SheetKey(Key):
            def __hash__(self):
                return hash("name")

        self.refused({"sheets": [{SheetKey(): "S", "rows": []}]}, "sheet")

    def test_sheet_shape(self):
        for sheet in (None, [], {}, {"name": "S"}, {"rows": []}, {"name": "S", "rows": [], "x": 1}):
            self.refused({"sheets": [sheet]}, "sheet")

    def test_sheet_name_and_header_types(self):
        self.refused({"sheets": [{"name": 1, "rows": []}]}, "sheet_name")
        self.refused({"sheets": [{"name": "S", "rows": [], "header": 1}]}, "header")

    def test_rows_and_row_must_be_lists(self):
        for rows in (None, (), "ab", [("a",)], ["a"], [None]):
            self.refused({"sheets": [{"name": "S", "rows": rows}]}, "rows")

    def test_cell_types(self):
        class Text(str):
            pass

        for value in (b"a", [], object(), 1j, Text("a"), float("nan"), float("inf"), -float("inf")):
            self.refused(book([value]), "cell")

    def test_int_cap(self):
        for value in (10**16 + 1, -(10**16) - 1, 10**400):
            self.refused(book([value]), "cell")

    def test_text_cap(self):
        self.refused(book(["a" * 32_768]), "cell")

    def test_sheet_row_and_width_caps(self):
        sheet = {"name": "S", "rows": []}
        self.refused({"sheets": [sheet] * 21}, "sheets")
        self.refused({"sheets": [{"name": "S", "rows": [[]] * 10_001}]}, "rows")
        self.refused(book([None] * 201), "rows")

    def test_total_caps(self):
        full = [None] * 200
        self.refused({"sheets": [{"name": "S", "rows": [full] * 1000 + [[None]]}]}, "too_much")
        self.refused({"sheets": [{"name": "S", "rows": [["a" * 20_000]] * 100 + [["a"]]}]}, "too_much")

    def test_caps_are_inclusive(self):
        rows = {"sheets": [{"name": "S", "rows": [[None] * 200] * 1000}] + [{"name": "T", "rows": []}] * 19}
        self.assertEqual(compare_books(rows, rows), MATCH)
        chars = {"sheets": [{"name": "S", "rows": [["a" * 20_000]] * 100 + [[]] * 9_900}]}
        self.assertEqual(compare_books(chars, chars), MATCH)

    def during_walk(self, change, call, *args):
        """call(*args), with change() run once, right after the first cell is read: what a second
        thread could do there, without a thread or a clock."""
        real, pending = xlsx_verify._cell, [change]

        def cell(value):
            answer = real(value)
            if pending:
                pending.pop()()
            return answer

        with mock.patch.object(xlsx_verify, "_cell", cell):
            answer = call(*args)
        self.assertEqual(pending, [])
        return answer

    def test_key_removed_during_the_walk_never_raises(self):
        for key in ("name", "rows"):
            asked = book([1], [1])
            self.assertEqual(self.during_walk(lambda: asked["sheets"][0].pop(key), compare_books,
                                              asked, book([1], [1])), MATCH)
        asked = book([1], [1])
        self.assertEqual(self.during_walk(asked.clear, compare_books, asked, book([1], [1])), MATCH)

    # The caller does not change a book during the call. These three pin that a list already copied
    # is not read again; a list that is not copied yet may still change (accepted limit).
    def test_asked_book_changed_during_the_walk_is_never_match(self):
        asked = book([1], [1])

        def new_rows():
            asked["sheets"][0]["rows"][:] = [[2], [2]]

        self.assertEqual(self.during_walk(new_rows, compare_books, asked, book([1], [2])), MISMATCH)

    def test_change_across_cells_or_sheets_is_never_match(self):
        asked = book([1, 1])

        def cells():
            asked["sheets"][0]["rows"][0][:] = [2, 2]

        self.assertEqual(self.during_walk(cells, compare_books, asked, book([1, 2])), MISMATCH)
        two = {"sheets": book([1], name="A")["sheets"] + book([1], name="B")["sheets"]}
        torn = {"sheets": book([1], name="A")["sheets"] + book([2], name="B")["sheets"]}

        def sheets():
            two["sheets"][:] = book([2], name="A")["sheets"] + book([2], name="B")["sheets"]

        self.assertEqual(self.during_walk(sheets, compare_books, two, torn), MISMATCH)

    def test_read_book_changed_during_the_walk_is_never_match(self):
        read = book([1], [1])
        real = xlsx_verify._snapshot

        def edit():
            read["sheets"][0]["rows"][:] = [[2], [2]]

        def snapshot(value, asked):
            if value is read:
                return self.during_walk(edit, real, value, asked)
            return real(value, asked)

        with mock.patch.object(xlsx_verify, "_snapshot", snapshot):
            self.assertEqual(compare_books(book([1], [2]), read), MISMATCH)

    def test_snapshot_walks_copies(self):
        def cells(value):
            value["sheets"][0]["rows"][0][1] = 9

        def rows(value):
            value["sheets"][0]["rows"][1] = [9]

        def sheets(value):
            value["sheets"][1] = book([9])["sheets"][0]

        def name(value):
            value["sheets"][0]["name"] = "Other"

        for edit in (cells, rows, sheets, name):
            value = {"sheets": book([1, 1], [1])["sheets"] + book([1], name="T")["sheets"]}
            want = xlsx_verify._snapshot(value, True)
            self.assertEqual(self.during_walk(lambda: edit(value), xlsx_verify._snapshot, value, True), want)
            self.assertNotEqual(xlsx_verify._snapshot(value, True), want)


class MatchTests(unittest.TestCase):
    def same(self, asked, read):
        self.assertEqual(compare_books(asked, read), MATCH)

    def test_same_book_matches_and_header_is_not_compared(self):
        asked = book(["ad", "tutar"], ["çay", 12.5], [None, True])
        asked["sheets"][0]["header"] = True
        self.same(asked, book(["ad", "tutar"], ["çay", 12.5], [None, True]))

    def test_text_32767_escape_roundtrip_matches(self):
        tail = "a" * (32_767 - len("_x005F_x0041_"))
        self.same(book(["_x0041_" + tail]), book(["_x005F_x0041_" + tail]))
        self.same(book(["a" * 32_767]), book(["a" * 32_767]))
        self.same(book(["_x0041_x0042_"]), book(["_x005F_x0041_x005F_x0042_"]))

    def test_escape_past_the_text_cap_is_refused(self):
        asked = book(["_x0041_" + "a" * 32_760])
        self.assertEqual(compare_books(asked, book(["a"])), Refused("bad_input:cell"))

    def test_integral_float_above_2_53_matches(self):
        big = float(2**53 + 2)
        self.same(book([big, -big, 1.0]), book([2**53 + 2, -(2**53) - 2, 1]))
        self.same(book([1e20]), book([1e20]))
        self.assertEqual(compare_books(book([big]), book([2**53 + 4])), MISMATCH)
        self.assertEqual(compare_books(book([big]), book([2**53 + 3])), MISMATCH)

    def test_float_is_compared_at_16_digits(self):
        self.same(book([0.1 + 0.2]), book([0.3]))
        self.assertEqual(compare_books(book([0.3]), book([0.1 + 0.2])), MISMATCH)

    def test_newlines_are_stored_as_lf(self):
        self.same(book(["a\r\nb\rc\nd"]), book(["a\nb\nc\nd"]))

    def test_empty_tail_is_ignored(self):
        self.same(book(["a", "", None], [""], []), book(["a"]))
        self.same(book(["a"]), book(["a", None], [None, None]))
        self.same(book([], ["a"]), book([None], ["a"]))

    def test_inputs_are_not_changed(self):
        asked, read = book(["a\r", ""], [None]), book(["a\n", None])
        self.same(asked, read)
        self.assertEqual((asked, read), (book(["a\r", ""], [None]), book(["a\n", None])))

    def test_answers_are_distinct(self):
        self.assertEqual((xlsx_verify.MATCH, xlsx_verify.MISMATCH), ("match", "mismatch"))


DAY = "yyyy-mm-dd"
STAMP = datetime.datetime
CLOCK = datetime.time
SPAN = datetime.timedelta

# Every kind of value the editor accepts: (value, number format, 1904 date system, what the file
# reads back as). The last column was seen with openpyxl 3.1.5 and is seen again where it is installed.
KINDS = [
    (None, "General", False, None),
    (None, DAY, False, None),
    (True, "General", False, True),
    (False, DAY, False, False),
    (7, "General", False, 7),
    (-(2**53), "0.00", False, -(2**53)),
    (2.5, "General", False, 2.5),
    (3.0, "General", False, 3),
    (0.1 + 0.2, "0%", False, 0.3),
    ("", "General", False, None),
    ("elma", "General", False, "elma"),
    ("elma", DAY, False, "elma"),
    ("a\r\nb", "General", False, "a\nb"),
    ("_x0041_", "General", False, "_x005F_x0041_"),
    ("#N/A", "General", False, "#N/A"),
    ("=", "General", False, ("text", "=")),
    ("=1+1", "General", False, ("text", "=1+1")),
    ("=1+1", DAY, False, ("text", "=1+1")),
    ("=_x0041_\r", "General", False, ("text", "=_x005F_x0041_\n")),
    (45000, DAY, False, STAMP(2023, 3, 15)),
    (45000, DAY, True, STAMP(2027, 3, 16)),
    (45000.25, "yyyy-mm-dd hh:mm:ss", False, STAMP(2023, 3, 15, 6)),
    (45000.123456789, DAY, False, STAMP(2023, 3, 15, 2, 57, 46, 667000)),
    (1, DAY, False, STAMP(1900, 1, 1)),
    (1, DAY, True, STAMP(1904, 1, 2)),
    (62, DAY, False, STAMP(1900, 3, 2)),
    (60, DAY, True, STAMP(1904, 3, 1)),
    (-1.25, DAY, False, STAMP(1899, 12, 28, 18)),
    (-693593, DAY, False, STAMP(1, 1, 1)),
    (2958465, DAY, False, STAMP(9999, 12, 31)),
    (2957003, DAY, True, STAMP(9999, 12, 31)),
    (0, DAY, False, CLOCK(0, 0)),
    (0.5, "hh:mm", False, CLOCK(12, 0)),
    (0.5, "hh:mm", True, CLOCK(12, 0)),
    (1 / 3, "hh:mm", False, CLOCK(8, 0)),
    (1.5, "[h]:mm:ss", False, SPAN(days=1, hours=12)),
    (1.123456789, "[h]:mm:ss", True, SPAN(days=1, seconds=10666, microseconds=667000)),
]

# In the 1900 system the library reads each of these as 1900-03-01 00:00.
MIDNIGHT_OF_1_MARCH = (59.9999999999, 60.9999999999, 61, 61.0)


def dated(value, date1904=False):
    return {**book([value]), "date1904": date1904}


def read_form(wb):
    """The read-back book: the values of the file, "=" texts marked, the date system named."""
    sheets = []
    for ws in wb.worksheets:
        rows = [[("text", cell.value) if cell.data_type == "s" and cell.value.startswith("=") else cell.value
                 for cell in row] for row in ws.iter_rows()]
        sheets.append({"name": ws.title, "rows": rows})
    return {"sheets": sheets, "date1904": wb.epoch.year == 1904}


SPREADSHEET = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
MAIN_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"
TYPES, RELS, PART = "[Content_Types].xml", "_rels/.rels", "xl/workbook.xml"
SHEETS = '<sheets><sheet name="S" sheetId="1"/></sheets>'


def workbook_xml(inside=SHEETS, uri=SPREADSHEET):
    return f'<?xml version="1.0" encoding="UTF-8"?><workbook xmlns="{uri}">{inside}</workbook>'


BOOK_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"
BY_EXTENSION = f'<Default Extension="xml" ContentType="{BOOK_TYPE}"/>'


def types_xml(*parts, kind=BOOK_TYPE, more=""):
    rows = "".join(f'<Override PartName="/{part}" ContentType="{kind}"/>' for part in parts) + more
    return ('<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            f'<Default Extension="rels" ContentType="application/xml"/>{rows}</Types>')


def rels_xml(*targets):
    rows = "".join(f'<Relationship Id="r{at}" Type="{MAIN_REL}" Target="{target}"/>'
                   for at, target in enumerate(targets))
    return f'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">{rows}</Relationships>'


def file_of(workbook, **changed):
    """The bytes of an .xlsx with these three parts; types=, rels= or more={name: text} change them."""
    parts = {TYPES: changed.get("types", types_xml(PART)), RELS: changed.get("rels", rels_xml(PART)),
             PART: workbook, **changed.get("more", {})}
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        for name, text in parts.items():
            if text is not None:
                archive.writestr(name, text)
    return data.getvalue()


def system_of(inside):
    return xlsx_verify.read_date1904(file_of(workbook_xml(inside + SHEETS)))


# formula -> how openpyxl reads it back after a save: written with lxml, written without it
LIBRARY_FORMS = {
    '="a\rb"': ('="a\rb"', '="a\nb"'),
    '="a\r\nb"': ('="a\r\nb"', '="a\nb"'),
    '="_x0041_"': ('="_x0041_"', '="_x0041_"'),
    '="_x0041_\r"': ('="_x0041_\r"', '="_x0041_\n"'),
}


class EditorKindsTests(unittest.TestCase):
    """XLSXRULE1: what the editor may write, the verifier can prove."""

    def edited(self, factory, value, number_format="General", date1904=False):
        wb = factory()
        wb.worksheets[0].title = "S"
        wb.worksheets[0].cell(row=1, column=1).number_format = number_format
        if date1904:
            wb.epoch = STAMP(1904, 1, 1)
        return wb, xlsx_edit.apply_steps(wb, [editor.put("A1", value, "S")])

    def test_every_kind_the_editor_accepts_is_verifiable(self):
        for value, number_format, date1904, read in KINDS:
            with self.subTest(value=value, number_format=number_format, date1904=date1904):
                _, answer = self.edited(editor.FakeWorkbook, value, number_format, date1904)
                self.assertIsInstance(answer, xlsx_edit.Edited)
                self.assertEqual(compare_books(book([value]), dated(read, date1904)), MATCH)
                self.assertEqual(compare_books(book([value]), dated("other", date1904)), MISMATCH)

    def test_read_back_forms_are_those_of_the_library(self):
        factories = editor.FACTORIES[1:]  # empty without openpyxl; the recorded forms are still used above
        if factories:
            editor.ReloadTests.setUp(self)
        for factory in factories:
            for value, number_format, date1904, read in KINDS:
                with self.subTest(value=value, number_format=number_format, date1904=date1904):
                    wb, _ = self.edited(factory, value, number_format, date1904)
                    actual = read_form(editor.ReloadTests.reload(self, wb))
                    cell = (actual["sheets"][0]["rows"] or [[None]])[0][0]
                    self.assertEqual((type(cell), cell), (type(read), read))
                    self.assertEqual(compare_books(book([value]), actual), MATCH)
            wb = factory()
            wb.active.title, wb.active["A1"] = "S", "=1+1"
            actual = read_form(editor.ReloadTests.reload(self, wb))
            self.assertEqual(compare_books(book(["=1+1"]), actual), Refused("unverifiable:formula"))
            for number in (59, 60, *MIDNIGHT_OF_1_MARCH):
                with self.subTest(number=number):
                    wb, _ = self.edited(factory, number, DAY)
                    actual = read_form(editor.ReloadTests.reload(self, wb))
                    self.assertEqual(compare_books(book([number]), actual), Refused("unverifiable:date"))

    def test_kept_text_of_a_real_file_is_verified(self):
        factories = editor.FACTORIES[1:]  # empty without openpyxl
        if factories:
            editor.ReloadTests.setUp(self)
        for factory in factories:
            wb = factory()
            wb.active.title, wb.active["A1"] = "S", "a_x000D_\nb"
            before = editor.ReloadTests.reload(self, wb)
            kept = before.active["A1"].value
            self.assertIsInstance(xlsx_edit.apply_steps(before, [editor.put("B1", "new", "S")]), xlsx_edit.Edited)
            actual = read_form(editor.ReloadTests.reload(self, before))
            self.assertEqual(compare_books(book([("stored", kept), "new"]), actual), MATCH)
            self.assertEqual(compare_books(book([kept, "new"]), actual), MISMATCH)
            self.assertEqual(compare_books(book([("stored", kept), "old"]), actual), MISMATCH)

    def test_a_new_kind_in_one_module_has_to_be_in_the_table(self):
        """One value of every type that could become a kind; each module accepts those of the table only."""
        pool = [None, True, 1, 1.5, "a", ("text", "=1"), STAMP(2023, 3, 15), CLOCK(8), SPAN(days=1),
                datetime.date(2023, 3, 15), decimal.Decimal(1), 1j, b"a", bytearray(b"a"), [1], {"a": 1},
                {1}, frozenset({1}), range(2), object(), Ellipsis]
        written, read = {type(row[0]) for row in KINDS}, {type(row[3]) for row in KINDS}
        self.assertLessEqual(written | read, {type(value) for value in pool})
        for value in pool:
            with self.subTest(value=value):
                _, answer = self.edited(editor.FakeWorkbook, value)
                self.assertEqual(isinstance(answer, xlsx_edit.Edited), type(value) in written)
                refused = compare_books(book([value]), dated(value)) == Refused("bad_input:cell")
                self.assertEqual(not refused, type(value) in written | read)

    def test_number_in_a_date_cell_matches(self):
        self.assertEqual(compare_books(book([45000]), dated(STAMP(2023, 3, 15))), MATCH)
        self.assertEqual(compare_books(book([45000]), dated(STAMP(2027, 3, 16), True)), MATCH)
        self.assertEqual(compare_books(book([58, 59.0 - 1]), {**book([STAMP(1900, 2, 27)] * 2), "date1904": False}),
                         MATCH)
        almost = 1 - 1e-12  # rounds up to a whole day: the library answers a date, not a time
        self.assertEqual(compare_books(book([almost]), dated(STAMP(1900, 1, 1))), MATCH)

    def test_kept_date_matches_itself_only(self):
        for value in (STAMP(2023, 3, 15), CLOCK(8), SPAN(days=2)):
            self.assertEqual(compare_books(dated(value), dated(value)), MATCH)
        self.assertEqual(compare_books(dated(CLOCK(8)), dated(CLOCK(9))), MISMATCH)
        self.assertEqual(compare_books(dated(STAMP(2023, 3, 15)), dated(45000)), MISMATCH)

    def test_neg_wrong_date_does_not_match(self):
        right = STAMP(2023, 3, 15)
        for wrong in (right + SPAN(days=1), right - SPAN(days=1), right + SPAN(milliseconds=1),
                      right + SPAN(microseconds=1), STAMP(2027, 3, 16), CLOCK(0), SPAN(days=45001)):
            self.assertEqual(compare_books(book([45000]), dated(wrong)), MISMATCH, wrong)
        self.assertEqual(compare_books(book([45000]), dated(right, True)), MISMATCH)
        self.assertEqual(compare_books(book([0.5]), dated(CLOCK(12, 0, 0, 1000))), MISMATCH)
        self.assertEqual(compare_books(book([1]), dated(CLOCK(0))), MISMATCH)
        for value in (None, "2023-03-15", True, 2**53, 1e300):
            for read in (right, CLOCK(0), SPAN(days=1)):
                self.assertEqual(compare_books(book([value]), dated(read)), MISMATCH, value)

    def test_neg_date_without_date_system_is_unverifiable(self):
        want = Refused("unverifiable:date_system")
        self.assertEqual(compare_books(book([45000]), book([STAMP(2023, 3, 15)])), want)
        self.assertEqual(compare_books(book([45000]), book([STAMP(2027, 3, 16)])), want)
        self.assertEqual(compare_books(book([45000]), book([STAMP(2023, 3, 16)])), MISMATCH)
        self.assertEqual(compare_books(book([0.5, 1.5]), book([CLOCK(12), SPAN(days=1.5)])), MATCH)

    def test_neg_dates_that_no_single_system_explains_are_mismatch(self):
        old, new, want = STAMP(2023, 3, 15), STAMP(2027, 3, 16), Refused("unverifiable:date_system")
        self.assertEqual(compare_books(book([45000, 45000]), book([old, new])), MISMATCH)
        self.assertEqual(compare_books(book([45000], [None, 1, 45000]), book([new], [None, 1, old])), MISMATCH)
        sheets = [{"sheets": book([a], name="A")["sheets"] + book([b], name="B")["sheets"]}
                  for a, b in ((45000, 45000), (old, new), (old, old))]
        self.assertEqual(compare_books(sheets[0], sheets[1]), MISMATCH)
        self.assertEqual(compare_books(sheets[0], sheets[2]), want)
        # a time, a duration and a kept date fit both systems and rule out neither
        for read in (old, new):
            self.assertEqual(compare_books(book([0.5, 1.5, old, 45000]),
                                           book([CLOCK(12), SPAN(days=1.5), old, read])), want)

    def test_neg_one_system_left_is_not_proof(self):
        """The file may hold 43538 in the 1904 system: the same date, not the asked number."""
        self.assertEqual(xlsx_verify._as_date(45000, False), xlsx_verify._as_date(43538, True))
        self.assertEqual(compare_books(book([45000] * 2), book([STAMP(2023, 3, 15)] * 2)),
                         Refused("unverifiable:date_system"))

    def test_real_date_system_mismatch_refused(self):
        """A date that only the other date system explains is never a match."""
        old, new = STAMP(2023, 3, 15), STAMP(2027, 3, 16)  # 45000 in the 1900 and in the 1904 system
        for read, system in ((old, False), (new, True)):
            with self.subTest(system=system):
                self.assertEqual(compare_books(book([45000]), dated(read, system)), MATCH)
                self.assertEqual(compare_books(book([45000]), dated(read, not system)), MISMATCH)
                self.assertEqual(compare_books(dated(45000, system), dated(read, system)), MATCH)
                self.assertEqual(compare_books(dated(45000, not system), dated(read, system)), MISMATCH)
                self.assertEqual(compare_books(dated(read, not system), dated(read, system)), MISMATCH)

    def test_neg_duration_too_large_for_the_library_is_unverifiable(self):
        want, read = Refused("unverifiable:duration_size"), SPAN(days=200_000, seconds=16)
        for asked in (200000.0001851852, 200000.0001736111, read, 1):
            self.assertEqual(compare_books(book([asked]), dated(read)), want, asked)
        for asked in (200000, -200000, read):
            self.assertEqual(compare_books(book([asked]), dated(SPAN(days=1))), want, asked)
        self.assertEqual(compare_books(book([-200000]), dated(SPAN(days=-200_000))), want)
        for asked in ("200000", True, None, STAMP(2023, 3, 15), 1e300):
            self.assertEqual(compare_books(book([asked]), dated(read)), MISMATCH, asked)
        self.assertEqual(compare_books(book([200000, 1]), {**book([read, 2]), "date1904": False}), MISMATCH)
        for sign in (1, -1):  # the bound itself is still exact
            edge, tick = SPAN(microseconds=sign * 2**53), SPAN(microseconds=sign)
            self.assertEqual(compare_books(book([edge]), dated(edge)), MATCH)
            self.assertEqual(compare_books(book([edge]), dated(edge - tick)), MISMATCH)
            self.assertEqual(compare_books(book([edge + tick]), dated(edge + tick)), want)
        self.assertEqual(compare_books(book([104249]), dated(SPAN(days=104_249))), MATCH)

    def test_forms_of_the_library_behind_the_large_duration_and_the_formula(self):
        factories = editor.FACTORIES[1:]
        if factories:
            editor.ReloadTests.setUp(self)
        for factory in factories:
            for number in (200000.0001851852, 200000.0001736111):
                wb, _ = self.edited(factory, number, "[h]:mm:ss")
                actual = read_form(editor.ReloadTests.reload(self, wb))
                self.assertEqual(actual["sheets"][0]["rows"], [[SPAN(days=200_000, seconds=16)]])
                self.assertEqual(compare_books(book([number]), actual), Refused("unverifiable:duration_size"))
            for text, forms in LIBRARY_FORMS.items():
                wb = factory()
                wb.active.title, wb.active["A1"] = "S", text
                actual = read_form(editor.ReloadTests.reload(self, wb))
                [[form]] = actual["sheets"][0]["rows"]
                want = Refused("unverifiable:formula")
                if "\r\n" in text and form == '="a\n\nb"':
                    want = MISMATCH  # without lxml, on Windows, the file really gets a second line break
                else:
                    self.assertIn(form, forms)  # the forms built by hand are the real ones
                for asked in (("formula", text), text):
                    self.assertEqual(compare_books(book([asked]), actual), want, asked)

    def test_formula_answer_is_the_same_with_and_without_lxml(self):
        for text, forms in LIBRARY_FORMS.items():
            for form in forms:
                for read in (form, ("formula", form)):
                    for asked in (("formula", text), text):
                        with self.subTest(asked=asked, read=read):
                            self.assertEqual(compare_books(book([asked]), book([read])),
                                             Refused("unverifiable:formula"))

    def test_neg_other_formula_is_mismatch_in_both_library_forms(self):
        for text, others in (('="a\rb"', ('="ab"', '="a b"', '="a\r\rb"', '="a\n\nb"', '="a\rc"', '="a_x000D_b"')),
                             ('="a\r\nb"', ('="a\n\nb"', '="ab"')),
                             ('="_x0041_"', ('="_x0042_"', '="A"', '="_x0041_\r"', '="_X0041_"'))):
            for other in others:
                for read in (other, ("formula", other)):
                    for asked in (("formula", text), text):
                        with self.subTest(asked=asked, read=read):
                            self.assertEqual(compare_books(book([asked]), book([read])), MISMATCH)

    def test_neg_escaped_mark_in_a_formula_is_another_formula(self):
        """Only a text is escaped: read back as a formula, "_x005F_x0041_" is not the asked "_x0041_"."""
        text, escaped = '="_x0041_"', '="_x005F_x0041_"'
        for asked in (("formula", text), text):
            self.assertEqual(compare_books(book([asked]), book([("formula", escaped)])), MISMATCH, asked)
        self.assertEqual(compare_books(book([("formula", text)]), book([escaped])), MISMATCH)
        # as a text it is what was asked for, and without a mark nobody knows
        self.assertEqual(compare_books(book([text]), book([("text", escaped)])), MATCH)
        self.assertEqual(compare_books(book([text]), book([escaped])), Refused("unverifiable:formula"))
        # an asked text is never excused as a formula
        for read in (text, ("text", text), ("formula", text)):
            self.assertEqual(compare_books(book([("text", text)]), book([read])), MISMATCH, read)
        self.assertEqual(compare_books(book([text]), book([("text", text)])), MISMATCH)

    def test_neg_marked_formula_is_not_escaped(self):
        want, text = Refused("unverifiable:formula"), '="_x0041_"'
        for same in (text, '="a\rb"', '="a\r\nb"'):
            self.assertEqual(compare_books(book([("formula", same)]), book([("formula", same)])), want)
        self.assertEqual(compare_books(book([("formula", '="a\rb"')]), book([("formula", '="a\nb"')])), want)
        for other in ('="_x005F_x0041_"', '="_x0042_"', '="A"'):
            self.assertEqual(compare_books(book([("formula", text)]), book([("formula", other)])), MISMATCH)
        self.assertEqual(compare_books(book([("text", text)]), book([("text", text)])), MISMATCH)

    def test_neg_changed_date_system_is_mismatch(self):
        self.assertEqual(compare_books(dated(1, False), dated(1, True)), MISMATCH)
        self.assertEqual(compare_books(dated(1, True), dated(1, True)), MATCH)

    def test_neg_day_59_and_day_60_are_unverifiable(self):
        want = Refused("unverifiable:date")
        for number, read in ((59, STAMP(1900, 2, 28)), (60, STAMP(1900, 2, 28)), (60.5, STAMP(1900, 2, 28, 12))):
            self.assertEqual(compare_books(book([number]), dated(read)), want)
        self.assertEqual(compare_books(book([60, 1]), {**book([STAMP(1900, 2, 28), 2]), "date1904": False}), MISMATCH)

    def test_neg_midnight_of_1_march_1900_is_unverifiable(self):
        midnight, tick = STAMP(1900, 3, 1), SPAN(milliseconds=1)
        for asked in (*MIDNIGHT_OF_1_MARCH, midnight):
            self.assertEqual(compare_books(book([asked]), dated(midnight)), Refused("unverifiable:date"), asked)
        for asked in (59, 60, 62):
            self.assertEqual(compare_books(book([asked]), dated(midnight)), MISMATCH, asked)
        # one millisecond later only one number is left
        self.assertEqual(compare_books(book([61 + 1 / 86_400_000]), dated(midnight + tick)), MATCH)
        self.assertEqual(compare_books(book([60 + 1 / 86_400_000]), dated(midnight + tick)), MISMATCH)

    def test_1900_leap_gap_is_not_in_the_1904_system(self):
        self.assertEqual(compare_books(book([-1401]), dated(STAMP(1900, 3, 1), True)), MATCH)
        self.assertEqual(compare_books(book([-1402]), dated(STAMP(1900, 2, 28), True)), MATCH)
        self.assertEqual(compare_books(book([-1401]), dated(STAMP(1900, 2, 28), True)), MISMATCH)

    def test_text_with_equals_sign_matches(self):
        for asked in ("=1+1", ("text", "=1+1")):
            self.assertEqual(compare_books(book([asked]), book([("text", "=1+1")])), MATCH)
            self.assertEqual(compare_books(book([asked]), book([("text", "=1+2")])), MISMATCH)
        self.assertEqual(compare_books(book([("text", "=a\r")]), book([("text", "=a\n")])), MATCH)

    def test_neg_text_cell_keeps_its_cr(self):
        """A read cell marked "text" is compared as it was read: its CR is not an asked LF."""
        for read in ("=a\rb", "=a\r\nb"):
            for asked in ("=a\nb", ("text", "=a\nb"), ("stored", "=a\nb")):
                with self.subTest(asked=asked, read=read):
                    self.assertEqual(compare_books(book([asked]), book([("text", read)])), MISMATCH)

    def test_neg_real_formula_is_still_unverifiable(self):
        want = Refused("unverifiable:formula")
        for read in ("=1+1", ("formula", "=1+1")):
            for asked in ("=1+1", ("formula", "=1+1")):
                self.assertEqual(compare_books(book([asked]), book([read])), want)
        self.assertEqual(compare_books(book([("text", "=1+1")]), book(["=1+1"])), want)
        both = book([("text", "=1"), "=2"])  # a marked text does not vouch for its neighbour
        self.assertEqual(compare_books(book(["=1", "=2"]), both), want)

    def test_neg_formula_and_text_are_not_the_same(self):
        self.assertEqual(compare_books(book([("formula", "=1")]), book([("text", "=1")])), MISMATCH)
        self.assertEqual(compare_books(book([("text", "=1")]), book([("formula", "=1")])), MISMATCH)

    def test_neg_bad_marks_and_dates_are_refused(self):
        class Text(str):
            pass

        utc = datetime.timezone.utc
        for value in (("text", "a"), ("text", ""), ("other", "=1"), ("text", 1), (1, "=1"), ("text", Text("=1")),
                      ("text", "=1", "x"), ("text",), (), ("text", "=" + "a" * 32_767),
                      STAMP(2023, 3, 15, tzinfo=utc), CLOCK(8, tzinfo=utc)):
            for asked, read in ((value, "a"), ("a", value)):
                self.assertEqual(compare_books(book([asked]), book([read])), Refused("bad_input:cell"))
        for system in (None, 1904, "1904"):
            self.assertEqual(compare_books(book([1]), dated(1, system)), Refused("bad_input:date1904"))
        self.assertEqual(compare_books(book([1]), {**book([1]), "more": 1}), Refused("bad_input:sheets"))
        self.assertEqual(compare_books(book([1]), {"date1904": True}), Refused("bad_input:sheets"))

    def test_marked_text_counts_for_the_total_cap(self):
        full = book(*[[("text", "=" + "a" * 19_999)]] * 100)
        self.assertEqual(compare_books(full, full), MATCH)
        full["sheets"][0]["rows"].append([("text", "=")])
        self.assertEqual(compare_books(full, full), Refused("bad_input:too_much"))

    def test_missing_date1904_means_1900(self):
        for inside in ("", "<workbookPr/>", '<workbookPr date1904="0"/>', '<workbookPr date1904="false"/>',
                       '<workbookPr defaultThemeVersion="124226"/>'):
            with self.subTest(inside=inside):
                system = system_of(inside)
                self.assertIs(system, False)
                self.assertEqual(compare_books(book([45000]), dated(STAMP(2023, 3, 15), system)), MATCH)
                self.assertEqual(compare_books(book([45000]), dated(STAMP(2027, 3, 16), system)), MISMATCH)

    def test_neg_1904_book_against_1900_book_is_a_mismatch(self):
        for word in ("1", "true"):
            system = system_of(f'<workbookPr date1904="{word}"/>')
            self.assertIs(system, True)
            self.assertEqual(compare_books(book([45000]), dated(STAMP(2027, 3, 16), system)), MATCH)
            self.assertEqual(compare_books(book([45000]), dated(STAMP(2023, 3, 15), system)), MISMATCH)
            same = STAMP(2023, 3, 15)
            self.assertEqual(compare_books(dated(same, system_of("")), dated(same, system)), MISMATCH)

    def test_neg_unreadable_workbook_part_stays_refused(self):
        whole, other = workbook_xml(), "xl/other.xml"
        good = file_of(whole)
        self.assertIs(xlsx_verify.read_date1904(good), False)
        flipped = bytearray(good)
        flipped[good.index(b"sheetId")] ^= 1  # still well-formed: only the check sum tells
        files = {
            "part missing": file_of(None), "types missing": file_of(whole, types=None),
            "relationships missing": file_of(whole, rels=None), "empty part": file_of(""),
            "part cut": file_of(whole[:-5]), "second root": file_of(whole + "<a/>"),
            "part damaged": bytes(flipped), "file cut": good[:-30], "no file": b"", "no zip": b"a" * 99,
            "a DTD": file_of(whole.replace("<workbook", "<!DOCTYPE workbook><workbook", 1)),
            "other name in the relationship": file_of(whole, rels=rels_xml(other)),
            "other part in the types": file_of(whole, types=types_xml(other), more={other: whole}),
            "two parts in the types": file_of(whole, types=types_xml(PART, other), more={other: whole}),
            "two relationships": file_of(whole, rels=rels_xml(PART, PART)),
            "no relationship": file_of(whole, rels=rels_xml()),
            "neither names it": file_of(whole, rels=rels_xml(), types=types_xml()),
            "another type": file_of(whole, types=types_xml(PART, kind="application/xml")),
            # the library would take the template, whatever the relationship says
            "a template beside it": file_of(whole, more={other: whole}, types=types_xml(PART, more=(
                f'<Override PartName="/{other}" ContentType="{BOOK_TYPE.replace("sheet.main", "template.main")}"/>'))),
            "type by extension, other name": file_of(
                None, rels=rels_xml(other), types=types_xml(more=BY_EXTENSION), more={other: whole}),
            "type by extension, part of another type": file_of(
                whole, types=types_xml(PART, kind="application/xml", more=BY_EXTENSION)),
            "another root": file_of(whole.replace("workbook", "worksheet")),
            "another namespace": file_of(workbook_xml(uri="http://purl.oclc.org/ooxml/spreadsheetml/main")),
        }
        for name, data in files.items():
            with self.subTest(name=name):
                self.assertEqual(xlsx_verify.read_date1904(data), Refused("unverifiable:date_system"))
        for data in (None, "a", bytearray(good), io.BytesIO(good)):
            self.assertEqual(xlsx_verify.read_date1904(data), Refused("bad_input:file"))
        with mock.patch.object(office_zip, "MAX_INPUT", len(good) - 1):
            self.assertEqual(xlsx_verify.read_date1904(good), Refused("bad_input:file"))

    def test_neg_doubtful_date1904_stays_refused(self):
        for inside in ('<workbookPr date1904="0" date1904="0"/>', '<workbookPr date1904="0"/>' * 2,
                       "<workbookPr/>" * 2, '<workbookPr/><workbookPr date1904="1"/>',
                       *(f'<workbookPr date1904="{word}"/>' for word in ("", "on", "2", "True", " 1 ", "t", "-0")),
                       '<workbookPr Date1904="1"/>', '<workbookPr xmlns:x="u" x:date1904="1"/>',
                       '<workbookPr xmlns:x="u" date1904="0" x:date1904="1"/>',
                       '<workbookPr xmlns="" date1904="1"/>', '<workbookPr xmlns=""/>', '<workbookPr xmlns="u"/>',
                       '<x:any xmlns:x="u"><workbookPr/></x:any>', '<calcPr date1904="1"/>',
                       "<workbookPr><date1904>1</date1904></workbookPr>", "<workbookPr><Date1904/></workbookPr>",
                       '<workbookPr date1904="0"><date1904>1</date1904></workbookPr>',
                       '<workbookPr date1904="1"><date1904>0</date1904></workbookPr>',
                       '<workbookPr><date1904 xmlns="">1</date1904></workbookPr>',
                       '<workbookPr><p:date1904 xmlns:p="u">1</p:date1904></workbookPr>'):
            with self.subTest(inside=inside):
                self.assertEqual(system_of(inside), Refused("unverifiable:date_system"))

    def test_neg_override_named_xml_stays_refused(self):
        """A row for a part is not a row for an extension, and it names a member as the zip spells it."""
        sheet, template = BOOK_TYPE, BOOK_TYPE.replace("sheet.main", "template.main")
        other = workbook_xml('<workbookPr date1904="1"/>')

        def row(name, kind=sheet):
            return f'<Override PartName="{name}" ContentType="{kind}"/>'

        def default(extension, kind=sheet):
            return f'<Default Extension="{extension}" ContentType="{kind}"/>'

        plain = "application/xml"
        self.assertIs(system_of(""), False)
        for more, members in (
                (row(".xml", template), {"xml": other}), (row(".xml"), {"xml": other}), (row(".xml", plain), {}),
                (row(".xml", template), {".xml": other}), (row("xml", plain), {"xml": other}),
                (row("/xl/gone.xml", plain), {}), (row("/", plain), {}), (row("", plain), {}),
                (row("//" + PART, plain), {}), (row("/./" + PART, plain), {}), (row("/XL/other.xml", plain), {}),
                (row("\\xl/other.xml", plain), {}), (row(" xl/other.xml", plain), {}),
                (row("/xl/other.xml", plain) * 2, {}), (row("/xl/other.xml", " "), {}),
                (row("/xl/other.xml", template), {}),
                (row("/xl/other.xml", "application/vnd.ms-office.vbaProject"), {}),
                (default("bin", plain) + default("BIN", plain), {}), (default("bin", " "), {}),
                (default("bin"), {}), (default(".xml"), {}), (default("/" + PART), {})):
            with self.subTest(more=more, members=[*members]):
                data = file_of(workbook_xml(), types=types_xml(PART, more=more),
                               more={"xl/other.xml": other, **members})
                self.assertEqual(xlsx_verify.read_date1904(data), Refused("unverifiable:date_system"))
        for name in ("/XL/WORKBOOK.XML", "/xl/Workbook.xml", PART, ".xml"):
            for target in (PART, name):
                with self.subTest(name=name, target=target):
                    data = file_of(workbook_xml(), types=types_xml(more=row(name)), rels=rels_xml(target))
                    self.assertEqual(xlsx_verify.read_date1904(data), Refused("unverifiable:date_system"))
        dotted = file_of(workbook_xml(), rels=rels_xml("./" + PART))  # a named limit
        self.assertEqual(xlsx_verify.read_date1904(dotted), Refused("unverifiable:date_system"))
        fine = types_xml(PART, more=row("/xl/other.xml", plain) + default("bin", plain))
        data = file_of(workbook_xml(), types=fine, more={"xl/other.xml": other})
        self.assertIs(xlsx_verify.read_date1904(data), False)

    def test_neg_long_namespace_stays_refused(self):
        def names(size, text):
            return text.replace("LONG", "u" * size)

        forms = ('<a xmlns="LONG"/>', '<a xmlns:p="LONG"/>', '<a><b><p:c xmlns:p="LONG"/></b></a>',
                 '<a xmlns:p="LONG" p:b="1"/>', '<a xmlns:p="LONG" xmlns="v"/>')
        for form in forms:
            with self.subTest(form=form):
                self.assertIs(system_of(names(1000, form)), False)
                with mock.patch.object(xlsx_verify, "_date1904", side_effect=AssertionError) as second:
                    self.assertEqual(system_of(names(1001, form)), Refused("unverifiable:date_system"))
                second.assert_not_called()
        # the root, "a", the two of SHEETS and 6 more names, each of up to 100 characters; the main namespace is shorter
        for inside in ('<a xmlns:p="LONG">' + "<p:b/>" * 6 + "</a>", "<b/>" * 6 + '<a xmlns:p="LONG"/>',
                       '<a xmlns:p="LONG" ' + " ".join(f'p:b{i}="1"' for i in range(6)) + "/>"):
            with self.subTest(inside=inside):
                with mock.patch.object(xlsx_verify, "MAX_EXPANDED", 1000):
                    self.assertIs(system_of(names(100, inside)), False)
                with mock.patch.object(xlsx_verify, "MAX_EXPANDED", 999):
                    self.assertEqual(system_of(names(100, inside)), Refused("unverifiable:date_system"))
        self.assertEqual((xlsx_verify.MAX_NAMESPACE, xlsx_verify.MAX_EXPANDED), (1000, 20_000_000))
        expat = xlsx_verify.expat
        with mock.patch.object(expat, "ParserCreate", wraps=expat.ParserCreate) as create:
            self.assertIs(system_of(""), False)
        self.assertIsNone(create.call_args.kwargs.get("intern", "a table of every name"))

    def test_forms_of_other_programs_are_read(self):
        """A prefixed root, as the Open XML SDK writes it, and the namesake that Excel puts in its extension list."""
        for word, want in ((' date1904="1"', True), ("", False)):
            text = f'<x:workbook xmlns:x="{SPREADSHEET}"><x:workbookPr{word}/></x:workbook>'
            self.assertIs(xlsx_verify.read_date1904(file_of(text)), want)
            self.assertIs(xlsx_verify.read_date1904(file_of(text.encode("utf-16"))), want)
            self.assertIs(xlsx_verify.read_date1904(file_of(text, types=types_xml(more=BY_EXTENSION))), want)
            self.assertIs(system_of(f'<workbookPr{word}/><extLst><ext uri="a" xmlns:x15="u">'
                                    '<x15:workbookPr chartTrackingRefBase="1"/></ext></extLst>'), want)
        self.assertIs(xlsx_verify.read_date1904(file_of(workbook_xml(), rels=rels_xml("/" + PART))), False)

    def test_date_system_of_a_file_of_the_library(self):
        factories = editor.FACTORIES[1:]  # empty without openpyxl
        if factories:
            editor.ReloadTests.setUp(self)
        for factory in factories:
            for date1904, stamp in ((False, STAMP(2023, 3, 15)), (True, STAMP(2027, 3, 16))):
                wb, _ = self.edited(factory, 45000, DAY, date1904)
                data = io.BytesIO()
                wb.save(data)
                self.assertIs(xlsx_verify.read_date1904(data.getvalue()), date1904)
                read = read_form(editor.ReloadTests.reload(self, wb))
                self.assertEqual(read["sheets"][0]["rows"], [[stamp]])
                read["date1904"] = xlsx_verify.read_date1904(data.getvalue())
                self.assertEqual(compare_books(book([45000]), read), MATCH)


if __name__ == "__main__":
    unittest.main()
