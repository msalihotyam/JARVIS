"""MOTIONMSG1: the sent message slides into place, "En sona git" glides, the action row fades; a reply never moves.

The real ReadingView in a real Window against a fake `face` with the real tokens. The negatives come first. Half-way
states use a 2000 ms token and wait until the motion is SEEN; nothing asserts on elapsed time.
"""
from __future__ import annotations

import os
import time
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_CONTROLS_STYLE", "Basic")

from PySide6.QtCore import (Property, QCoreApplication, QEvent, QModelIndex, QObject, QPoint, QPointF, Qt,  # noqa: E402
                            QUrl, Signal, Slot)
from PySide6.QtQml import QQmlApplicationEngine, QQmlExpression  # noqa: E402
from PySide6.QtQuick import QQuickItem  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402

from jarvis.face import tokens, view  # noqa: E402
from tests import test_face_reading_qml as reading  # noqa: E402
from tests import test_face_view as faces  # noqa: E402
from tests.test_face_reading_qml import chat, jarvis, para, salih, walk  # noqa: E402

SLOW, WAIT_S = 2000, 20.0
ON = {k: v for k, v in tokens.as_qml_dict().items() if k in ("motion_fast", "motion_medium", "motion_out")}
OFF = dict.fromkeys(ON, 0)
REST = (1.0, 1.0, 0.0, 0.0)                       # opacity, scale, x and y offset
EARLIER = {"entryId": "earlier", "kind": "earlier", "who": "", "blocks": []}
HARNESS = b"""import QtQuick
Window {
    width: 900; height: 700; visible: true
    property bool reducedMotion: false
    ReadingView { objectName: "root"; anchors.fill: parent }
}"""


class Rows(reading.Rows):
    def insert(self, at: int, *rows: dict) -> None:   # one signal for the whole run, as view.py sends it
        self.beginInsertRows(QModelIndex(), at, at + len(rows) - 1)
        self._rows[at:at] = [dict(r) for r in rows]
        self.endInsertRows()

    def add(self, *rows: dict) -> None:
        self.insert(len(self._rows), *rows)

    def cut(self, first: int, last: int) -> None:
        self.beginRemoveRows(QModelIndex(), first, last)
        del self._rows[first:last + 1]
        self.endRemoveRows()


class Face(QObject):
    """The part of `face` the reading view needs, with tokens that can change (reading.Face has constant ones)."""

    tokensChanged = Signal()
    newerChanged = Signal()

    def __init__(self, rows, **changes):
        super().__init__()
        self._values, self._newer, self._rows, self.calls = {**tokens.as_qml_dict(), **changes}, 0, rows, []

    def put(self, **changes):
        self._values = {**self._values, **changes}
        self.tokensChanged.emit()

    def page(self, newer):
        self._newer = newer
        self.newerChanged.emit()

    tokens = Property("QVariantMap", lambda self: self._values, notify=tokensChanged)
    newer = Property(int, lambda self: self._newer, notify=newerChanged)
    rows = Property(QObject, lambda self: self._rows, constant=True)
    composer = Property("QVariantMap", lambda self: dict(reading.COMPOSER), constant=True)
    link = Property(str, lambda self: "ok", constant=True)
    talkAvailable = Property(bool, lambda self: False, constant=True)
    readAloudAvailable = Property(bool, lambda self: True, constant=True)

    @Slot(str)
    def speakEntry(self, entry):
        self.calls.append(("speakEntry", entry))

    @Slot(str)
    def copyText(self, entry):
        self.calls.append(("copyText", entry))


class MessageMotion(unittest.TestCase):
    def open(self, rows=(), face=None, **changes):
        self.rows, self.alive = Rows(rows), []
        self.face = face or Face(self.rows, **changes)
        warnings: list = []
        engine = self.engine = QQmlApplicationEngine()
        engine.warnings.connect(lambda ws: warnings.extend(w.toString() for w in ws))
        engine.rootContext().setContextProperty("face", self.face)
        engine.loadData(HARNESS, QUrl.fromLocalFile(str(reading.QML / "_motion_msg_harness.qml")))
        self.assertEqual([], warnings)
        self.win = engine.rootObjects()[0]

        def close(win=self.win, _alive=(self.face, self.rows)):
            win.close()
            engine.deleteLater()
            QCoreApplication.sendPostedEvents(engine, QEvent.Type.DeferredDelete)
            self.assertEqual([], [str(w)[:200] for w in warnings])
        self.addCleanup(close)
        self.assertTrue(QTest.qWaitForWindowExposed(self.win))
        self.move(QPoint(1, 1))                   # every window starts with the pointer at one place: no old hover
        self.root = self.win.findChild(QQuickItem, "root")
        self.flick = self.named("readingList")
        self.settled()

    def until(self, test, what):
        end = time.monotonic() + WAIT_S
        while not test():
            if time.monotonic() > end:
                self.fail(f"not reached: {what}")
            QTest.qWait(5)

    def named(self, name, under=None):
        found = [i for i in walk(under or self.win.contentItem()) if i.objectName() == name]
        self.assertEqual(1, len(found), name)
        return found[0]

    def row(self, eid):
        found = [i for i in walk(self.flick) if i.objectName() == "readingRow" and i.property("entryId") == eid
                 and i.isVisible()]
        return found[0] if found else None

    def motions(self, under, *names):
        found = [(i, h) for i in walk(under) for n in names
                 for h in i.findChildren(QObject, n, Qt.FindChildOption.FindDirectChildrenOnly)]
        self.alive += found                       # PySide drops a child's wrapper together with its parent's
        return [h for _i, h in found]

    def helper(self, name, under):
        found = self.motions(under, name)
        self.assertEqual(1, len(found), name)
        return found[0]

    def slide(self, eid):
        self.until(lambda: self.row(eid) is not None, eid)
        return self.helper("salihSlide", self.row(eid))

    def helpers(self):
        return self.motions(self.win.contentItem(), "salihSlide", "actionsIn", "actionsOut", "endGlide")

    def moving(self):
        return [h.objectName() for h in self.helpers() if h.property("running")]

    def settled(self):                            # no motion, and the deferred follow has run
        QTest.qWait(30)
        self.until(lambda: not self.moving(), "rest")

    def half(self, helper):
        self.until(lambda: 0 < helper.property("progress") < 1 and helper.property("running"), "half way")

    def picture(self, item):
        s = item.findChild(QObject, "motionShift", Qt.FindChildOption.FindDirectChildrenOnly)
        return (item.opacity(), item.scale(), s.property("x") if s else 0.0, s.property("y") if s else 0.0)

    def turn(self, eid):                          # the drawn message inside its row
        return self.helper("salihSlide", self.row(eid)).property("target")

    def at_end(self):
        return self.root.property("following") and self.flick.property("atYEnd")

    def plays_nothing(self, *eids):               # the rows are there and none of them ever started
        self.until(lambda: all(self.row(e) is not None for e in eids), "rows")
        QTest.qWait(30)
        for h in self.helpers():
            self.assertEqual((False, 0.0), (h.property("running"), h.property("progress")), h.objectName())

    def point(self, item):
        c = item.mapToScene(QPointF(item.width() / 2, item.height() / 2))
        return QPoint(int(c.x()), int(c.y()))

    def move(self, point):
        QTest.mouseMove(self.win, point)

    def click(self, item):                        # no wait at all after the click
        QTest.mouseClick(self.win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, self.point(item))

    def scroll_up(self):
        self.flick.setProperty("contentY", self.flick.property("originY"))
        self.assertFalse(self.root.property("following"))

    def scene(self):                              # contentY from the list's origin: that origin is Qt's own estimate
        focus = self.win.activeFocusItem()
        items = []
        for i in walk(self.root):
            if i.objectName() and i.objectName() != "readingRow" or i.property("entryId"):
                p = i.mapToScene(QPointF(0, 0))
                items.append((i.objectName(), i.isVisible(), i.isEnabled(), i.opacity(), i.scale(),
                              round(p.x(), 3), round(p.y(), 3), round(i.width(), 3), round(i.height(), 3)))
        return {"items": sorted(items), "focus": focus.objectName() if focus else None,
                "fromTop": self.flick.property("contentY") - self.flick.property("originY"), "following": self.root.property("following")}

    def same(self, act, rows):
        """The end state of act() with real tokens and with the motion off."""
        found = []
        for changes in ({}, OFF):
            self.open(rows, **changes)
            act()
            self.settled()
            found.append(self.scene())
        self.assertEqual(found[0]["fromTop"], found[1]["fromTop"])
        for a, b in zip(found[0]["items"], found[1]["items"], strict=True):
            self.assertEqual(a, b)
        self.assertEqual({k: v for k, v in found[0].items() if k != "items"},
                         {k: v for k, v in found[1].items() if k != "items"})

    # -- negatives: what never moves -----------------------------------------------------------------------------

    def test_first_load_plays_nothing(self):
        self.open(chat(4), motion_medium=SLOW)
        self.plays_nothing("s2", "j3")
        self.rows.reset([salih("only", "tek")])
        self.plays_nothing("only")
        self.rows.reset([])                       # an empty topic, then its rows in one run
        self.rows.add(salih("n1", "bir"))
        self.plays_nothing("n1")
        self.rows.reset([])
        self.rows.add(salih("n1", "bir"), jarvis("n2", [para("iki")]))
        self.plays_nothing("n1", "n2")

    def test_topic_change_plays_nothing(self):
        for new in ([salih("n1", "bir")], [salih("n1", "bir"), jarvis("n2", [para("iki")])]):
            with self.subTest(rows=len(new)):     # the fold row survives the change: only it is left of the old topic
                self.open([EARLIER, *chat(4)], motion_medium=SLOW)
                self.rows.cut(1, 4)
                self.rows.add(*new)
                self.plays_nothing(*[r["entryId"] for r in new])

    def test_show_older_plays_nothing(self):
        self.open([EARLIER, salih("c", "c"), salih("d", "d")], motion_medium=SLOW)
        self.rows.insert(1, salih("b", "b"))      # an older row above the ones on screen
        self.plays_nothing("b", "c", "d")
        self.rows.insert(3, salih("b2", "b2"))    # and one between two real turns: not at the end, so not sent
        self.plays_nothing("b", "c", "b2", "d")
        self.face.page(1)                         # an older page is open; "Daha yeni" puts one row at its end
        self.rows.cut(1, 1)
        self.rows.add(salih("e", "e"))
        self.plays_nothing("c", "b2", "d", "e")

    def test_a_batch_plays_nothing(self):
        self.open(chat(2), motion_medium=SLOW)
        self.rows.add(salih("x", "x"), jarvis("y", [para("y")]), salih("z", "z"))
        self.plays_nothing("x", "y", "z")

    def test_reply_row_is_opaque_and_in_place_in_the_first_frame(self):
        self.open([salih("q", "soru")], motion_medium=SLOW, motion_fast=SLOW)
        for eid in ("r1", "r2"):
            self.rows.add(jarvis(eid, [para("ilk")]))
            self.flick.metaObject().invokeMethod(self.flick, "forceLayout")
            row = self.row(eid)                   # no event has run since the insert
            self.assertIsNotNone(row)
            for item in walk(row):
                if item.objectName() not in ("answerActions",):
                    self.assertEqual(REST[1:], self.picture(item)[1:], item.objectName())
                self.assertIsNone(item.findChild(QObject, "motionShift",
                                                 Qt.FindChildOption.FindDirectChildrenOnly))
            self.assertEqual(1.0, row.opacity())
            self.assertEqual([], self.moving())
            self.plays_nothing("q", eid)

    def test_a_row_sent_while_scrolled_up_does_not_play_later(self):
        for near in (False, True):                # near: the last turn is still on screen, so the new row is made at once
            with self.subTest(near=near):
                self.open(chat(8), motion_medium=SLOW)
                at = self.flick.property("contentY")
                self.scroll_up()
                if near:
                    self.flick.setProperty("contentY", at - 60)
                    self.assertFalse(self.root.property("following"))
                self.rows.add(salih("late", "geç"))
                QTest.qWait(30)
                self.root.metaObject().invokeMethod(self.root, "toEnd")
                self.plays_nothing("late")

    def test_a_row_made_again_by_scrolling_does_not_play_again(self):
        self.open(chat(8))
        self.rows.add(salih("new", "yeni"))
        self.assertTrue(self.slide("new").property("running"))
        self.settled()
        self.scroll_up()
        self.until(lambda: self.row("new") is None, "row dropped")
        self.face.put(motion_medium=SLOW)
        self.root.metaObject().invokeMethod(self.root, "toEnd")
        self.plays_nothing("new")

    def test_old_user_row_does_not_arrive(self):
        self.open(chat(30), motion_medium=SLOW)
        self.assertIsNone(self.row("s2"))         # far above: not made (s0 is, the list always keeps its current item)
        self.rows.add(salih("new", "yeni"))
        self.assertGreaterEqual(self.root.property("freshFrom"), 0)
        self.scroll_up()                          # same turn: the old rows are made while the new one is still fresh
        self.assertIsNotNone(self.row("s2"))
        self.plays_nothing("s0", "s2")

    def test_loaded_history_does_not_arrive(self):
        self.open([], motion_medium=SLOW)
        self.assertTrue(self.root.property("wasEmpty"))
        self.rows.add(salih("h1", "bir"), jarvis("h2", [para("iki")]))   # a history into a view that stood empty
        self.plays_nothing("h1", "h2")
        self.rows.cut(0, 1)                       # another topic: old rows out, its only row in, in one turn
        self.rows.add(salih("t1", "bir"))
        self.plays_nothing("t1")
        self.rows.reset([])                       # stood empty, then reset and filled at once
        self.settled()
        self.rows.reset([])
        self.rows.add(salih("r1", "bir"))
        self.plays_nothing("r1")

    def test_first_row_after_a_one_row_topic_was_filled_does_not_arrive(self):
        self.open([], motion_medium=SLOW)
        self.rows.add(jarvis("a", [para("bir")]))
        self.rows.cut(0, 0)                       # filled and emptied again in one turn: it did not stand empty
        self.rows.add(salih("b", "iki"))
        self.plays_nothing("b")

    def test_first_row_on_an_older_page_does_not_arrive(self):
        self.open([], motion_medium=SLOW)
        self.face.page(1)
        self.rows.add(salih("old", "eski"))
        self.plays_nothing("old")

    def test_no_motion_when_the_window_says_so_or_the_token_is_zero(self):
        for reduced, changes in ((True, {}), (False, OFF)):
            with self.subTest(reduced=reduced):
                self.open(chat(8), **changes)
                self.win.setProperty("reducedMotion", reduced)
                self.rows.add(salih("new", "yeni"))
                self.plays_nothing("new")
                self.assertEqual(REST, self.picture(self.turn("new")))
                self.assertTrue(self.at_end())

    # -- the sent message ----------------------------------------------------------------------------------------

    def test_only_a_new_salih_row_plays(self):
        self.open(chat(8))
        for n in range(2):                        # and once more: the second message is like the first
            self.face.put(motion_medium=SLOW)
            eid = f"new{n}"
            self.rows.add(salih(eid, "yeni"))
            slide = self.slide(eid)
            height = self.row(eid).height()
            self.half(slide)
            opacity, scale, x, y = self.picture(self.turn(eid))
            self.assertTrue(0 < opacity < 1 and scale == 1 and x == 0, (opacity, scale, x))
            self.assertTrue(0 < y < self.face.tokens["space_8"], y)      # from below, never further than 8 px
            self.assertEqual(height, self.row(eid).height())
            self.assertEqual(["salihSlide"], self.moving())
            self.assertTrue(self.at_end())
            self.face.put(**OFF)                  # off half way: at rest at once
            self.assertEqual([], self.moving())
            self.assertEqual(REST, self.picture(self.turn(eid)))
            self.assertEqual(height, self.row(eid).height())
            self.face.put(**ON)
            self.rows.add(jarvis(f"answer{n}", [para("cevap")]))
            self.settled()

    def test_first_message_arrives(self):
        self.open([], motion_medium=SLOW)
        for n in range(2):                        # a new chat, and one that has been emptied
            self.rows.add(salih(f"first{n}", "ilk"))
            self.half(self.slide(f"first{n}"))
            self.assertEqual(["salihSlide"], self.moving())
            self.assertTrue(self.at_end())
            self.rows.cut(0, 0) if n == 0 else self.rows.reset([])
            self.settled()
        self.rows.add(salih("again", "ilk"))      # and after a reset
        self.half(self.slide("again"))

    def test_a_note_right_after_the_message_does_not_stop_it(self):
        self.open(chat(2), motion_medium=SLOW)
        self.rows.add(salih("new", "yeni"), {**jarvis("note", [para("not")]), "who": "system"})
        self.half(self.slide("new"))
        self.assertEqual(["salihSlide"], self.moving())

    def test_send_reaches_the_service_before_the_motion(self):
        old = (faces.row(1, "Salih", "eski"), faces.row(2, text="cevap"))
        service = faces.Script(lambda: faces.vm(*old), lambda: faces.vm(*old, faces.row(3, "Salih", "selam")))
        real = view.FaceView(service, faces.Clock())
        real.setConnection("local", "")
        self.open(face=real)
        real.refresh()
        self.settled()
        real.textEdited("selam")
        real.send()
        self.assertEqual(1, len(service.sent))    # same turn, and nothing had to move first
        self.assertEqual([], self.moving())
        self.until(lambda: real.refresh() or self.row("3") is not None, "sent row")
        self.assertGreater(self.slide("3").property("progress") + self.slide("3").property("running"), 0)

    def test_reply_arriving_during_the_slide_ends_at_the_end(self):
        self.open(chat(8), motion_medium=SLOW)
        for n in range(2):
            self.rows.add(salih(f"q{n}", "soru"))
            slide = self.slide(f"q{n}")
            self.half(slide)
            self.rows.add(jarvis(f"a{n}", [para("uzun cevap " * 40)]))
            self.until(self.at_end, "end after the reply")
            self.until(lambda n=n: self.row(f"a{n}") is not None, "reply row")
            self.assertEqual(1.0, self.row(f"a{n}").opacity())
            self.assertEqual(["salihSlide"], self.moving())      # the reply neither moves nor stops the message
            self.rows.extend_last([para("uzun cevap " * 80)])
            self.until(self.at_end, "end after the longer reply")
            self.face.put(motion_medium=0)
            self.assertEqual(REST, self.picture(self.turn(f"q{n}")))
            self.assertTrue(self.at_end())
            self.face.put(motion_medium=SLOW)

    # -- "En sona git" -------------------------------------------------------------------------------------------

    def pill(self):
        self.scroll_up()
        self.rows.add(jarvis(f"p{self.rows.rowCount()}", [para("yeni cevap")]))
        self.until(lambda: self.named("newAnswerPillBody").isVisible(), "pill")
        QTest.qWait(30)
        return self.named("newAnswerPillBody")

    def test_go_to_end_keeps_following(self):
        self.open(chat(8), motion_medium=SLOW)
        glide = self.helper("endGlide", self.root)
        content = glide.property("target")
        for _ in range(2):
            self.click(self.pill())
            self.assertTrue(self.at_end())        # the list is at its end before the first frame of the glide
            self.assertTrue(glide.property("running"))
            at = self.flick.property("contentY")
            self.half(glide)
            opacity, scale, x, y = self.picture(content)
            self.assertEqual((1.0, 1.0, 0.0), (opacity, scale, x))        # the big tree is never faded
            self.assertTrue(0 < y < self.face.tokens["space_12"], y)
            self.assertEqual(at, self.flick.property("contentY"))
            self.rows.add(jarvis(f"more{self.rows.rowCount()}", [para("bir satır daha")]))
            self.until(self.at_end, "end with a new row")
            self.assertTrue(glide.property("running"))
            self.face.put(motion_medium=0)
            self.assertEqual(REST, self.picture(content))
            self.assertTrue(self.at_end())
            self.face.put(motion_medium=SLOW)

    def glide_half_way(self):
        self.open(chat(8), motion_medium=SLOW)
        self.click(self.pill())
        glide = self.helper("endGlide", self.root)
        self.half(glide)
        return glide, glide.property("target")

    def test_scroll_ends_glide(self):
        glide, content = self.glide_half_way()
        at = self.flick.property("contentY")
        where = self.point(self.flick)
        QTest.wheelEvent(self.win, QPointF(where), QPoint(0, 120))
        self.until(lambda: self.flick.property("contentY") < at, "the wheel scrolls")
        self.assertFalse(glide.property("running"))
        self.assertEqual(REST, self.picture(content))
        self.assertFalse(self.root.property("following"))

    def test_scroll_bar_press_ends_glide(self):
        glide, content = self.glide_half_way()
        bar = self.named("readingScroll")
        QTest.mousePress(self.win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, self.point(bar))
        self.assertTrue(bar.property("pressed"))
        self.assertFalse(glide.property("running"))
        self.assertEqual(REST, self.picture(content))
        QTest.mouseRelease(self.win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, self.point(bar))

    def test_quote_button_of_a_selection_made_during_the_glide_ends_at_its_line(self):
        self.open(chat(8), motion_medium=SLOW)
        self.click(self.pill())
        glide = self.helper("endGlide", self.root)
        edit = [i for i in walk(self.flick) if i.objectName() == "runText" and i.isVisible()][-1]
        button = self.named("quoteButton")

        def select(end):
            QQmlExpression(self.engine.rootContext(), edit, f"forceActiveFocus(), select(0, {end})").evaluate()
            self.assertEqual(end, len(edit.property("selectedText")))
        self.half(glide)
        select(4)
        self.face.put(motion_medium=0)
        self.assertFalse(glide.property("running"))
        after = button.y()
        select(5)                                 # a new selection at rest reads the true place of the line
        self.assertGreater(after, 0)
        self.assertAlmostEqual(button.y(), after, delta=0.01)

    # -- the action row ------------------------------------------------------------------------------------------

    def answer(self, **changes):
        self.open([salih("q", "soru"), jarvis("a", [para("cevap")])], **changes)
        self.move(QPoint(1, 1))
        self.settled()
        row = self.row("a")
        return (row, self.named("answerActions", row), self.named("answerActionsFade", row),
                self.helper("actionsIn", row), self.helper("actionsOut", row))

    def test_action_row_fades_both_ways_and_turns_back_half_way(self):
        row, actions, fade, into, out = self.answer(motion_fast=SLOW)
        height = row.height()
        for _ in range(2):
            self.move(self.point(row))
            self.assertTrue(actions.isEnabled())
            self.half(into)
            before = fade.opacity()
            self.assertEqual(1.0, actions.opacity())
            self.assertTrue(0 < before < 1, before)
            self.move(QPoint(1, 1))               # turns back from where it is
            self.assertFalse(actions.isEnabled())
            self.assertLessEqual(fade.opacity(), before + 0.01)
            self.half(out)
            self.assertEqual(1.0, actions.opacity())        # the row is still drawn while its wrapper fades
            self.move(self.point(row))            # and once more
            self.half(into)
            self.assertEqual((1.0, 0.0, 0.0), self.picture(fade)[1:])
            self.assertEqual(height, row.height())
            self.move(QPoint(1, 1))
            self.half(out)
            self.face.put(motion_fast=0)
            self.assertEqual([], self.moving())
            self.assertEqual((0.0, REST), (actions.opacity(), self.picture(fade)))
            self.face.put(motion_fast=SLOW)

    def test_quick_reply_flag_held(self):         # both ways on motion_fast alone: the other two tokens are off
        row, _actions, _fade, into, out = self.answer(motion_fast=SLOW, motion_medium=0, motion_out=0)
        self.move(self.point(row))
        self.half(into)
        self.move(QPoint(1, 1))
        self.half(out)

    # -- all three -----------------------------------------------------------------------------------------------

    def test_no_action_waits_for_the_motion(self):
        row, actions, fade, into, _out = self.answer(motion_fast=SLOW, motion_medium=SLOW)
        for name, call in (("copyButton", ("copyText", "a")), ("readAloudButton", ("speakEntry", "a"))) * 2:
            with self.subTest(name):
                self.move(QPoint(1, 1))
                self.move(self.point(row))
                self.face.calls.clear()
                self.click(self.named(name, row))
                self.assertIn(call, self.face.calls)
                self.assertTrue(into.property("running"))

    def test_nothing_runs_when_the_window_is_hidden_half_way(self):
        self.open(chat(8), motion_medium=SLOW, motion_fast=SLOW)
        for n in range(2):
            self.rows.add(salih(f"new{n}", "yeni"))
            self.half(self.slide(f"new{n}"))
            turn = self.turn(f"new{n}")
            self.win.hide()
            self.assertEqual(([], REST), (self.moving(), self.picture(turn)))
            self.win.show()
            self.assertTrue(QTest.qWaitForWindowExposed(self.win))
            self.assertEqual(([], REST), (self.moving(), self.picture(turn)))

    def test_sent_message_same_end_with_and_without_motion(self):
        self.same(lambda: self.rows.add(salih("new", "yeni")), chat(8))

    def test_go_to_end_same_end_with_and_without_motion(self):
        self.same(lambda: self.click(self.pill()), chat(8))

    def test_action_row_same_end_with_and_without_motion(self):
        rows = [salih("q", "soru"), jarvis("a", [para("cevap")])]

        def hover():
            self.move(QPoint(1, 1))
            self.move(self.point(self.row("a")))
        self.same(hover, rows)
        self.same(lambda: (hover(), self.move(QPoint(1, 1))), rows)


if __name__ == "__main__":
    unittest.main()
