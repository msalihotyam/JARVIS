"""XLSXVERIFY1: the asked book against the read-back book. Pure values, no file, no library."""

import unittest
from unittest import mock

from jarvis import xlsx_verify
from jarvis.xlsx_verify import MATCH, MISMATCH, Refused, compare_books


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

    def test_equal_formula_text_is_never_match(self):
        same = book(["a"], [1, "=1+1"])
        self.assertEqual(compare_books(same, same), Refused("unverifiable:formula"))
        self.differs(book(["=1+1", "a"]), book(["=1+1", "b"]))  # a real difference wins

    def test_unescaped_text_is_mismatch(self):
        self.differs(book(["_x0041_"]), book(["_x0041_"]))
        self.differs(book(["_x0041_"]), book(["A"]))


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
                                              asked, book([1], [1])), Refused("bad_input:sheet"))
        asked = book([1], [1])
        self.assertEqual(self.during_walk(asked.clear, compare_books, asked, book([1], [1])),
                         Refused("bad_input:sheets"))

    def test_asked_book_changed_during_the_walk_is_never_match(self):
        def in_place(rows):
            rows[0][0] = rows[1][0] = 2

        def new_rows(rows):
            rows[:] = [[2], [2]]

        for edit in (in_place, new_rows):
            asked = book([1], [1])
            self.assertEqual(self.during_walk(lambda: edit(asked["sheets"][0]["rows"]), compare_books,
                                              asked, book([1], [2])), Refused("unverifiable:changed"))

    def test_change_across_cells_or_sheets_is_never_match(self):
        asked = book([1, 1])

        def cells():
            asked["sheets"][0]["rows"][0][:] = [2, 2]

        self.assertEqual(self.during_walk(cells, compare_books, asked, book([1, 2])),
                         Refused("unverifiable:changed"))
        two = {"sheets": book([1], name="A")["sheets"] + book([1], name="B")["sheets"]}
        torn = {"sheets": book([1], name="A")["sheets"] + book([2], name="B")["sheets"]}

        def both():
            for sheet in two["sheets"]:
                sheet["rows"][0][0] = 2

        self.assertEqual(self.during_walk(both, compare_books, two, torn), Refused("unverifiable:changed"))

    def test_read_book_changed_during_the_walk_is_never_match(self):
        read = book([1], [1])
        real = xlsx_verify._snapshot

        def edit():
            read["sheets"][0]["rows"][0][0] = read["sheets"][0]["rows"][1][0] = 2

        def snapshot(value, asked):
            if value is read and edits:
                return self.during_walk(edits.pop(), real, value, asked)
            return real(value, asked)

        edits = [edit]
        with mock.patch.object(xlsx_verify, "_snapshot", snapshot):
            self.assertEqual(compare_books(book([1], [2]), read), Refused("unverifiable:changed"))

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


if __name__ == "__main__":
    unittest.main()
