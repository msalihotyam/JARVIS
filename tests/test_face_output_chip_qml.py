"""CHATFILEUI1: the file chips under a reply, with "Aç" and "İndir", in the real reading column."""

import re
import threading
import unittest

from PySide6.QtCore import QCoreApplication, QEvent, Property, Qt, Signal, Slot
from PySide6.QtGui import QAccessible, QImage, QKeyEvent
from PySide6.QtQuick import QQuickItem, QQuickView
from PySide6.QtTest import QTest

from jarvis.face import port, svg_paint, view, wire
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
        made, cards = {}, {"predator": [], "nitro": []}
        for setup, mode in (("predator", "local"), ("nitro", "remote")):
            service = port.FakeService(views=(full,)) if setup == "predator" else faces.Script(
                lambda: wire.decode_view(wire.encode_view("b", 1, full))[2])
            # E2WIRE1: the own window asks for the card first; a service that has none leaves the file to the shell
            service.send = lambda d, sent=cards[setup]: sent.append(d) or port.Refusal("not_available")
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
            self.assertEqual(cards, {"predator": [{"name": "view_open", "entry_id": "reply:1", "index": 0}],
                                     "nitro": []}, setup)  # the other PC's window never asks for a card
            made[setup][0].outputResult("reply:1", 0, "gone")
            pump()
            self.assertEqual(self.one("outputNotice").property("text"), "Dosya artık yok")
            self._close()


class OutputPictureViewTests(unittest.TestCase):
    """CHATFILEWIRE1: the view's part of a drawn picture: who may ask, how much waits, what an answer becomes."""

    def face_with(self, *names, link=None, eid="reply:1", ready=True, **kw):
        chips = tuple(port.Chip(name=n, size=None, kind="file", **kw) for n in names)
        self.link, self.rows_now = link or ["ok"], [faces.row(eid, chips=chips)]
        face = view.FaceView(faces.Script(lambda: faces.vm(*self.rows_now, link=self.link[0])), faces.Clock())
        face.setOutputReady(ready)
        self.asked, self.changed = [], []
        face.outputPictureRequested.connect(lambda *a: self.asked.append(a))
        face.outputPicturesChanged.connect(lambda: self.changed.append(True))
        return face

    def ask(self, face, *places, eid="reply:1"):
        del self.asked[:]
        for place in places:
            face.outputPictureAsk(eid, place)
        return [index for _, index in self.asked]

    def test_only_a_shown_svg_of_jarvis_is_asked_for_and_only_once(self):
        face = self.face_with("a.svg", "b.md", "C.SVG")
        self.assertEqual(self.ask(face, 1, 3, -1), [])
        self.assertEqual(self.ask(face, 0, eid="reply:9"), [])
        self.assertEqual(self.ask(face, 0, 2, 0, 2), [0, 2])
        self.assertEqual(self.ask(self.face_with("a.svg", attachment_id="att_" + "b" * 16), 0), [])
        self.assertEqual(self.ask(self.face_with("a.svg", eid="turn:1"), 0, eid="turn:1"), [])

    def test_a_shell_without_files_or_without_a_link_is_not_asked(self):
        self.assertEqual(self.ask(self.face_with("a.svg", ready=False), 0), [])
        face = self.face_with("a.svg", link=["unreachable"])
        self.assertEqual(self.ask(face, 0), [])
        self.link[0] = "ok"
        face.refresh()
        self.assertEqual(self.ask(face, 0), [0])

    def test_eight_wait_at_most_and_the_ninth_may_ask_after_an_answer(self):
        face = self.face_with(*[f"{n}.svg" for n in range(10)])
        self.assertEqual(self.ask(face, *range(10)), list(range(8)))
        face.outputPictureResult("reply:1", 0, "a" * 32)
        self.assertEqual(self.ask(face, 8, 9), [8])

    def test_eight_answers_are_kept_and_the_oldest_leaves(self):
        face = self.face_with(*[f"{n}.svg" for n in range(9)])
        for n in (0, 1, 2, 3, 4, 5, 6, 7, 0, 8):                       # 0 is answered again: 1 is the oldest now
            face.outputPictureResult("reply:1", n, f"{n:032x}")
        self.assertEqual(sorted(face.outputPictures), [f"reply:1#{n}" for n in (0, 2, 3, 4, 5, 6, 7, 8)])

    def test_an_answer_is_a_picture_of_the_store_or_a_sentence(self):
        failed = "Resim gösterilemiyor, indirebilirsin"
        face = self.face_with("a.svg")
        for picture, code, want in (
                ("a" * 32, None, {"source": "image://ciktilar/" + "a" * 32}),
                (None, "gone", {"text": "Dosya artık yok"}), (None, "too_large", {"text": "Dosya çok büyük"}),
                (None, "no_link", {"text": "Bağlantı yok"}), (None, "refused_svg", {"text": failed}),
                (None, None, {"text": failed}), (None, ["gone"], {"text": failed}), (None, 7, {"text": failed}),
                ("A" * 32, None, {"text": failed}), ("a" * 31, None, {"text": failed}),
                ("a" * 33, None, {"text": failed}), ("../" + "a" * 29, None, {"text": failed}),
                (b"a" * 32, None, {"text": failed}), (["a"] * 32, None, {"text": failed})):
            with self.subTest(picture=picture, code=code):
                self.assertIsNone(face.outputPictureResult("reply:1", 0, picture, code))
                self.assertEqual(face.outputPictures, {"reply:1#0": want})

    def test_an_answered_chip_asks_again_only_after_a_lost_link(self):
        face = self.face_with("a.svg", "b.svg", "c.svg")
        self.assertEqual(self.ask(face, 0, 1, 2), [0, 1, 2])
        face.outputPictureResult("reply:1", 0, "a" * 32)
        face.outputPictureResult("reply:1", 1, None, "gone")
        face.outputPictureResult("reply:1", 2, None, "no_link")
        self.assertEqual(self.ask(face, 0, 1, 2), [2])

    def test_an_answer_for_a_row_that_left_is_dropped_and_frees_its_place(self):
        face = self.face_with(*[f"{n}.svg" for n in range(9)])
        old = self.rows_now[0]
        self.assertEqual(self.ask(face, *range(9)), list(range(8)))
        self.rows_now[:] = []
        face.refresh()
        del self.changed[:]
        self.assertEqual(face.outputPictureResult("reply:1", 0, "a" * 32).reason, "unknown_entry")
        self.assertEqual((face.outputPictures, len(self.changed)), ({}, 1))
        self.rows_now[:] = [old]
        face.refresh()
        self.assertEqual(self.ask(face, 8), [8])

    def test_odd_input_never_raises(self):
        face = self.face_with("a.svg")
        for entry_id, index in ((None, 0), ("reply:1", "0"), ("reply:1", True), ([], {}), ("reply:1", None)):
            with self.subTest(entry_id=entry_id, index=index):
                self.assertIsNone(view.FaceView.outputPictureAsk(face, entry_id, index))
                self.assertIsInstance(face.outputPictureResult(entry_id, index, "a" * 32), port.Refusal)
        self.assertEqual((self.asked, face.outputPictures), ([], {}))
        for code in ([], {}, 7):
            with self.subTest(code=code):
                face.outputPictureResult("reply:1", 0, None, code)
                self.assertEqual(list(face.outputPictures.values()), [{"text": view.FaceView._CHIP_PICTURE_FAILED}])

    def test_work_runs_aside_and_its_answer_comes_back_on_the_qt_thread(self):
        face, here, got = self.face_with("a.svg"), threading.get_ident(), []

        def done(result):
            got.append((result, threading.get_ident()))
            if len(got) == 1:
                raise ValueError("a broken answer")
        for work, want in ((threading.get_ident, None), (lambda: 1 // 0, None), (lambda: "son", "son")):
            count = len(got)
            face.runAside(work, done)
            for _ in range(500):
                if len(got) > count:
                    break
                pump(10)
            self.assertEqual(len(got), count + 1)
            if count == 0:
                self.assertNotEqual(got[0][0], here)                   # the work ran on another thread
            else:
                self.assertEqual(got[count][0], want)
        self.assertEqual({thread for _, thread in got}, {here})
        self.assertEqual(face.last_refusal.reason, "internal")         # the broken answer, said and survived


class PictureFace(OutputFace):
    outputPicturesChanged = Signal()

    def __init__(self, rows, talk=False, link="ok", ready=True):
        super().__init__(rows, talk, ready)
        self.state, self.pictures, self.asked = link, {}, []

    def answer(self, key, **value):
        self.pictures = {key: value} if key else {}
        self.outputPicturesChanged.emit()

    link = Property(str, lambda self: self.state, constant=True)
    outputPictures = Property("QVariantMap", lambda self: self.pictures, notify=outputPicturesChanged)

    @Slot(str, int)
    def outputPictureAsk(self, entry_id, index):
        self.asked.append((entry_id, index))


class OutputPictureQmlTests(unittest.TestCase):
    """CHATFILEWIRE1: what the chip draws under an .svg."""
    setUp = reading.ReadingViewTests.setUp
    tearDown = reading.ReadingViewTests.tearDown
    load = reading.ReadingViewTests.load
    _close = reading.ReadingViewTests._close
    at = reading.ReadingViewTests.at
    items = reading.ReadingViewTests.items
    one = reading.ReadingViewTests.one

    ID, KEY = "c" * 32, "reply:1#0"
    SOURCE = "image://ciktilar/" + ID

    def show(self, *chips, face=None, **state):
        store = svg_paint.Pictures()
        image = QImage(40, 20, QImage.Format.Format_RGB32)
        image.fill(0x336699)
        self.assertIsNone(store.add(self.ID, image))

        def window():
            made = QQuickView()
            made.engine().addImageProvider(svg_paint.PROVIDER, store)
            return made
        self.load([jarvis("reply:1", [para("Hazır.")], chips=list(chips))], view=window,
                  face=face or (lambda *a: PictureFace(*a, **state)))

    def drawn(self):
        return ([i.property("source").toString() for i in self.items("outputPicture")],
                [i.property("text") for i in self.items("outputPictureText")])

    def answer(self, key=KEY, **value):
        self.face.answer(key, **value)
        pump(40)
        return self.drawn()

    def test_only_a_drawn_file_with_a_link_asks(self):
        for chips, state in (((chip("a.md"), chip("b.csv")), {}), ((chip("a.svg"),), {"ready": False}),
                             ((chip("a.svg"),), {"link": "unreachable"}), ((chip("a.svg", origin="x"),), {})):
            with self.subTest(state=state):
                self.show(*chips, **state)
                self.assertEqual((self.face.asked, self.drawn()), ([], ([], [])))
                self._close()
        self.show(chip("a.md"), chip("b.SVG"))
        self.assertEqual(set(self.face.asked), {("reply:1", 1)})
        self.assertEqual(self.drawn(), ([], []))

    def test_the_picture_is_shown_and_stays(self):
        self.show(chip("a.svg"))
        low = self.one("outputChip").height()
        self.assertEqual(self.answer(source=self.SOURCE), ([self.SOURCE], []))
        self.assertGreater(self.one("outputChip").height(), low)
        del self.face.asked[:]
        self.assertEqual(self.answer(key=None), ([self.SOURCE], []))   # the view forgot it: the drawn one stays
        self.assertEqual(self.answer(text="Dosya artık yok"), ([self.SOURCE], []))
        self.assertEqual(self.face.asked, [])

    def test_a_sentence_stands_where_the_picture_would_be(self):
        self.show(chip("a.svg"))
        self.assertEqual(self.answer(text="Dosya çok büyük"), ([], ["Dosya çok büyük"]))

    def test_another_source_is_never_loaded(self):
        self.show(chip("a.svg"))
        for source in ("https://example.invalid/a.png", "C:/a.svg", "image://baska/" + self.ID, "", 7):
            with self.subTest(source=source):
                self.assertEqual(self.answer(source=source), ([], []))
                shown = self.one("outputChip")      # held: Qt drops the child's wrapper with the parent's
                hidden = shown.findChild(QQuickItem, "outputPicture")
                self.assertEqual(hidden.property("source").toString(), "")

    def test_an_answer_for_another_chip_is_not_taken(self):
        self.show(chip("a.svg"))
        self.assertEqual(self.answer(key="reply:1#1", source=self.SOURCE), ([], []))

    def test_a_chip_that_becomes_another_file_drops_the_old_picture(self):
        self.show(chip("a.svg"))
        self.assertEqual(self.answer(source=self.SOURCE), ([self.SOURCE], []))
        del self.face.asked[:]
        self.one("outputChip").setProperty("place", 1)
        pump()
        self.assertEqual((self.drawn(), self.face.asked), (([], []), [("reply:1", 1)]))

    def test_a_lost_link_is_tried_again_when_it_returns(self):
        row, link, asked = faces.row("reply:1", chips=(port.Chip(name="a.svg", size=None, kind="file"),)), ["ok"], []
        face = view.FaceView(faces.Script(lambda: faces.vm(row, window="large", link=link[0])), faces.Clock())
        face.setOutputReady(True)
        face.outputPictureRequested.connect(lambda *a: asked.append(a))
        self.show(face=lambda *_: face)
        self.assertEqual(asked, [("reply:1", 0)])
        face.outputPictureResult("reply:1", 0, None, "no_link")
        pump()
        self.assertEqual((asked, self.drawn()), ([("reply:1", 0)], ([], ["Bağlantı yok"])))
        for state in ("unreachable", "ok"):
            link[0] = state
            face.refresh()
            pump()
        self.assertEqual((asked, self.drawn()), ([("reply:1", 0)] * 2, ([], [])))
        face.outputPictureResult("reply:1", 0, self.ID)
        pump(40)
        self.assertEqual(self.drawn(), ([self.SOURCE], []))

    def test_a_picture_that_left_the_store_is_said_in_words(self):
        self.show(chip("a.svg"))
        self.assertEqual(self.answer(source="image://ciktilar/" + "d" * 32),
                         ([], ["Resim gösterilemiyor, indirebilirsin"]))
        self.assertTrue(self.warnings and all("d" * 32 in w for w in self.warnings), self.warnings)
        del self.warnings[:]                                           # Qt's own word about the missing picture
        reading._NOISE[:] = [n for n in reading._NOISE if "d" * 32 not in n]


class OutputChipSourceTests(unittest.TestCase):
    def test_contract_tokens_and_button_words(self):
        self.assertEqual(qml_contract.check_file(CHIP_QML), [])
        source = CHIP_QML.read_text(encoding="utf-8")
        code = re.sub(r"//.*", "", source)
        self.assertEqual(re.findall(r"^import .*", source, re.M), ["import QtQuick"])
        self.assertEqual(re.findall(r'label: "([^"]*)"', code), ["Aç", "İndir", "Klasörde göster"])
        self.assertLessEqual(set(re.findall(r"\bt\.([a-z]\w+)", code)), set(face_tokens.as_qml_dict()))
        self.assertLessEqual(set(re.findall(r"(?<![\w.#])\d+(?:\.\d+)?", code)), {"0", "1", "2"})
        self.assertNotRegex(code, r"#[0-9A-Fa-f]{3,8}\b|Timer|Animation|Behavior")
        self.assertEqual(set(re.findall(r"face\.(\w+)\(", code)), {"outputOpen", "outputSave", "outputPictureAsk", "outputPlace"})
        self.assertEqual(code.count("Text {"), code.count("textFormat: Text.PlainText"))


if __name__ == "__main__":
    unittest.main()
