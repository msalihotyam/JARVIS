"""COPYBLOCK1: the code block header's "Kopyala" copies that one block's shown text, on click only (K42)."""

import re
import unittest

from PySide6.QtCore import QPoint, Qt, Slot
from PySide6.QtTest import QTest

from jarvis.face import port, view
from tests import test_face_reading_qml as reading
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each
from tests.qml_contract import check_file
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


class CopyStaticTests(unittest.TestCase):
    def test_the_clipboard_is_only_written_and_no_timer(self):
        face = QML.parent
        for path in [*face.rglob("*.py"), *face.rglob("*.qml")]:
            text = path.read_text(encoding="utf-8")
            with self.subTest(path.name):
                self.assertEqual(len(re.findall(r"clipboard\s*\(", text)),
                                 len(re.findall(r"clipboard\(\)\.setText\(", text)))
                self.assertIsNone(re.search(r"\.paste\s*\(|\bcanPaste\b", text))
        self.assertEqual([f for f in check_file(QML / "Blocks.qml") if f.rule == "TIMER"], [])


if __name__ == "__main__":
    unittest.main()
