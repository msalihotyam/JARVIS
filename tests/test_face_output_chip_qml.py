"""CHATFILEUI1: the file chips under a reply, with "Aç" and "İndir", in the real reading column."""

import re
import unittest

from PySide6.QtCore import QCoreApplication, QEvent, Property, Qt, Signal, Slot
from PySide6.QtGui import QAccessible, QKeyEvent
from PySide6.QtTest import QTest

from jarvis.face import port, view, wire
from jarvis.face import tokens as face_tokens
from tests import qml_contract
from tests import test_face_reading_qml as reading
from tests import test_face_view as faces
from tests.adversarial import HOSTILE_TEXT
from tests.test_face_reading_qml import Face, jarvis, para, pump, salih

CHIP_QML = reading.QML / "OutputChip.qml"


def chip(name, **kw):
    return {"name": name, "size": None, "kind": "file", "attachmentId": "", "origin": "", "phone": "", **kw}


class OutputFace(Face):
    outputChanged = Signal()

    def __init__(self, rows, talk=False, ready=True):
        super().__init__(rows, talk)
        self.ready, self.note = ready, {}

    def put(self, **state):
        self.__dict__.update(state)
        self.outputChanged.emit()

    tokens = Property("QVariantMap", lambda self: face_tokens.as_qml_dict(), constant=True)
    outputAvailable = Property(bool, lambda self: self.ready, notify=outputChanged)
    outputNotice = Property("QVariantMap", lambda self: self.note, notify=outputChanged)
    outputOpenKinds = Property("QVariantList", lambda self: [".md", ".docx", ".xlsx"], constant=True)

    @Slot(str, int)
    def outputOpen(self, entry_id, index):
        self.calls.append(("open", entry_id, index))

    @Slot(str, int)
    def outputSave(self, entry_id, index):
        self.calls.append(("save", entry_id, index))


class OutputChipQmlTests(unittest.TestCase):
    # Borrow the offscreen harness without collecting its entire TestCase twice.
    setUp = reading.ReadingViewTests.setUp
    tearDown = reading.ReadingViewTests.tearDown
    load = reading.ReadingViewTests.load
    _close = reading.ReadingViewTests._close
    at = reading.ReadingViewTests.at
    items = reading.ReadingViewTests.items
    one = reading.ReadingViewTests.one
    js = reading.ReadingViewTests.js
    click = reading.ReadingViewTests.click

    def show(self, *chips, eid="reply:1", **state):
        self.load([jarvis(eid, [para("Hazır.")], chips=list(chips))], face=lambda *a: OutputFace(*a, **state))

    def names(self):
        return [i.property("text") for i in self.items("outputName")]

    def buttons(self):
        return self.items("outputOpen") + self.items("outputSave")

    def test_not_available_hides_buttons(self):
        self.show(chip("a.md"), ready=False)
        self.assertEqual((self.names(), self.buttons()), (["a.md"], []))
        self.face.put(ready=True)
        pump()
        self.assertEqual(len(self.buttons()), 2)

    def test_face_without_the_new_properties_shows_the_name_alone(self):
        self.load([jarvis("reply:1", [para("Hazır.")], chips=[chip("a.md")])])
        self.assertEqual((self.names(), self.buttons(), self.items("outputNotice")), (["a.md"], [], []))

    def test_csv_html_svg_have_no_open(self):
        self.show(chip("a.csv"), chip("b.html"), chip("c.svg"), chip("md"), chip("d.md.csv"))
        self.assertEqual(self.items("outputOpen"), [])
        self.assertEqual(len(self.items("outputSave")), 5)

    def test_open_kinds_ignore_case(self):
        self.show(chip("a.md"), chip("B.DOCX"), chip("c.Xlsx"))
        self.assertEqual(len(self.items("outputOpen")), 3)

    def test_attachment_chip_has_no_buttons(self):
        self.show(chip("a.md", origin="pc"), chip("b.md", attachmentId="a1"), chip("c.md", kind="image"))
        self.assertEqual((len(self.names()), self.buttons()), (3, []))
        self._close()
        self.show(chip("a.md"), eid="in:pc:1")
        self.assertEqual((self.names(), self.buttons()), (["a.md"], []))
        self._close()
        self.load([salih("in:1", "Al", chips=[chip("a.md")])], face=OutputFace)
        self.assertEqual((self.items("outputChip"), self.buttons()), ([], []))

    def test_no_path_in_the_model(self):
        real = view.chip_dict(port.Chip(name="a.md", size=None, kind="file"))
        self.assertEqual(real, chip("a.md"))
        self.show({**chip("a.md"), "path": "C:/gizli/a.md"})
        drawn = [i.property(p) for i in reading.walk(self.root) for p in ("text", "accessibleName")]
        self.assertFalse([t for t in drawn if isinstance(t, str) and "gizli" in t])
        self.assertNotRegex(CHIP_QML.read_text(encoding="utf-8"), r"(?i)\.path\b|filepath|file:")

    def test_name_drawn_as_plain_text(self):
        names = ["<b>kalın</b>.md", "<img src='x'>.md", *[t for t in HOSTILE_TEXT if isinstance(t, str)][:8]]
        self.show(*map(chip, names))
        found = self.items("outputName")
        self.assertTrue(found)
        for item in found:
            self.assertEqual(self.js(item, "textFormat"), 0)            # Text.PlainText
        self.assertLessEqual({"<b>kalın</b>.md", "<img src='x'>.md"}, set(self.names()))

    def test_malformed_chip_draws_no_button(self):
        self.show(None, 5, {}, {"name": 7, "kind": "file"})
        self.assertEqual(self.items("outputOpen"), [])
        self.assertEqual(set(self.names()), {""})

    def test_no_link_disables_buttons(self):
        link = ["unreachable"]
        row = faces.row("reply:1", chips=(port.Chip(name="a.md", size=None, kind="file"),))
        real = view.FaceView(faces.Script(lambda: faces.vm(row, link=link[0])), faces.Clock())
        real.setOutputReady(True)
        asked = []
        real.outputSaveRequested.connect(lambda *a: asked.append(a))
        real.outputOpenRequested.connect(lambda *a: asked.append(a))
        self.load(face=lambda *_: real)
        self.assertEqual(len(self.buttons()), 2)
        for button in self.buttons():
            self.assertFalse(button.isEnabled())
            self.click(button)
        self.assertEqual((asked, real.last_refusal), ([], None))       # the button is off: the slot is not reached
        link[0] = "ok"
        real.refresh()
        pump()
        self.click(self.one("outputSave"))
        self.assertEqual(asked, [("reply:1", 0)])

    def test_two_chips_two_buttons_each(self):
        self.show(chip("a.md"), chip("b.xlsx"))
        opens, saves = self.items("outputOpen"), self.items("outputSave")
        self.assertEqual([len(opens), len(saves)], [2, 2])
        self.assertEqual({b.property("label") for b in opens}, {"Aç"})
        self.assertEqual({b.property("label") for b in saves}, {"İndir"})
        self.assertEqual({b.property("accessibleName") for b in self.buttons()},
                         {"Aç a.md", "İndir a.md", "Aç b.xlsx", "İndir b.xlsx"})
        spots = sorted((self.at(b) for b in self.buttons()), key=lambda r: (r[1], r[0]))
        for (x, y, w, h), (x2, y2, _, _) in zip(spots, spots[1:]):
            self.assertTrue(x + w <= x2 + 0.5 or y + h <= y2 + 0.5)          # the hit areas never overlap
            self.assertGreaterEqual(min(w, h), reading.HIT)
        for button in opens + saves:
            self.click(button)
        self.assertEqual(self.face.calls, [("open", "reply:1", 0), ("open", "reply:1", 1),
                                           ("save", "reply:1", 0), ("save", "reply:1", 1)])

    def test_the_state_words_stand_between_the_name_and_the_buttons(self):
        """XLSXLABEL1: the real chip_dict of each state; plain text, only on .xlsx, over no name and no button."""
        made = [port.Chip(name=n, size=None, kind="file", state=s) for n, s in (
            ("a.xlsx", "verified"), ("b.xlsx", "unverified"), ("c.xlsx", ""), ("d.md", ""))]
        self.show(*(view.chip_dict(c) for c in made))
        states = self.items("outputState")
        self.assertEqual([i.property("text") for i in states],
                         ["doğrulandı", "üretildi, doğrulanmadı", "bilinmiyor"])
        self.assertEqual([self.js(i, "textFormat") for i in states], [0, 0, 0])  # Text.PlainText
        names, opens = self.items("outputName"), self.items("outputOpen")
        self.assertEqual((len(names), len(opens)), (4, 4))
        for name, state, button in zip(names, states, opens):
            (nx, _, nw, _), (sx, _, sw, _), (bx, _, _, _) = self.at(name), self.at(state), self.at(button)
            self.assertGreater(sw, 0)
            self.assertLess(nx + nw, sx)
            self.assertLessEqual(sx + sw, bx + 0.5)

    def test_long_workbook_names_with_a_state_stay_in_the_column(self):
        long = "çok uzun bir dosya adı " * 8
        self.show(*(chip(f"{long}{n}.xlsx", stateLabel="üretildi, doğrulanmadı") for n in range(6)))
        left, _, width, _ = self.at(self.one("outputChips"))
        self.assertEqual(len(self.items("outputState")), 6)
        for item in self.items("outputChip") + self.items("outputState") + self.buttons():
            x, _, w, _ = self.at(item)
            self.assertTrue(left - 0.5 <= x and x + w <= left + width + 0.5)

    def test_many_long_names_stay_in_the_column(self):
        self.show(*(chip("çok uzun bir dosya adı " * 8 + f"{n}.docx") for n in range(6)))
        left, _, width, _ = self.at(self.one("outputChips"))
        for item in self.items("outputChip"):
            x, _, w, _ = self.at(item)
            self.assertTrue(left - 0.5 <= x and x + w <= left + width + 0.5)

    def test_keyboard_reaches_buttons(self):
        self.show(chip("a.md"))
        for name, key in (("outputOpen", Qt.Key.Key_Return), ("outputSave", Qt.Key.Key_Space),
                          ("outputSave", Qt.Key.Key_Enter)):
            button = self.one(name)
            self.assertTrue(self.js(button, "activeFocusOnTab"))
            self.js(button, "forceActiveFocus()")
            QTest.keyClick(self.view, key)
            pump()
        self.assertEqual(self.face.calls, [("open", "reply:1", 0), ("save", "reply:1", 0), ("save", "reply:1", 0)])
        self.js(self.one("outputOpen"), "forceActiveFocus()")
        QTest.keyClick(self.view, Qt.Key.Key_Tab)
        self.assertTrue(self.one("outputSave").property("activeFocus"))

    def hidden(self, name):
        return [i for i in reading.walk(self.root) if i.objectName() == name and not i.isVisible()]

    def test_held_return_saves_once(self):
        self.show(chip("a.md"))
        for name, call in (("outputSave", "save"), ("outputOpen", "open")):
            for key in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
                with self.subTest(name=name, key=key):
                    self.face.calls.clear()
                    self.js(self.one(name), "forceActiveFocus()")
                    for repeat in (False, True, True, True):
                        QCoreApplication.sendEvent(self.view, QKeyEvent(
                            QEvent.Type.KeyPress, key, Qt.KeyboardModifier.NoModifier, "", repeat))
                    pump()
                    self.assertEqual(self.face.calls, [(call, "reply:1", 0)])

    def test_no_button_without_origin(self):
        whole = chip("a.md")
        bad = [{k: v for k, v in whole.items() if k != key} for key in ("name", "origin", "attachmentId")]
        bad += [{**whole, key: value} for key in ("name", "origin", "attachmentId") for value in (None, 7)]
        bad += [chip(""), chip("  ")]
        self.show(*bad)
        self.assertEqual((len(self.items("outputChip")), self.buttons()), (len(bad), []))
        for eid in ("reply:", "reply: "):
            self._close()
            self.show(whole, eid=eid)
            self.assertEqual((self.names(), self.buttons()), (["a.md"], []), eid)
        self._close()
        self.show(whole)
        self.assertEqual(len(self.buttons()), 2)

    def test_hidden_button_has_no_focus(self):
        self.show(chip("a.csv"))
        (button,) = self.hidden("outputOpen")
        self.assertFalse(button.isEnabled())
        self.js(button, "forceActiveFocus()")
        self.assertFalse(button.property("activeFocus"))
        save = self.one("outputSave")
        self.js(save, "forceActiveFocus()")
        self.assertTrue(save.property("activeFocus"))
        self.face.put(ready=False)                                     # hidden while it has the focus
        pump()
        self.assertEqual((save.isVisible(), save.isEnabled(), save.property("activeFocus")), (False, False, False))
        QTest.keyClick(self.view, Qt.Key.Key_Return)
        pump()
        self.assertEqual(self.face.calls, [])

    def test_disabled_button_ignores_accessible_press(self):
        link, asked = ["ok"], []
        row = faces.row("reply:1", chips=(port.Chip(name="a.md", size=None, kind="file"),))
        real = view.FaceView(faces.Script(lambda: faces.vm(row, link=link[0])), faces.Clock())
        real.setOutputReady(True)
        real.outputOpenRequested.connect(lambda *a: asked.append(("open", *a)))
        real.outputSaveRequested.connect(lambda *a: asked.append(("save", *a)))
        self.load(face=lambda *_: real)
        for link[0], calls in (("ok", [("open", "reply:1", 0), ("save", "reply:1", 0)]), ("unreachable", [])):
            real.refresh()
            pump()
            asked.clear()
            for button in self.buttons():                              # the press a screen reader sends
                self.assertEqual(button.isEnabled(), link[0] == "ok")
                QAccessible.queryAccessibleInterface(button).actionInterface().doAction("Press")
            self.assertEqual((len(self.buttons()), asked, real.last_refusal), (2, calls, None), link[0])

    def test_notice_line_only_under_its_own_row(self):
        self.load([jarvis("reply:1", [para("Bir.")], chips=[chip("a.md")]),
                   jarvis("reply:2", [para("İki.")], chips=[chip("b.md")])], face=OutputFace)
        self.assertEqual(self.items("outputNotice"), [])
        self.face.put(note={"entryId": "reply:2", "index": 0, "text": "<b>Dosya artık yok</b>"})
        pump()
        line = self.one("outputNotice")
        self.assertEqual(line.property("text"), "<b>Dosya artık yok</b>")
        self.assertEqual(self.js(line, "textFormat"), 0)
        self.assertGreater(self.at(line)[1], self.at(self.items("outputChip")[1])[1])
        self.face.put(note={"entryId": "reply:2", "index": 0})
        pump()
        self.assertEqual(self.items("outputNotice"), [])

    def test_notice_goes_with_the_chips(self):
        self.load([jarvis("reply:1", [para("Bir.")], chips=[chip("a.md")])], face=OutputFace)
        self.face.put(note={"entryId": "reply:1", "index": 0, "text": "Açıldı"})
        pump()
        self.one("outputNotice")
        self.load([jarvis("reply:1", [para("Bir.")], chips=[])], face=OutputFace)
        self.face.put(note={"entryId": "reply:1", "index": 0, "text": "Açıldı"})
        pump()
        self.assertEqual(self.items("outputNotice") + self.items("outputChips"), [])

    def test_real_view_on_both_windows_asks_only_its_own_shell(self):
        row = port.Row("reply:1", "text", "JARVIS", "Masaüstü", "merhaba", "10:00",  # a row the wire takes
                       chips=(port.Chip(name="a.md", size=None, kind="file"),))
        full = faces.vm(row, window="large")
        made = {}
        for setup, mode in (("predator", "local"), ("nitro", "remote")):
            service = port.FakeService(views=(full,)) if setup == "predator" else faces.Script(
                lambda: wire.decode_view(wire.encode_view("b", 1, full))[2])
            face = view.FaceView(service, faces.Clock())
            face.setConnection(mode, "10.0.0.2" if mode == "remote" else "")
            face.setOutputReady(True)
            asked = []
            face.outputOpenRequested.connect(lambda *a, asked=asked: asked.append(a))
            made[setup] = (face, asked)
        for setup, other in (("predator", "nitro"), ("nitro", "predator")):
            for _, asked in made.values():
                asked.clear()
            self.load(face=lambda *_, setup=setup: made[setup][0])
            self.click(self.one("outputOpen"))
            self.assertEqual((made[setup][1], made[other][1]), ([("reply:1", 0)], []), setup)
            made[setup][0].outputResult("reply:1", 0, "gone")
            pump()
            self.assertEqual(self.one("outputNotice").property("text"), "Dosya artık yok")
            self._close()


class OutputChipSourceTests(unittest.TestCase):
    def test_contract_tokens_and_button_words(self):
        self.assertEqual(qml_contract.check_file(CHIP_QML), [])
        source = CHIP_QML.read_text(encoding="utf-8")
        code = re.sub(r"//.*", "", source)
        self.assertEqual(re.findall(r"^import .*", source, re.M), ["import QtQuick"])
        self.assertEqual(re.findall(r'label: "([^"]*)"', code), ["Aç", "İndir"])
        self.assertLessEqual(set(re.findall(r"\bt\.([a-z]\w+)", code)), set(face_tokens.as_qml_dict()))
        self.assertLessEqual(set(re.findall(r"(?<![\w.#])\d+(?:\.\d+)?", code)), {"0", "1", "2"})
        self.assertNotRegex(code, r"#[0-9A-Fa-f]{3,8}\b|Timer|Animation|Behavior")
        self.assertEqual(set(re.findall(r"face\.(\w+)\(", code)), {"outputOpen", "outputSave"})
        self.assertEqual(code.count("Text {"), code.count("textFormat: Text.PlainText"))


if __name__ == "__main__":
    unittest.main()
