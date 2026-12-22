"""TABLEXLSX1: a window table becomes .xlsx bytes, text only, readable widths."""

from __future__ import annotations

import re
import unittest
import xml.etree.ElementTree as ET

from jarvis import studio_xlsx, table_xlsx
from jarvis.table_xlsx import Refused, table_bytes

NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


class _Str(str):
    pass


class _List(list):
    pass


def _sheet(case: unittest.TestCase, raw: object) -> ET.Element:
    case.assertIs(type(raw), bytes)
    parts = studio_xlsx.validate_zip(raw)
    case.assertIs(type(parts), dict, parts)
    return ET.fromstring(parts["xl/worksheets/sheet1.xml"])


def _cells(root: ET.Element) -> dict[str, str]:
    """Cell texts as Excel shows them: _xHHHH_ is decoded left to right."""
    return {cell.get("r"): re.sub(r"_x([0-9A-Fa-f]{4})_",
                                  lambda hit: chr(int(hit[1], 16)),
                                  cell.find(f"{NS}is/{NS}t").text)
            for cell in root.iter(f"{NS}c")}


def _widths(root: ET.Element) -> dict[int, float]:
    return {int(col.get("min")): float(col.get("width"))
            for col in root.iter(f"{NS}col")}


class RefusalTests(unittest.TestCase):
    def _refused(self, reason: str, head: object, rows: object) -> None:
        self.assertEqual(table_bytes(head, rows), Refused(reason))

    def test_empty_table_refused(self):
        for head, rows in (([], []), ((), ()), ([], [[]]), ([""], [["", ""]])):
            with self.subTest(head=head, rows=rows):
                self._refused("empty_table", head, rows)

    def test_too_many_rows_or_cells_refused(self):
        rows, cols = table_xlsx.MAX_ROWS, table_xlsx.MAX_COLS
        self._refused("too_many_rows", [], [["a"]] * (rows + 1))
        self._refused("too_many_rows", ["h"], [["a"]] * rows)
        self._refused("too_many_columns", [], [["a"] * (cols + 1)])
        self._refused("too_many_columns", ["h"] * (cols + 1), [["a"]])
        full = table_xlsx.MAX_CELLS // cols
        self._refused("too_many_cells", [], [["a"] * cols] * full + [["a"]])

    def test_too_much_text_refused(self):
        count, rest = divmod(table_xlsx.MAX_TOTAL_CHARS, 10_000)
        self.assertEqual(rest, 0)
        rows = [["a" * 10_000]] * count
        self._refused("too_much_text", [], rows + [["a"]])
        _sheet(self, table_bytes([], rows))

    def test_cell_over_the_excel_limit_refused(self):
        limit = table_xlsx.MAX_CELL_UNITS
        self._refused("cell_too_long", [], [["a" * (limit + 1)]])
        # An emoji is two units for Excel.
        self._refused("cell_too_long", [], [["\U0001f600" * (limit // 2 + 1)]])
        _sheet(self, table_bytes([], [["a" * limit]]))

    def test_wrong_table_types_refused(self):
        for head, rows in ((None, [["a"]]), (["h"], None), ("ab", [["a"]]),
                           (["h"], "ab"), (["h"], {"a": 1}), (["h"], ["ab"]),
                           (["h"], [None]), (_List(["h"]), [["a"]]),
                           (["h"], _List([["a"]])), (["h"], [_List(["a"])]),
                           (["h"], iter([["a"]]))):
            with self.subTest(head=type(head), rows=type(rows)):
                self._refused("bad_table", head, rows)

    def test_wrong_cell_types_refused(self):
        for cell in (None, 1, 1.5, True, b"a", ["a"], {"s": "a"}, _Str("a")):
            with self.subTest(cell=type(cell)):
                self._refused("bad_cell", ["h"], [["a", cell]])
                self._refused("bad_cell", [cell], [["a"]])

    def test_half_a_surrogate_pair_refused(self):
        for text in ("a\ud800", "\udfffb"):
            self._refused("bad_text", ["h"], [[text]])


class FileTests(unittest.TestCase):
    def _roundtrip(self, *texts: str) -> None:
        cells = _cells(_sheet(self, table_bytes([], [[text] for text in texts])))
        self.assertEqual(cells, {f"A{n}": text for n, text in enumerate(texts, 1)})

    def test_formula_text_stays_text(self):
        texts = ("=1+1", "+1", "-1", "@SUM(A1)", '=HYPERLINK("http://x","y")',
                 "007", "1.5", "2026-12-22", "TRUE")
        root = _sheet(self, table_bytes([], [[text] for text in texts]))
        self.assertEqual(list(_cells(root).values()), list(texts))
        self.assertEqual({cell.get("t") for cell in root.iter(f"{NS}c")},
                         {"inlineStr"})
        self.assertEqual(list(root.iter(f"{NS}f")) + list(root.iter(f"{NS}v")), [])

    def test_control_characters_do_not_break_the_file(self):
        controls = [chr(n) for n in range(32) if chr(n) != "\r"]
        self._roundtrip(*(f"a{char}b" for char in (*controls, "\ufffe", "\uffff")))

    def test_text_that_looks_like_a_code_is_kept(self):
        self._roundtrip("_x0041_", "_x0041_x0042_", "_x0041\x01", "\x01x0041_",
                        "__x000a__", "_x005F_", "_x00_", "_X0041_")

    def test_line_ends_become_line_feeds(self):
        root = _sheet(self, table_bytes([], [["a\r\nb\rc\nd"]]))
        self.assertEqual(_cells(root), {"A1": "a\nb\nc\nd"})
        self.assertEqual(_widths(root), {1: 1 + table_xlsx.WIDTH_MARGIN})

    def test_markup_and_outer_spaces_are_kept(self):
        self._roundtrip("<b>&amp;</b>", "]]>", " a ", "\n", "\t", "\"'")

    def test_turkish_text_roundtrip(self):
        self._roundtrip("ğüşıöç ĞÜŞİÖÇ", "Iğdır", "5 €", "\U0001f600")

    def test_head_first_and_uneven_rows_keep_their_places(self):
        head = ["h"] * 28
        cells = _cells(_sheet(self, table_bytes(head, [[], ["", "b"], ("c",)])))
        self.assertEqual(cells["Z1"] + cells["AA1"] + cells["AB1"], "hhh")
        self.assertEqual({ref: text for ref, text in cells.items() if text != "h"},
                         {"B3": "b", "A4": "c"})

    def test_width_follows_longest_cell(self):
        root = _sheet(self, table_bytes(
            ["ad", "", "x"], [["on karakte", "", "kısa\nuzun satır\nk"], ["a"]]))
        margin = table_xlsx.WIDTH_MARGIN
        self.assertEqual(_widths(root), {1: 10 + margin, 3: 10 + margin})

    def test_long_text_width_is_capped(self):
        root = _sheet(self, table_bytes([], [["a" * 500, "b"]]))
        self.assertEqual(_widths(root), {1: table_xlsx.MAX_WIDTH,
                                         2: 1 + table_xlsx.WIDTH_MARGIN})

    def test_file_passes_studio_validate_zip(self):
        # The largest window table, and the largest table with the longest codes.
        window = table_bytes(["h"] * 64, [["değer"] * 64] * 500)
        self.assertEqual(len(_cells(_sheet(self, window))), 64 * 501)
        cols = table_xlsx.MAX_COLS
        text = "\x01" * (table_xlsx.MAX_TOTAL_CHARS // table_xlsx.MAX_CELLS)
        largest = table_bytes([], [[text] * cols] * (table_xlsx.MAX_CELLS // cols))
        self.assertEqual(len(_cells(_sheet(self, largest))), table_xlsx.MAX_CELLS)

    def test_same_table_gives_the_same_bytes(self):
        self.assertEqual(table_bytes(["h"], [["a"]]), table_bytes(("h",), (("a",),)))


if __name__ == "__main__":
    unittest.main()
