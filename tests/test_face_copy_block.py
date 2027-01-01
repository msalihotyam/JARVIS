"""COPYBLOCK1: the code block header's "Kopyala" copies that one block's shown text, on click only (K42)."""

import ast
import re
import unittest

from PySide6.QtCore import QPoint, Qt, Slot
from PySide6.QtTest import QTest

from jarvis.face import port, view
from tests import test_face_reading_qml as reading
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each
from tests.qml_contract import check_file
from tests.test_chart_fence import body, fence
from tests.test_face_reading_qml import QML, Face, jarvis, para, pump, salih
from tests.test_face_view import Clock, row, vm

CODE = "print('a')\n\nx = 1"
ANSWER = f"Önce.\n\n```py\n{CODE}\n```\n\nSonra."


class Spy:
    """Records every service member the view reaches for after construction."""

    def __init__(self, inner):
        self.inner, self.touched = inner, []

    def __getattr__(self, name):
        self.touched.append(name)
        return getattr(self.inner, name)


class CopyBlockViewTests(unittest.TestCase):
    """FaceView.copyBlock: the one object both the local and the remote window hand to QML."""

    def setUp(self):
        self.service = Spy(port.FakeService(views=(vm(row(1, text=ANSWER), row(2, "Salih", "merhaba")),)))
        self.face = view.FaceView(self.service, Clock())
        self.service.touched.clear()
        self.copied = []
        self.face.copyRequested.connect(self.copied.append)

    def refused(self, entry_id, index):
        self.assertIs(self.face.copyBlock(entry_id, index), False)
        self.assertIsInstance(self.face.copy_block(entry_id, index), port.Refusal)
        self.assertEqual(self.copied, [])

    def test_emits_that_blocks_text_and_sends_nothing(self):
        shown = self.face.rows.rows[0]["blocks"]
        self.assertEqual([b["t"] for b in shown], ["p", "code", "p"])
        self.assertIs(self.face.copyBlock("1", 1), True)
        self.assertEqual(self.copied, [CODE])             # no fences, no language label
        self.assertEqual(self.copied, [shown[1]["text"]])
        self.assertEqual(self.service.touched, [])        # nothing goes to the service or its gate

    def test_refusals_emit_nothing(self):
        for entry_id, index, reason in (("1", 0, "not_text"), ("2", 0, "not_text"), ("9", 1, "unknown_entry"),
                                        ("1", 3, "unknown_entry"), ("1", -1, "unknown_entry"),
                                        (view.EARLIER_ID, 0, "not_text")):
            with self.subTest(entry_id=entry_id, index=index):
                self.assertEqual(self.face.copy_block(entry_id, index), port.Refusal(reason))
                self.refused(entry_id, index)
        each(self, HOSTILE_TEXT, lambda value: self.refused(value, 1))
        each(self, (None, 1, b"1", ["1"]), lambda value: self.refused(value, 1))
        each(self, (None, True, "1", 1.0, 10**30), lambda value: self.refused("1", value))
        each(self, [n for n in HOSTILE_NUMBERS if not (type(n) is int and 0 <= n < 3)],
             lambda value: self.refused("1", value))
        self.assertEqual(self.service.touched, [])


TABLE_MD = "| Ad | Değer |\n| --- | --- |\n| bir | 1 |\n| iki | **2** |"


class CopyTableTests(unittest.TestCase):
    """BLOCKVIEW1: FaceView.copyTable and shownBlock, both from the shown rows' own cache."""

    def setUp(self):
        text = f"Önce.\n\n{TABLE_MD}\n\n```py\n{CODE}\n```\n\n" + fence(body())
        self.service = Spy(port.FakeService(views=(vm(row(1, text=text), row(2, "Salih", "merhaba")),)))
        self.face = view.FaceView(self.service, Clock())
        self.service.touched.clear()
        self.blocks = self.face.rows.rows[0]["blocks"]
        self.copied = []
        self.face.copyRequested.connect(self.copied.append)

    def refused(self, entry_id, index):
        self.assertIs(self.face.copyTable(entry_id, index), False)
        self.assertIsInstance(self.face.copy_table(entry_id, index), port.Refusal)
        self.assertEqual({}, self.face.shownBlock(entry_id, index))
        self.assertEqual([], self.copied)

    def test_the_shown_table_leaves_with_tabs_and_its_head_first(self):
        self.assertEqual(["p", "table", "code", "chart"], [b["t"] for b in self.blocks])
        self.assertIs(self.face.copyTable("1", 1), True)
        self.assertEqual(["Ad\tDeğer\nbir\t1\niki\t2"], self.copied)
        self.assertEqual([], self.service.touched)          # nothing goes to the service or its gate

    def test_chart_copy_gives_labels_and_series(self):
        self.assertIs(self.face.copyTable("1", 3), True)
        self.assertEqual(["\t2026\nOca\t3\nŞub\t4,5"], self.copied)
        chart = {"t": "chart", "labels": ["a", "=b"],
                 "series": [{"name": "x", "values": [-1.50, 1e21]}, {"name": "@y", "values": [100, 1e-7]}]}
        self.blocks[3] = chart
        self.assertEqual("\tx\t'@y\na\t-1,5\t100\n'=b\t1" + "0" * 21 + "\t0,0000001", self.face.copy_table("1", 3))
        self.blocks[3] = dict(chart, series=[{"name": "x", "values": [1]}])     # fewer numbers than labels
        self.assertEqual(port.Refusal("internal"), self.face.copy_table("1", 3))

    def test_a_null_is_copied_as_an_empty_cell(self):
        text = fence(body(labels=["a", "b"], series=[{"name": "x", "values": [None, 2]}, {"name": "y", "values": [1, None]}]))
        self.blocks[3], = view.blocks_of("jarvis", text)
        self.assertIs(self.face.copyTable("1", 3), True)
        self.assertEqual(["\tx\ty\na\t\t1\nb\t2\t"], self.copied)

    def test_neg_copy_refuses_foreign_ids_and_other_blocks(self):
        for entry_id, index, reason in (("1", 0, "not_table"), ("1", 2, "not_table"), ("2", 0, "not_table"),
                                        ("9", 1, "unknown_entry"), ("1", 4, "unknown_entry"),
                                        ("1", -1, "unknown_entry"), (view.EARLIER_ID, 0, "not_table"),
                                        (None, 1, "bad_entry"), ("1", True, "bad_entry"), ("1", "1", "bad_entry")):
            with self.subTest(entry_id=entry_id, index=index):
                self.assertEqual(port.Refusal(reason), self.face.copy_table(entry_id, index))
                self.refused(entry_id, index)
        self.face._cache[view.EARLIER_ID] = self.face._cache["1"]       # even if such a row were ever cached
        self.refused(view.EARLIER_ID, 1)
        self.refused(view.EARLIER_ID, 3)
        each(self, HOSTILE_TEXT, lambda value: self.refused(value, 1))
        each(self, (None, 1, b"1", ["1"]), lambda value: self.refused(value, 1))
        each(self, (None, True, "1", 1.0, 10**30), lambda value: self.refused("1", value))
        each(self, [n for n in HOSTILE_NUMBERS if not (type(n) is int and n in (1, 3))],
             lambda value: self.refused("1", value))
        self.blocks[1] = {"t": "table", "head": [], "rows": []}
        self.assertEqual(port.Refusal("empty_table"), self.face.copy_table("1", 1))
        self.blocks[1] = {"t": "table", "head": [[{"s": " "}]], "rows": []}     # only blanks: nothing to paste
        self.assertIs(self.face.copyTable("1", 1), False)
        self.assertEqual([], self.copied)

    def cell(self, text):
        self.blocks[1] = {"t": "table", "head": [[{"s": "h"}], [{"s": "n"}]], "rows": [[[{"s": text}], [{"s": "son"}]]]}
        head, *lines = self.face.copy_table("1", 1).split("\n")
        self.assertEqual(("h\tn", 1), (head, len(lines)))
        first, *rest = lines[0].split("\t")
        self.assertEqual(["son"], rest)
        return first

    def test_neg_a_formula_cell_is_guarded_in_the_copy(self):
        for text in ("=1+1", "+cmd", "-2+3", "@SUM(A1)", " =1+1", "x\t=1+1", "x\n=1+1"):
            with self.subTest(text=text):
                guarded = view._csv_safe(text)
                self.assertNotEqual(text, guarded)
                self.assertEqual(" ".join(guarded.replace("\t", " ").splitlines()), self.cell(text))
        self.assertEqual("-5,2", self.cell("-5,2"))                             # a number stays a number

    def test_neg_no_cell_ends_early_or_swallows_the_next(self):
        self.assertEqual("a b", self.cell("a\tb"))
        for end in ("\n", "\r\n", "\r", "\x0b", "\x0c", "\x85", "\u2028", "\u2029"):
            with self.subTest(end=end):
                self.assertEqual("a b", self.cell(f"a{end}b"))
        self.assertEqual('"""a"" b"', self.cell('"a" b'))
        self.assertEqual('a "b"', self.cell('a "b"'))
        each(self, HOSTILE_TEXT, self.cell)

    def test_a_ragged_row_keeps_its_own_cells(self):
        self.blocks[1] = {"t": "table", "head": [[{"s": "h"}]], "rows": [[], [[{"s": "a"}], [{"s": "b"}]]]}
        self.assertEqual("h\n\na\tb", self.face.copy_table("1", 1))

    def test_the_large_view_reads_only_a_shown_table_or_chart(self):
        self.assertEqual((self.blocks[1], self.blocks[3]), (self.face.shownBlock("1", 1), self.face.shownBlock("1", 3)))
        self.assertEqual({}, self.face.shownBlock("1", 0))
        self.blocks[1] = None                                                   # a broken cache shows nothing
        self.assertEqual({}, self.face.shownBlock("1", 1))


class CopyFace(Face):
    answer = True

    @Slot(str, int, result=bool)
    def copyBlock(self, entry, index):
        self.calls.append(("copyBlock", entry, index))
        return self.answer


ROWS = [jarvis("j7", [para("bir"), para("iki"), {"t": "code", "lang": "py", "text": CODE}])]


class CopyButtonQmlTests(unittest.TestCase):
    """The header button against the fake face, inside the real reading view."""

    # borrowed one by one: naming the TestCase at module level would collect all of its tests a second time
    setUp = reading.ReadingViewTests.setUp
    tearDown = reading.ReadingViewTests.tearDown
    load = reading.ReadingViewTests.load
    _close = reading.ReadingViewTests._close
    at = reading.ReadingViewTests.at
    items = reading.ReadingViewTests.items
    one = reading.ReadingViewTests.one

    def point(self, x, y):
        QTest.mouseMove(self.view, QPoint(int(x), int(y)))
        pump(100)                                          # hover is delivered with a later frame

    def click(self, item):
        x, y, w, h = self.at(item)
        centre = QPoint(int(x + w / 2), int(y + h / 2))
        # come in from outside: QTest keeps its pointer between tests, and without a hover enter there is no leave
        self.point(5, 690)
        self.point(centre.x(), centre.y())
        QTest.mouseClick(self.view, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, centre)
        pump()

    def label(self, button):
        return [c.property("text") for c in button.childItems() if c.inherits("QQuickText")]

    def test_click_copies_that_block_and_says_so_until_the_pointer_leaves(self):
        self.load(ROWS, face=CopyFace)
        button = self.one("codeCopy")
        self.assertEqual(button.property("accessibleName"), "Kod bloğunu kopyala")
        self.assertGreaterEqual(min(button.width(), button.height()), 44)
        self.assertEqual((self.label(button), self.face.calls), (["Kopyala"], []))
        self.click(button)
        self.assertEqual(self.face.calls, [("copyBlock", "j7", 2)])
        self.assertEqual(self.label(button), ["Kopyalandı"])
        self.point(5, 690)
        self.assertEqual(self.label(button), ["Kopyala"])

    def test_a_refused_copy_never_says_copied(self):
        self.load(ROWS, face=CopyFace)
        self.face.answer = False
        button = self.one("codeCopy")
        self.click(button)
        self.assertEqual(self.face.calls, [("copyBlock", "j7", 2)])
        self.assertEqual(self.label(button), ["Kopyala"])

    def test_salih_blocks_never_show_the_button(self):
        self.load([salih("s0", "", blocks=[{"t": "code", "lang": "py", "text": CODE}])], face=CopyFace)
        self.one("codeHeader")                            # the block is drawn, the button is not
        self.assertEqual(self.items("codeCopy"), [])


IMAGE_PLACE = ("shell.py", "copy_still")                     # the one function that may set an image (ASIMGCOPY1)


def refused_clipboard(sources):
    """The clipboard uses of {path under jarvis/face: text} that are not allowed: all but clipboard().setText( and ONE
    clipboard().setImage( in the function IMAGE_PLACE. A use is any .clipboard, called or not, and any call of a
    name that ends in clipboard (grabclipboard(, get_clipboard( ), in any case."""
    bad, images = [], 0
    for name, text in sources.items():
        for use in re.finditer(r"(?i)\.\s*clipboard\b|\w*clipboard\s*\(", text):
            call = re.match(r"\.?clipboard\(\)\.(setText|setImage)\(", text[use.start():])
            line = text.count("\n", 0, use.start()) + 1
            if call and call[1] == "setImage" and name == IMAGE_PLACE[0]:
                inside = any(f.lineno <= line <= f.end_lineno for f in ast.parse(text).body
                             if isinstance(f, ast.FunctionDef) and f.name == IMAGE_PLACE[1])
                images += inside
                if inside and images == 1:
                    continue
            elif call and call[1] == "setText":
                continue
            bad.append(f"{name}:{line}")
    return bad


class CopyStaticTests(unittest.TestCase):
    SET = "QApplication.clipboard().setImage(image)"
    GOOD = f"def copy_still(image):\n    {SET}\n\n\ndef copy(text):\n    QApplication.clipboard().setText(text)\n"

    def test_neg_a_second_place_that_sets_an_image_is_refused(self):
        self.assertEqual(refused_clipboard({"shell.py": self.GOOD}), [])
        for name, sources, bad in (
                ("twice", {"shell.py": self.GOOD.replace(self.SET, f"{self.SET}\n    {self.SET}")}, ["shell.py:3"]),
                ("other function", {"shell.py": self.GOOD + f"def other(image):\n    {self.SET}\n"}, ["shell.py:8"]),
                ("only elsewhere", {"shell.py": self.GOOD.replace("copy_still", "other")}, ["shell.py:2"]),
                ("module level", {"shell.py": self.SET}, ["shell.py:1"]),
                ("other module", {"shell.py": self.GOOD, "view.py": self.GOOD}, ["view.py:2"]),
                ("same name below", {"sub/shell.py": self.GOOD}, ["sub/shell.py:2"]),
                ("qml", {"qml/A.qml": "Qt.application.clipboard().setImage(x)"}, ["qml/A.qml:1"])):
            with self.subTest(name):
                self.assertEqual(refused_clipboard(sources), bad)

    def test_neg_the_clipboard_is_never_read(self):
        for call in ("clipboard().text()", "clipboard().image()", "clipboard().pixmap()", "clipboard().mimeData()",
                     "clipboard().setMimeData(m)", "clipboard().setPixmap(p)", "clipboard().clear()", "clipboard ().text()",
                     "clipboard().dataChanged.connect(f)", "clipboard()", "clipboard"):
            with self.subTest(call):
                text = self.GOOD.replace(self.SET, f"{self.SET}\n    x = QApplication.{call}")
                self.assertEqual(refused_clipboard({"shell.py": text}), ["shell.py:3"])

    def test_neg_a_reader_whose_name_ends_in_clipboard_is_refused(self):
        for call in ("ImageGrab.grabclipboard()", "win.get_clipboard()", "face.read_clipboard()", "grabclipboard()",
                     "face.readClipboard()", "win.GETCLIPBOARD ()", "QClipboard()", "app.Clipboard",
                     "my_clipboard().setText(t)", "grabclipboard().setImage(image)"):
            with self.subTest(call):
                text = self.GOOD.replace(self.SET, f"{self.SET}\n    x = {call}")
                self.assertEqual(refused_clipboard({"shell.py": text}), ["shell.py:3"])

    def test_neg_an_image_set_above_copy_still_is_refused(self):
        for name, above, bad in (("function", f"def other(image):\n    {self.SET}\n\n\n", ["shell.py:2"]),
                                 ("module level", f"{self.SET}\n", ["shell.py:1"])):
            with self.subTest(name):
                self.assertEqual(refused_clipboard({"shell.py": above + self.GOOD}), bad)

    def test_the_clipboard_is_only_written_and_no_timer(self):
        face = QML.parent
        sources = {path.relative_to(face).as_posix(): path.read_text(encoding="utf-8")
                   for path in [*face.rglob("*.py"), *face.rglob("*.qml")]}
        self.assertEqual(refused_clipboard(sources), [])
        self.assertEqual([n for n, text in sources.items() for _ in re.findall(r"\.setImage\(", text)], [IMAGE_PLACE[0]])
        for name, text in sources.items():
            with self.subTest(name):
                self.assertIsNone(re.search(r"\.paste\s*\(|\bcanPaste\b", text))
        self.assertEqual([f for f in check_file(QML / "Blocks.qml") if f.rule == "TIMER"], [])


if __name__ == "__main__":
    unittest.main()
