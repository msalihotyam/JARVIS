"""MOTIONCARD1: approval card, view card, notice and draft chip arrive softly, once, and nothing waits for it.

The real QML files stand in a small window (HARNESS) with the hosts of the app: a Loader for a card and a notice,
a Repeater for chips. "Slow" means the duration tokens at SLOW ms; a running arrival is always SEEN before the
test goes on, so no assert depends on machine load. One QML warning fails a test.
"""

import os
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_CONTROLS_STYLE", "Basic")

from PySide6.QtCore import Property, QCoreApplication, QEvent, QObject, QPointF, Qt, QUrl, Signal, Slot
from PySide6.QtQml import QQmlApplicationEngine, QQmlEngine, QQmlExpression
from PySide6.QtQuick import QQuickItem  # noqa: F401  gives the window and its items their Qt Quick type
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

import jarvis.face.view  # noqa: F401  registers the Theme singleton
from jarvis.face import tokens

_APP = QApplication.instance() or QApplication([])
QML_DIR = Path(__file__).resolve().parents[1] / "jarvis" / "face" / "qml"
SLOW = 2000
WAIT_S = 20.0
REST = (1.0, 1.0, 0.0, 0.0)
HARNESS = b"""
import QtQuick
import JarvisFace
Window {
    id: win
    width: 760; height: 900; visible: true
    property bool reducedMotion: false
    property var card: null
    property var notice: null
    property var chips: []
    property bool draft: true
    property string probeKey: ""
    function keys() { return Object.keys(Theme.arrivals).join("\\n") }
    function claimFirst(key) { return Theme.claimArrival(key) }
    Loader { x: 20; y: 20; active: !!win.card; sourceComponent: ApprovalCard { width: 700; card: win.card } }
    Loader { x: 20; y: 360; active: !!win.notice; sourceComponent: NoticeBar { width: 700; notice: win.notice } }
    Row {
        x: 20; y: 450; spacing: 8
        Repeater { model: win.chips; AttachChip { required property var modelData; item: modelData; draft: win.draft } }
    }
    HoloCard { x: 20; y: 520 }
    Arrive { objectName: "loose"; once: win.probeKey }
}
"""
PLAIN = HARNESS.replace(b"property bool reducedMotion: false", b"")   # a window that does not say it
CARD = {"cardId": "c1", "title": "Klas\u00f6r\u00fc temizle", "body": "Eski yedekler silinecek.", "classLabel": "Plan",
        "waiting": True, "leftLabel": "04:59", "canDecide": True, "lockNote": "", "basisAvailable": True,
        "resultLabel": ""}
# Real turns: two rows of the conversation, each with its own notice.
TURNS = HARNESS.replace(b"    HoloCard { x: 20; y: 520 }", b"""
    property var rows: []
    Column {
        Repeater { model: win.rows; SalihTurn { required property var modelData; width: 700; entryId: modelData } }
        Repeater { model: win.rows; JarvisTurn { required property var modelData; width: 700; entryId: "j" + modelData } }
    }""")
CHIPS_ONLY = HARNESS.replace(b"    HoloCard { x: 20; y: 520 }", b"")        # every other picture needs space_4
# What a listener sees, and what a second caller gets, in the moment the helper turns active.
WATCHED = HARNESS.replace(b"Arrive { objectName: \"loose\"; once: win.probeKey }", b"""
    property var seen: []
    Item { id: box }
    Arrive {
        objectName: "loose"; target: box; once: win.probeKey
        onRunningChanged: if (running) win.seen = win.seen.concat([win.keys(), String(win.claimFirst(win.probeKey))])
    }""")
SECRET = {"kind": "secret", "strong": "Kod", "text": "Tek sefer", "mono": "S3CRET-77", "tail": "sakla"}
DECIDED = dict(CARD, waiting=False, canDecide=False, leftLabel="", resultLabel="Onayland\u0131")
NOTICE = {"kind": "error", "strong": "Ses yok.", "text": "Mikrofon bulunamad\u0131.", "actionLabel": "Yeniden dene",
          "actionId": "retry"}
CHIP = {"attachmentId": "a1", "name": "rapor.pdf", "size": "1 MB", "kind": "file", "origin": "pc", "phone": ""}
VIEW = {"kind": "text", "title": "Not", "text": "Bir sat\u0131r."}
HELPERS = ("cardArrive", "cardSlide", "noticeArrive", "chipArrive", "holoArrive")
PICTURES = {"cardArrive": "approvalCard", "noticeArrive": "noticeBar", "chipArrive": "attachChip",
            "holoArrive": "holoCard"}


class Face(QObject):
    """The fake `face`: tokens, the view, and every slot recorded in `calls`."""

    tokensChanged = Signal()
    holoViewChanged = Signal()
    noticesChanged = Signal()

    def __init__(self, values: dict) -> None:
        super().__init__()
        self.values, self.view, self.calls = values, None, []
        self.by_entry: dict = {}

    def put(self, **changes) -> None:
        self.values = {**self.values, **changes}
        self.tokensChanged.emit()

    def show(self, view) -> None:
        self.view = view
        self.holoViewChanged.emit()

    tokens = Property("QVariantMap", lambda self: self.values, notify=tokensChanged)
    holoView = Property("QVariant", lambda self: self.view, notify=holoViewChanged)
    notices = Property("QVariantMap", lambda self: self.by_entry, notify=noticesChanged)
    phoneReady = Property(bool, lambda self: True, constant=True)

    @Slot(str, str)
    def cardTap(self, card, choice):
        self.calls.append((choice, card))

    @Slot(str)
    def cardBasis(self, card):
        self.calls.append(("basis", card))

    @Slot(str)
    def noticeAction(self, action):
        self.calls.append(("notice", action))

    @Slot(str)
    def detach(self, item):
        self.calls.append(("detach", item))

    @Slot(str)
    def sendToPhone(self, item):
        self.calls.append(("phone", item))

    @Slot()
    def holoClose(self):
        self.calls.append(("holoClose",))
        self.show(None)


class MotionCard(unittest.TestCase):
    def open(self, source: bytes = HARNESS, without: str = "", **changes) -> None:
        values = {**tokens.as_qml_dict(), **changes}
        self.face = Face({name: value for name, value in values.items() if name != without})
        self.engine = engine = QQmlApplicationEngine()
        warnings: list = []
        engine.warnings.connect(lambda found: warnings.extend(w.toString() for w in found))
        engine.rootContext().setContextProperty("face", self.face)
        engine.loadData(source, QUrl.fromLocalFile(str(QML_DIR / "_motion_card_harness.qml")))
        self.assertEqual([], warnings)
        self.win = engine.rootObjects()[0]

        def close(win=self.win, _alive=self.face) -> None:                    # a test may open two windows
            win.close()
            engine.deleteLater()
            QCoreApplication.sendPostedEvents(engine, QEvent.Type.DeferredDelete)
            self.assertEqual([], warnings)
        self.addCleanup(close)
        self.assertTrue(QTest.qWaitForWindowExposed(self.win))

    def slow(self, source: bytes = HARNESS) -> None:
        self.open(source, motion_medium=SLOW, motion_out=SLOW)

    # -- the four things of this slice: each opens and closes the way its host does it -----------------------
    def put(self, **values) -> None:
        for name, value in values.items():
            if name == "view":
                self.face.show(value)
            else:
                self.win.setProperty(name, value)
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)    # a Loader drops its item later

    def all_open(self) -> None:
        self.put(card=CARD, notice=NOTICE, chips=[CHIP], view=VIEW)

    def all_closed(self) -> None:
        self.put(card=None, notice=None, chips=[], view=None)
        for name in HELPERS:
            self.assertIsNone(self.found(name), name)

    def items(self, root=None):
        for item in (root or self.win.contentItem()).childItems():
            yield item
            yield from self.items(item)

    def found(self, name: str):
        for item in [self.win.contentItem(), *self.items()]:
            if item.objectName() == name:
                return item
            for child in item.children():                                      # a helper is no picture
                if child.objectName() == name:
                    return child
        return None

    def find(self, name: str):
        item = self.found(name)
        self.assertIsNotNone(item, name)
        return item

    def ran(self, helper) -> bool:
        runs = [o for o in helper.findChildren(QObject) if o.inherits("QQuickNumberAnimation")]
        self.assertEqual(1, len(runs))
        return bool(helper.property("running") or runs[0].property("running"))

    def running(self) -> set:
        return {name for name in HELPERS if self.found(name) and self.ran(self.found(name))}

    def picture(self, name: str) -> tuple:
        item = self.find(name)
        shift = item.findChild(QObject, "motionShift", Qt.FindChildOption.FindDirectChildrenOnly)
        return (item.property("opacity"), item.property("scale"),
                *((shift.property("x"), shift.property("y")) if shift else (0.0, 0.0)))

    def at_rest(self) -> None:
        self.assertEqual(set(), self.running())
        for name in PICTURES:
            if self.found(name):
                self.assertEqual(REST, self.picture(PICTURES[name]), name)

    def until(self, test, what: str) -> None:
        end = time.monotonic() + WAIT_S                                       # a bound only, never the result
        while not test():
            if time.monotonic() > end:
                self.fail(f"not reached: {what}")
            QTest.qWait(5)

    def half(self, *names) -> None:
        for name in names:
            helper = self.find(name)
            self.until(lambda h=helper: 0 < h.property("progress") < 1 and h.property("running"), f"half {name}")

    def scene(self) -> dict:
        focus = self.win.activeFocusItem()
        out = {"focus": focus.objectName() if focus else None}
        for n, item in enumerate(self.items()):
            name = f"{n}:{item.objectName()}"
            for key in ("visible", "enabled", "opacity", "scale", "x", "y", "width", "height", "contentY", "text"):
                out[f"{name}.{key}"] = item.property(key)
            at = item.mapToScene(QPointF(0, 0))
            out[f"{name}.scene"] = (at.x(), at.y())
        return out

    def centre(self, name: str) -> QPointF:
        item = self.find(name)
        return item.mapToScene(QPointF(item.width() / 2, item.height() / 2))

    def click(self, name: str, at: QPointF | None = None) -> None:
        self.assertIsNotNone(self.found(name), name)
        QTest.mouseClick(self.win, Qt.MouseButton.LeftButton, pos=(at or self.centre(name)).toPoint())

    def js(self, code: str):
        expression = QQmlExpression(QQmlEngine.contextForObject(self.win), self.win, code)
        value = expression.evaluate()
        self.assertFalse(expression.hasError(), code)
        return value[0] if isinstance(value, tuple) else value

    def keys(self) -> list:
        return sorted(filter(None, self.js("keys()").split("\n")))

    # -- nothing plays ---------------------------------------------------------------------------------------
    def test_rebuilt_card_plays_nothing(self) -> None:
        self.slow()
        self.put(card=CARD, notice=NOTICE, chips=[CHIP])
        self.assertEqual({"cardArrive", "cardSlide", "noticeArrive", "chipArrive"}, self.running())
        for _round in range(2):                                               # closed and built again, twice
            self.all_closed()
            self.put(card=CARD, notice=NOTICE, chips=[CHIP])
            self.at_rest()
        self.put(card=dict(CARD, leftLabel="04:58"))                          # a refresh of the living card
        self.at_rest()
        self.put(card=dict(CARD, cardId="c2"))                                # another card in the same place
        self.assertEqual({"cardArrive", "cardSlide"}, self.running())
        self.put(card=None)
        self.put(card=dict(CARD, cardId="c2"))
        self.at_rest()
        self.put(card=CARD)                                                   # back to the first one
        self.at_rest()

    def test_second_chip_moves_alone(self) -> None:
        self.slow()
        self.put(chips=[CHIP])
        self.put(chips=[CHIP, dict(CHIP, attachmentId="a2")])                 # the model rebuilds every chip
        old, new = [i for i in self.items() if i.objectName() == "attachChip"]
        moves = [self.ran(next(c for c in i.children() if c.objectName() == "chipArrive")) for i in (old, new)]
        self.assertEqual([False, True], moves)

    def test_decided_card_and_sent_chip_stand_still(self) -> None:
        self.slow()
        self.win.setProperty("draft", False)
        self.put(card=DECIDED, chips=[CHIP])
        self.at_rest()
        self.assertEqual([], self.keys())

    def test_record_without_a_key_plays_nothing(self) -> None:
        for bad in ("", None, 7, ["x"]):
            with self.subTest(bad=bad):
                self.slow()
                self.put(card=dict(CARD, cardId=bad), chips=[dict(CHIP, attachmentId=bad)],
                         notice={"kind": "info", "strong": bad if bad != 7 else "", "text": ""})
                self.at_rest()
                self.assertEqual([], self.keys())

    def test_off_plays_nothing(self) -> None:
        for source, reduced, zero in ((HARNESS, True, False), (PLAIN, False, False), (HARNESS, False, True)):
            with self.subTest(reduced=reduced, zero=zero, plain=source is PLAIN):
                self.open(source, motion_medium=0 if zero else SLOW, motion_out=0 if zero else SLOW)
                if reduced:
                    self.win.setProperty("reducedMotion", True)
                for _round in range(2):
                    self.all_open()
                    self.at_rest()
                    self.all_closed()

    def test_card_seen_without_motion_is_not_played_later(self) -> None:
        self.slow()
        self.win.setProperty("reducedMotion", True)
        self.put(card=CARD)
        self.put(card=None)
        self.win.setProperty("reducedMotion", False)
        self.put(card=CARD)
        self.at_rest()

    def test_key_is_claimed_once_and_only_by_an_item_in_a_window(self) -> None:
        self.slow()
        self.win.setProperty("probeKey", "x")                                 # a helper with no target
        self.assertEqual([], self.keys())
        self.assertEqual([True, False], [self.js("claimFirst('card:c1')"), self.js("claimFirst('card:c1')")])
        self.put(card=CARD)                                                   # another caller was first
        self.assertEqual({"cardSlide"}, self.running())
        self.slow(PLAIN)                                                      # a window that has no motion at all
        self.put(card=CARD)
        self.assertEqual([], self.keys())

    def test_secret_of_a_notice_is_never_kept_in_a_key(self) -> None:
        self.slow()
        self.put(notice={"kind": "secret", "strong": "Kod", "text": "Tek sefer", "mono": "S3CRET-77", "tail": "sakla"})
        self.assertEqual({"noticeArrive"}, self.running())
        self.assertEqual(["notice:secret|Kod|Tek sefer|sakla|"], self.keys())
        self.assertNotIn("S3CRET-77", self.js("keys()"))

    def test_replaced_record_claims_only_whole_keys(self) -> None:
        self.slow()
        self.put(card=DECIDED, notice=NOTICE)
        self.put(card=dict(CARD, cardId="c2"),                                # the same items get other records
                 notice={"kind": "info", "strong": "Kay\u0131t", "text": "tamam", "tail": "x", "actionId": "open"},
                 chips=[CHIP])
        self.assertEqual(["card:c2", "chip:a1", "notice:error|Ses yok.|Mikrofon bulunamad\u0131.||retry",
                          "notice:info|Kay\u0131t|tamam||open", "request:c2"], self.keys())
        self.put(card=None, notice=None, chips=[])
        self.put(notice=NOTICE)                                               # seen before: replaced back, no motion
        self.put(notice={"kind": "info", "strong": "Kay\u0131t", "text": "tamam", "actionId": "open"})
        self.assertEqual(set(), self.running())

    # -- PK3MOTCARD1 -----------------------------------------------------------------------------------------
    def notices(self) -> list:
        """Whether each notice on the screen moves, from the first row to the last."""
        bars = [i for i in self.items() if i.objectName() == "noticeBar"]
        return [self.ran(next(c for c in bar.children() if c.objectName() == "noticeArrive")) for bar in bars]

    def test_f1_second_notice_with_the_same_words_moves_too(self) -> None:
        self.slow(TURNS)
        self.face.by_entry = dict.fromkeys(("e1", "e2", "je1", "je2"), SECRET)
        self.put(rows=["e1"])
        self.assertEqual([True, True], self.notices())                        # one in each kind of turn
        self.put(rows=["e1", "e2"])                                        # the model rebuilds every row
        self.assertEqual([False, True, False, True], self.notices())
        self.assertEqual(4, len(self.keys()))

    def test_neg_f1_rebuilt_notice_of_an_entry_stands_still_and_keeps_no_secret(self) -> None:
        self.slow(TURNS)
        self.face.by_entry = dict.fromkeys(("e1", "e2", "je1", "je2"), SECRET)
        for want in (True, False, False):
            self.put(rows=["e1", "e2"])
            self.assertEqual([want] * 4, self.notices())
            self.put(rows=[])
        self.assertNotIn("S3CRET-77", self.js("keys()"))

    def test_neg_f1_entry_id_alone_makes_no_key(self) -> None:
        self.slow(TURNS)
        self.face.by_entry = dict.fromkeys(("e1", "je1"), {"kind": "info", "strong": "", "text": ""})
        self.put(rows=["e1"])
        self.assertEqual([False, False], self.notices())
        self.assertEqual([], self.keys())

    def test_f2_record_replaced_half_way_starts_again(self) -> None:
        self.slow()
        self.put(notice=NOTICE)
        helper = self.find("noticeArrive")
        self.until(lambda: 0.2 < helper.property("progress") < 1, "a part of the first arrival")
        self.put(notice=dict(NOTICE, text="b"))
        self.assertEqual({"noticeArrive"}, self.running())
        self.assertEqual(0, helper.property("progress"))                      # no frame has passed since
        opacity, _scale, _x, y = self.picture("noticeBar")
        self.assertAlmostEqual(2 / 3, opacity)
        self.assertEqual(self.face.values["space_8"], y)
        self.until(lambda: not self.running(), "the end")
        self.at_rest()

    def test_neg_f2_record_replaced_half_way_by_a_seen_one_stands_whole(self) -> None:
        self.slow()
        self.put(notice=NOTICE)
        self.put(notice=dict(NOTICE, text="b"))
        self.half("noticeArrive")
        self.put(notice=NOTICE)
        self.at_rest()

    def test_f6_chip_arrives_without_the_space_4_token(self) -> None:
        self.open(CHIPS_ONLY, without="space_4", motion_medium=SLOW, motion_out=SLOW)
        self.assertNotIn("space_4", self.face.values)
        self.put(chips=[CHIP])
        self.assertEqual({"chipArrive"}, self.running())
        self.assertEqual(0, self.find("chipArrive").property("dy"))
        self.assertEqual(0, self.picture("attachChip")[3])                    # a warning fails the test at its end

    def test_f7_key_is_held_when_the_helper_first_turns_active(self) -> None:
        self.slow(WATCHED)
        self.win.setProperty("probeKey", "x")
        self.assertEqual("x|false", self.js("seen.join('|')"))                # held, and a second caller is refused

    # -- nothing waits ---------------------------------------------------------------------------------------
    def test_approve_click_in_the_first_frame_reaches_the_service(self) -> None:
        for name, call in (("cardApprove", ("approve", "c1")), ("cardReject", ("reject", "c1")),
                           ("cardBasis", ("basis", "c1"))):
            with self.subTest(name):
                self.open(motion_medium=0, motion_out=0)
                self.put(card=CARD)
                QTest.qWait(30)
                final, size = self.centre(name), (self.find(name).width(), self.find(name).height())
                self.slow()
                self.put(card=CARD)
                self.assertEqual({"cardArrive", "cardSlide"}, self.running())
                self.assertGreaterEqual(self.picture("approvalCard")[0], 0.6)
                self.assertTrue(self.find(name).isEnabled() and self.find(name).isVisible())
                self.assertEqual((final, size), (self.centre(name), (self.find(name).width(), self.find(name).height())))
                self.click(name, final)
                self.assertEqual([call], self.face.calls)
                self.assertEqual({"cardArrive", "cardSlide"}, self.running())  # the picture was still on its way

    def test_no_action_waits_for_the_motion(self) -> None:
        self.slow()
        for names, name, call, again in (
                (("noticeArrive",), "noticeActionArea", ("notice", "retry"), {"notice": dict(NOTICE, text="b")}),
                (("chipArrive",), "chipRemove", ("detach", "a1"), {"chips": [dict(CHIP, attachmentId="a2")]}),
                (("holoArrive",), "holoClose", ("holoClose",), {})):
            with self.subTest(name):
                self.all_closed()
                self.all_open() if not again else self.put(**{k: NOTICE if k == "notice" else [CHIP] for k in again})
                self.assertLessEqual(set(names), self.running())
                self.click(name)
                self.assertEqual([call], self.face.calls)
                self.face.calls.clear()
        self.all_closed()
        self.put(view=VIEW)                                                   # Escape, second opening
        self.assertEqual({"holoArrive"}, self.running())
        self.assertEqual("holoCard", self.win.activeFocusItem().objectName())
        QTest.keyClick(self.win, Qt.Key.Key_Escape)
        self.assertEqual([("holoClose",)], self.face.calls)
        self.assertEqual(0, self.find("holoRoot").property("height"))         # gone in the same turn
        self.face.calls.clear()
        self.win.setProperty("draft", False)
        self.put(chips=[CHIP])
        self.click("chipPhone")
        self.assertEqual([("phone", "a1")], self.face.calls)

    def test_card_status_is_never_behind(self) -> None:
        self.slow()
        self.put(card=CARD)
        self.half("cardArrive", "cardSlide")
        self.put(card=DECIDED)                                                # decided while it still comes in
        self.assertEqual("Onayland\u0131", self.find("cardResult").property("text"))
        self.assertTrue(self.find("cardResult").isVisible())
        self.assertEqual([None, None], [self.found("cardApprove"), self.found("cardReject")])
        self.assertGreaterEqual(self.picture("approvalCard")[0], 0.6)
        self.put(card=dict(CARD, canDecide=False, lockNote="Kilitli"))
        self.assertEqual("Kilitli", self.find("cardLockNote").property("text"))
        self.assertIsNone(self.found("cardApprove"))
        self.put(card=CARD)
        self.assertTrue(self.find("cardApprove").isVisible())

    def test_notice_text_is_there_in_the_first_frame(self) -> None:
        self.slow()
        for text in ("Mikrofon bulunamad\u0131.", "Ba\u015fka bir hata."):    # the second replaces the living one
            self.put(notice=dict(NOTICE, text=text))
            self.assertEqual({"noticeArrive"}, self.running())
            self.assertEqual(text, self.find("noticeText").property("text"))
            self.assertTrue(self.find("noticeText").isVisible() and self.find("noticeAction").isVisible())
            self.assertGreaterEqual(self.picture("noticeBar")[0], 0.6)

    # -- the end ---------------------------------------------------------------------------------------------
    def test_cards_same_end_with_and_without_motion(self) -> None:
        ends = []
        for changes in ({"motion_medium": 0, "motion_out": 0}, {}):
            self.open(**changes)
            for _round in range(2):
                self.all_open()
                if changes:
                    self.assertEqual(set(), self.running())
                elif not _round:
                    self.assertEqual(set(HELPERS), self.running())
                self.until(lambda: not self.running(), "the end")
                QTest.qWait(30)
                self.at_rest()
                ends.append(self.scene())
                self.all_closed()
        for other in ends[1:]:
            self.assertEqual(ends[0], other)

    def test_half_way_and_hidden_or_switched_off_ends_whole(self) -> None:
        for how in ("hide", "reduced", "zero"):
            with self.subTest(how):
                self.slow()
                self.all_open()
                self.half(*HELPERS)
                self.assertNotEqual(REST, self.picture("noticeBar"))
                if how == "hide":
                    self.win.hide()
                elif how == "reduced":
                    self.win.setProperty("reducedMotion", True)
                else:
                    self.face.put(motion_medium=0, motion_out=0)
                self.at_rest()
                self.put(card=dict(CARD, cardId="c9"), notice=dict(NOTICE, text="yeni"))
                self.at_rest()                                                # and nothing starts there

    def test_first_picture_comes_from_its_side_and_distance(self) -> None:
        self.slow()
        self.all_open()
        t = self.face.values
        for picture, opacity, dy in (("approvalCard", 2 / 3, 0), ("noticeBar", 2 / 3, t["space_8"]),
                                     ("attachChip", 0, t["space_4"]), ("holoCard", 0, t["space_8"])):
            got = self.picture(picture)
            for want, value in zip((opacity, 1, 0, dy), got, strict=True):
                self.assertAlmostEqual(want, value, delta=0.05 * max(1, abs(want)), msg=picture)


if __name__ == "__main__":
    unittest.main()
