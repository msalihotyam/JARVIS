"""FACECILA3: the reading blocks as canvas frames 1 and 4 (FACEDESIGNQA1 F5 F6 F7 F8 F11 F15).

* Static: Blocks.qml never touches the clipboard, has no Timer, no onPressAndHold, no console.log; the contract holds.
* A 5000-line code block and a 200-column table stay inside the reading column.
* A code block without a language draws its header without a label and warns nothing.
* Table columns follow the canvas model (160 / flex / 190) and a long cell wraps; block gaps and the note frame.
"""
from __future__ import annotations

import re
import unittest

from tests import qml_contract
from tests import test_face_reading_qml as reading
from tests.test_face_reading_qml import COLUMN, LEFT, QML, TOKENS, jarvis

BLOCKS = QML / "Blocks.qml"
K42 = re.compile(r"clipboard|\bTimer\s*\{|onPressAndHold|console\.log")
R = reading.ReadingViewTests
# the base Blocks.qml already carries these (sideways ScrollBar template, selectable TextEdit runs); no new finding is allowed
PRE_EXISTING = {("ACCESS", "import QtQuick.Templates"), ("RICH", "textFormat: TextEdit.PlainText")}


class Cila3StaticTests(unittest.TestCase):
    def test_no_clipboard_timer_hold_or_log(self):
        self.assertEqual(K42.findall(BLOCKS.read_text(encoding="utf-8")), [])

    def test_contract_and_mono_token(self):
        text = BLOCKS.read_text(encoding="utf-8")
        found = [(f.rule, f.detail) for f in qml_contract.check_file(BLOCKS)]
        self.assertEqual([f for f in found if f not in PRE_EXISTING], [])
        self.assertIn("type_family_mono", text)
        self.assertNotIn("Cascadia", text)


class Cila3ViewTests(unittest.TestCase):
    """Borrows the reading view harness without rerunning its tests."""
    setUp, tearDown, load, _close, at, items, one, color, js, shown = (
        R.setUp, R.tearDown, R.load, R._close, R.at, R.items, R.one, R.color, R.js, R.shown)

    def inside(self, item):
        x, _, w, _ = self.at(item)
        self.assertGreaterEqual(x, LEFT - 0.5, item.objectName())
        self.assertLessEqual(x + w, LEFT + COLUMN + 0.5, item.objectName())

    def test_huge_code_and_wide_table_stay_in_column(self):
        wide = {"t": "table", "head": [f"S{i}" for i in range(200)], "rows": [[f"d{i}" for i in range(200)]] * 2}
        code = {"t": "code", "text": "\n".join(f"satır {i}" for i in range(5000))}
        self.load([jarvis("j0", [wide, code])])
        for name in ("tableBox", "codeBlock", "codeBox"):
            self.inside(self.one(name))

    def test_code_header_label_only_with_language(self):
        self.load([jarvis("j0", [{"t": "code", "text": "x = 1"}, {"t": "code", "text": "y", "lang": "py"},
                                 {"t": "code", "text": "z", "lang": 5}])])
        self.assertEqual(len(self.items("codeHeader")), 3)
        labels = self.items("codeLang")
        self.assertEqual([t.property("text") for t in labels], ["py"])
        self.assertEqual(self.js(labels[0], "font.family"), TOKENS["type_family_mono"])

    def test_table_columns_follow_canvas_and_long_cells_wrap(self):
        self.load([jarvis("j0", [{"t": "table", "head": ["Parça", "Ne", "Durum"],
                                  "rows": [["a", "kelime " * 80, "tamam"]]}])])
        box = self.one("tableBox")
        first, last = TOKENS["size_col_status"] + TOKENS["space_10"], TOKENS["size_col_part"] + TOKENS["space_20"]
        self.assertEqual((self.js(box, "cols[0]"), self.js(box, "cols[2]")), (first, last))
        self.assertLessEqual(self.js(box, "full"), box.width())
        self.inside(box)
        cell = max(self.items("runText", under=box), key=lambda t: t.height())
        self.assertGreaterEqual(cell.height(), 2 * TOKENS["type_cell_line"])
        self.assertLessEqual(cell.width(), self.js(box, "cols[1]") + 0.5)

    def test_block_gaps_follow_canvas(self):
        blocks = [{"t": "p", "spans": [{"s": "a"}]}, {"t": "h", "level": 3, "spans": [{"s": "b"}]},
                  {"t": "p", "spans": [{"s": "c"}]}, {"t": "table", "head": ["x"], "rows": [["y"]]},
                  {"t": "code", "text": "z"}, {"t": "note", "spans": [{"s": "n"}]},
                  {"t": "h", "level": 2, "spans": [{"s": "d"}]}]
        self.load([jarvis("j0", blocks)])
        drawn = self.shown(self.one("answerBlocks"))
        gaps = [self.js(d, "item.children[0].y") for d in drawn]
        self.assertEqual(gaps, [0] + [TOKENS[f"space_{n}"] for n in (20, 10, 6, 16, 16, 10)])
        for above, below in zip(drawn, drawn[1:]):
            self.assertAlmostEqual(self.at(above)[1] + above.height(), self.at(below)[1], places=1)

    def test_note_frame_is_the_accent_box(self):
        self.load([jarvis("j0", [{"t": "note", "spans": [{"s": "Not.", "b": True}, {"s": " metin"}]}])])
        note = self.one("notePanel")
        self.assertEqual(self.color(note), TOKENS["color_accent_surface"].lower())
        self.assertEqual(self.js(note, "border.color.toString()"), TOKENS["color_accent_line"].lower())
        self.assertEqual((self.js(note, "border.width"), self.js(note, "radius")), (1, TOKENS["radius_button"]))


if __name__ == "__main__":
    unittest.main()
