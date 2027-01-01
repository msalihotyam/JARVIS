"""MOTIONFW2: motion of the topic change, the drawer, the restart / quit question, the copy notice and the AskButton.

The state changes in the event turn of the action; only the picture follows (R1), and it always ends at rest (R9).
Half-way parts run with the duration tokens at SLOW and end by a reversal or by `reducedMotion`, never by a clock.
"""

from __future__ import annotations

from unittest import mock

from tests import test_face_motion_win_qml as winqml   # module aliases: their TestCases are not collected twice
from tests import test_face_shell2 as shell2

from PySide6.QtCore import SIGNAL, QObject, QPointF, Qt
from PySide6.QtQml import QQmlProperty
from PySide6.QtTest import QSignalSpy, QTest

from jarvis.face import port, tokens
from tests.helpers import wait_until

SLOW, SHORT, WAIT_MS = winqml.SLOW, winqml.SHORT, winqml.WAIT_MS
DURATIONS = ("motion_fast", "motion_medium", "motion_out")
IDS = ("a", "b", "c", "d")                                # the order of the rail, top to bottom
AT_REST = (1, 1, 0, 0)


def topic_view(current, ids=IDS, text=None):
    """One service answer: the topics in the order of `ids` and one row that names the open topic."""
    row = port.Row("j-" + current, "text", "JARVIS", "", text or "satır " + current, "09:24")
    items = [{"id": i, "title": "Konu " + i, "last_at": None, "summary": "", "current": i == current, "needs_you": 0}
             for i in ids]
    return port.ViewModel((row,), "idle", "Proje · Konu", "yazili", "reader",
                          topics={"group": "Proje", "topics": items}, topic_switch=True)


class _Motion(winqml._Window):
    areas = [(0, 0, 1920, 1040)]
    ms = SLOW

    def setUp(self) -> None:
        values = {**tokens.as_qml_dict(), **dict.fromkeys(DURATIONS, self.ms)}
        for patch in (mock.patch.object(tokens, "as_qml_dict", return_value=values),
                      mock.patch.object(shell2, "AREAS", self.areas)):
            patch.start()
            self.addCleanup(patch.stop)
        super().setUp()

    def moving(self, on=True) -> None:
        self.win.setProperty("reducedMotion", not on)

    def helpers(self) -> list:
        """Every Arrive and Leave, told by their own `still`: a metaObject() per item leaves stale wrappers behind."""
        return [o for o in self.win.findChildren(QObject) if o.property("still") is not None]

    def running(self) -> list:
        """The helpers that run and the window change (p)."""
        return [o for o in self.helpers() if o.property("running")] + [
            o for o in self.win.findChildren(QObject) if o.property("property") == "p" and o.property("running")]

    def arrive(self, target) -> QObject:
        """The Arrive helper of FaceWindow that draws `target`."""
        found = [o for o in self.helpers() if o.property("fromScale") is not None and o.property("target") == target]
        self.assertEqual(1, len(found))
        return found[0]

    def picture(self, item) -> tuple:
        """(opacity, scale, x, y) as drawn now."""
        shift = item.findChild(QObject, "motionShift")
        spot = (shift.property("x"), shift.property("y")) if shift is not None else (0, 0)
        return tuple(round(v, 3) for v in (item.property("opacity"), item.property("scale"), *spot))

    def half(self, item) -> tuple:
        """The picture of `item`, seen on the way: neither its start nor its end."""
        first = item.property("opacity")
        wait_until(lambda: first + 0.02 < item.property("opacity") < 0.98, WAIT_MS)
        self.assertTrue(first < item.property("opacity") < 1, f"not reached: {item.property('opacity')}")
        return self.picture(item)

    def click(self, item) -> None:
        spot = item.mapToScene(QPointF(item.width() / 2, item.height() / 2)).toPoint()
        QTest.mouseClick(self.win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, spot)

    def same(self, plain, moved) -> None:
        self.assertEqual({}, {k: (str(plain.get(k))[:80], str(moved.get(k))[:80])
                              for k in plain.keys() | moved.keys() if plain.get(k) != moved.get(k)})


class _Topic(_Motion):
    def setUp(self) -> None:
        super().setUp()
        self.rest("reader")
        self.show_topic("b")
        self.reading = next(i for i in shell2.walk(self.win.contentItem()) if i.property("axisWidth") is not None
                            and i.property("topGap") is not None)
        self.motion_of = self.arrive(self.reading)

    def show_topic(self, current, **change) -> None:
        self.face._service.views = [topic_view(current, **change)]
        self.face.refresh()

    def row_texts(self) -> list:
        return [i.property("text") for i in shell2.walk(self.reading) if str(i.property("text")).startswith("satır")]


class TopicTests(_Topic):
    def test_topic_change_shows_the_new_rows_before_the_motion(self):
        seen = []
        QObject.connect(self.motion_of, SIGNAL("activeChanged()"), lambda: seen.append(
            (self.motion_of.property("running"), "satır d" in str(self.face._rows.rows))))
        self.moving()
        self.show_topic("d")
        self.assertEqual("d", self.get("topicNow"))
        self.assertEqual((True, True), seen[-1])                       # the rows were in when it started
        self.assertEqual([True], [r for r, _ in seen])                 # one start
        self.assertGreaterEqual(self.reading.opacity(), 0.6)
        self.assertTrue(wait_until(lambda: "satır d" in self.row_texts(), WAIT_MS))
        self.assertNotIn("satır b", self.row_texts())                  # no crossing of two texts
        self.moving(False)
        self.assertEqual(AT_REST, self.picture(self.reading))
        self.moving()
        self.show_topic("a")                                           # second round
        self.assertTrue(self.motion_of.property("running"))
        self.moving(False)
        self.assertEqual(AT_REST, self.picture(self.reading))

    def test_topic_comes_from_its_side_of_the_list(self):
        step = self.win.property("t")["space_8"]
        cases = (("d", IDS, step), ("a", IDS, -step), ("c", IDS, step), ("b", IDS, -step),
                 ("a", ("a", "c", "d"), -step))                        # the last: the one before left the list
        for current, ids, side in cases:
            with self.subTest(current=current):
                self.moving()
                self.show_topic(current, ids=ids)
                self.assertTrue(self.motion_of.property("running"))
                self.assertEqual(side, self.motion_of.property("dy"))
                opacity, scale, x, y = self.picture(self.reading)
                self.assertEqual((1, 0), (scale, x))
                self.assertTrue(0.6 <= opacity < 1 and 0 < y / side <= 1, (opacity, y))
                self.moving(False)
                self.assertEqual(AT_REST, self.picture(self.reading))

    def test_refresh_of_the_same_topic_plays_nothing(self):
        self.moving()
        for current, change in (("b", {}), ("b", {"text": "satır yeni"}), ("b", {"ids": ("b", "a", "c", "d")}),
                                ("", {}), ("b", {}), ("", {"ids": ()}), ("b", {})):
            with self.subTest(current=current, **change):
                self.show_topic(current, **change)
                self.assertFalse(self.motion_of.property("running"))
                self.assertEqual(AT_REST, self.picture(self.reading))
        self.show_topic("c")                                           # and it is not deaf
        self.assertTrue(self.motion_of.property("running"))

    def test_the_first_topic_plays_nothing(self):
        self.win.setProperty("topicSeen", "")
        self.moving()
        self.show_topic("c")
        self.assertEqual(("c", "c"), self.get("topicNow", "topicSeen"))
        self.assertFalse(self.motion_of.property("running"))

    def test_fast_topic_changes_end_on_the_last(self):
        for last in ("d", "c"):
            with self.subTest(last=last):
                self.moving()
                for current in ("a", "c", "b", last):
                    self.show_topic(current)
                self.assertEqual(last, self.get("topicNow"))
                self.half(self.reading)
                self.assertEqual([self.motion_of], self.running())     # one motion, no queue
                self.moving(False)
                self.assertEqual(AT_REST, self.picture(self.reading))
                wait_until(lambda want=last: set(self.row_texts()) == {"satır " + want}, WAIT_MS)
                self.assertEqual({"satır " + last}, set(self.row_texts()), len(self.row_texts()))

    def test_topic_hidden_half_way_is_at_rest(self):
        for current in ("d", "a"):
            self.moving()
            self.show_topic(current)
            self.half(self.reading)
            self.win.hide()
            self.assertEqual([], self.running())
            self.assertEqual(AT_REST, self.picture(self.reading))
            self.show_topic("b")                                       # unseen: nothing starts
            self.assertEqual([], self.running())
            self.moving(False)
            self.win.show()
            self.assertTrue(QTest.qWaitForWindowExposed(self.win))

    def test_topic_stands_still_while_a_card_or_a_stop_button_is_shown(self):
        speaking, cards, jobs = (getattr(winqml.ActionTests, n) for n in ("speaking", "cards", "jobs"))
        for name, held in (("speaking", speaking), ("card", cards), ("job", jobs)):
            with self.subTest(held=name):
                self.moving()
                self.show_topic("c")
                self.half(self.reading)
                held(self, True)
                self.assertEqual((True, AT_REST), (self.get("held"), self.picture(self.reading)))
                self.show_topic("a")
                self.assertFalse(self.motion_of.property("running"))
                held(self, False)
                self.show_topic("b")
                self.assertTrue(self.motion_of.property("running"))
                self.moving(False)


class TopicEndTests(_Topic):
    ms = SHORT

    def test_topic_same_end_with_and_without_motion(self):
        scenes = []
        for on in (False, True, True):
            self.show_topic("a")
            self.moving(on)
            self.show_topic("d")
            self.assertEqual(on, self.motion_of.property("running"))
            self.assertTrue(wait_until(lambda: not self.running(), WAIT_MS))
            self.moving(False)
            scenes.append(self.scene())
        self.same(scenes[0], scenes[1])
        self.same(scenes[0], scenes[2])


class _Drawer(_Motion):
    areas = [(0, 0, 780, 700)]                             # full with neither the rail nor the pane beside the text
    SIDES = (("Konuları aç", True, -1), ("İçerik bölmesini aç", False, 1))

    def setUp(self) -> None:
        super().setUp()
        self.rest("full")
        self.drawer = next(o for o in self.win.findChildren(QObject) if o.property("leftEdge") is not None
                           and o.inherits("QQuickPopup"))
        self.content = self.drawer.property("contentItem")
        self.motion_of = self.arrive(self.content)

    def opener(self, text) -> QObject:
        return next(i for i in shell2.walk(self.win.contentItem()) if i.property("text") == text and i.isVisible())


class DrawerTests(_Drawer):
    def test_drawer_takes_focus_at_once(self):
        step = self.win.property("t")["space_12"]
        self.win.requestActivate()
        self.assertTrue(wait_until(self.win.isActive, WAIT_MS))
        for text, left, sign in self.SIDES * 2:
            with self.subTest(text=text):
                button = self.opener(text)
                self.moving(False)
                self.click(button)
                place = (self.drawer.property("x"), self.drawer.property("width"))
                self.drawer.close()
                self.moving()
                self.click(button)
                self.assertEqual((True, True, left), tuple(self.drawer.property(n)
                                                           for n in ("visible", "opened", "leftEdge")))
                self.assertEqual(place, (self.drawer.property("x"), self.drawer.property("width")))
                self.assertTrue(self.drawer.property("activeFocus"))
                self.assertFalse(button.hasActiveFocus())
                self.assertTrue(self.motion_of.property("running"))
                opacity, scale, x, y = self.half(self.content)
                self.assertEqual((1, 0), (scale, y))
                self.assertTrue(0.6 <= opacity < 1 and 0 < x * sign < step, (opacity, x))
                QTest.keyClick(self.win, Qt.Key.Key_Escape)           # closes half way, and at once
                self.assertFalse(self.drawer.property("visible"))
                self.assertTrue(button.hasActiveFocus())
                self.assertEqual(([], AT_REST), (self.running(), self.picture(self.content)))

    def test_drawer_hidden_or_held_half_way_is_at_rest(self):
        speaking = winqml.ActionTests.speaking
        for stop, back in ((lambda: speaking(self, True), lambda: speaking(self, False)),
                           (self.win.hide, self.win.show)) * 2:
            self.moving()
            self.click(self.opener(self.SIDES[0][0]))
            self.half(self.content)
            stop()
            self.assertEqual((False, AT_REST), (self.motion_of.property("running"), self.picture(self.content)))
            self.assertTrue(self.win.isVisible() or not self.running())   # hidden: nothing at all runs
            back()
            self.assertTrue(QTest.qWaitForWindowExposed(self.win))
            self.drawer.close()
            self.moving(False)

    def test_drawer_does_not_move_while_a_stop_button_is_shown(self):
        winqml.ActionTests.speaking(self, True)
        self.moving()
        self.click(self.opener(self.SIDES[0][0]))
        self.assertTrue(self.drawer.property("visible"))
        self.assertEqual(([], AT_REST), (self.running(), self.picture(self.content)))


class DrawerEndTests(_Drawer):
    ms = SHORT

    def test_drawer_same_end_with_and_without_motion(self):
        for text, _left, _sign in self.SIDES:
            scenes = []
            for on in (False, True, True):
                self.moving(on)
                self.click(self.opener(text))
                self.assertEqual(on, self.motion_of.property("running"))
                self.assertTrue(wait_until(lambda: not self.running(), WAIT_MS))
                self.moving(False)
                scenes.append((self.scene(), self.picture(self.content)))
                self.drawer.close()
            self.same(scenes[0][0], scenes[1][0])
            self.same(scenes[0][0], scenes[2][0])
            self.assertEqual([AT_REST] * 3, [picture for _, picture in scenes])


class NoticeTests(_Motion):
    def setUp(self) -> None:
        super().setUp()
        self.rest("reader")
        self.notice = self.item("copyNotice")
        self.motion_of = self.arrive(self.notice)

    def test_copy_notice_says_kopyalandi_at_once(self):
        step = self.win.property("t")["space_4"]
        copy = next(i for i in shell2.walk(self.win.contentItem())
                    if i.objectName() == "copyButton" and i.isVisible())
        for _again in range(2):
            self.moving()
            self.click(copy)
            self.assertEqual(("Kopyalandı", True), (self.notice.property("text"), self.notice.isVisible()))
            opacity, scale, x, y = self.picture(self.notice)
            self.assertEqual((1, 0), (scale, x))
            self.assertTrue(0.6 <= opacity < 1 and 0 < y <= step, (opacity, y))
            self.half(self.notice)
            self.win.setProperty("notice", "")                         # goes at once
            self.assertFalse(self.notice.isVisible())
            self.assertEqual(([], AT_REST), (self.running(), self.picture(self.notice)))

    def test_notice_without_motion_is_at_rest_at_once(self):
        for stop in (lambda: None, self.win.hide):
            self.moving(stop == self.win.hide)
            stop()
            self.win.setProperty("notice", "Kopyalandı")
            self.assertEqual(([], AT_REST), (self.running(), self.picture(self.notice)))
            self.win.setProperty("notice", "")


class _Question(_Motion):
    def setUp(self) -> None:
        super().setUp()
        self.rest("reader")
        self.popup, self.yes, self.no = (self.item(n) for n in ("ctlPopup", "ctlYes", "ctlNo"))
        self.said = QSignalSpy(self.win, SIGNAL("ctlConfirmed(QString)"))
        self.front()

    def front(self) -> None:
        self.win.requestActivate()                                     # focus loss is Vazgeç
        self.assertTrue(wait_until(self.win.isActive, WAIT_MS))

    def ask(self, cmd="stop") -> None:
        self.win.setProperty("ctlAsk", cmd)

    def drawn(self) -> tuple:
        return self.popup.property("opacity"), self.popup.property("scale")

    def gone(self) -> None:
        self.assertTrue(wait_until(lambda: not self.popup.property("visible"), WAIT_MS), self.drawn())

    def open_half(self) -> tuple:
        self.moving()
        self.ask()
        self.assertEqual(0, self.popup.property("opacity"))
        self.half(self.popup)
        return self.drawn()


class QuestionTests(_Question):
    def test_question_escape_during_enter_closes_and_does_nothing(self):
        for _again in range(2):
            self.open_half()
            self.assertGreaterEqual(self.popup.property("scale"), 0.98)
            QTest.keyClick(self.win, Qt.Key.Key_Escape)
            self.assertFalse(self.popup.property("opened"))
            self.assertTrue(self.popup.property("leaving"))
            self.gone()
            self.assertEqual((0, "reader", True), (self.said.count(), self.get("shellState"), self.win.isVisible()))
        self.moving(False)                                             # nothing is left of the interrupted enter
        self.ask()
        self.assertEqual((True, 1, 1), (self.popup.property("opened"), *self.drawn()))
        self.no.click()
        self.assertEqual((False, 0), (self.popup.property("visible"), self.said.count()))

    def test_question_focus_is_on_the_safe_button_at_once(self):
        for cmd in ("stop", "restart"):
            self.moving()
            self.ask(cmd)
            self.assertEqual((0, True, False), (self.popup.property("opacity"), self.no.hasActiveFocus(),
                                                self.yes.hasActiveFocus()))
            QTest.keyClick(self.win, Qt.Key.Key_Return)                # Enter on a fresh question
            self.assertFalse(self.popup.property("opened"))
            self.gone()
            self.assertEqual(0, self.said.count())

    def test_question_answered_once_takes_no_second_click(self):
        for first, count in ((self.yes, 1), (self.no, 0)) * 2:
            before = self.said.count()
            self.open_half()
            if first is self.yes:                                      # PK6QML1: no Evet while it still comes in
                self.click(first)
                self.assertEqual((before, True), (self.said.count(), self.popup.property("visible")))
                self.assertTrue(wait_until(lambda: self.popup.property("opened"), WAIT_MS))
            self.click(first)
            self.assertEqual(before + count, self.said.count())        # in the same turn
            self.assertTrue(self.popup.property("visible"))            # the picture still fades
            self.click(self.yes)
            QTest.keyClick(self.win, Qt.Key.Key_Return)
            self.assertEqual(before + count, self.said.count())
            self.gone()

    def test_question_asked_again_while_it_leaves_goes_on_from_its_picture(self):
        for _again in range(2):
            self.open_half()
            self.no.click()
            drawn = self.drawn()
            self.ask("restart")
            self.assertEqual(drawn, self.drawn())
            self.assertGreater(drawn[0], 0)
            self.assertTrue(self.no.isEnabled() and self.no.hasActiveFocus())
            self.assertTrue(wait_until(lambda: self.popup.property("opened"), WAIT_MS))
            self.assertEqual((1, 1), self.drawn())
            self.no.click()
            self.gone()

    def test_question_asked_again_with_motion_off_is_whole_at_once(self):
        for _again in range(2):
            self.open_half()
            self.no.click()                                            # on its way out, half drawn
            self.assertNotEqual((1, 1), self.drawn())
            self.win.setProperty("reducedMotion", True)
            self.ask("restart")
            self.assertEqual((1, 1), self.drawn())
            self.no.click()
            self.assertEqual((False, 0), (self.popup.property("visible"), self.said.count()))
            self.win.setProperty("reducedMotion", False)

    def test_question_that_takes_the_window_back_does_it_at_once(self):
        for _again in range(2):
            self.rest("ring")
            self.front()
            self.moving()
            self.ask()
            self.assertEqual("reader", self.get("shellState"))
            self.no.click()
            self.assertEqual((False, "ring"), (self.popup.property("visible"), self.get("shellState")))
            self.moving(False)

    def test_question_hidden_half_way_ends_at_rest(self):
        for _again in range(2):
            self.open_half()
            self.win.hide()                                            # closed by the focus loss, or open and still
            self.assertTrue(wait_until(lambda: self.drawn() == (1, 1) or not self.popup.property("visible"), WAIT_MS))
            self.popup.close()                                         # hidden: no way out is played
            self.assertEqual((False, 0), (self.popup.property("visible"), self.said.count()))
            self.moving(False)
            self.win.show()
            self.assertTrue(QTest.qWaitForWindowExposed(self.win))
            self.front()
            self.ask()
            self.assertEqual((True, 1, 1), (self.popup.property("opened"), *self.drawn()))
            self.no.click()

    def test_button_colour_and_focus_frame(self):
        colours = self.win.property("t")
        fill = self.yes.property("background")
        frame = QQmlProperty(fill, "border.width").read
        self.moving(False)
        self.ask()
        self.assertEqual((colours["color_surface2"], 0), (fill.property("color").name(), frame()))
        self.yes.setProperty("down", True)
        self.assertEqual(colours["color_pressed"], fill.property("color").name())   # motionless: at once
        self.yes.setProperty("down", False)
        self.moving()
        self.yes.setProperty("down", True)
        self.assertEqual((colours["color_surface2"], 1), (fill.property("color").name(), self.yes.property("scale")))
        self.assertTrue(wait_until(lambda: fill.property("color").name() == colours["color_pressed"], WAIT_MS))
        QTest.keyClick(self.win, Qt.Key.Key_Backtab)
        self.assertTrue(self.yes.hasActiveFocus())
        self.assertEqual(colours["space_2"], frame())                  # the focus frame never fades


class ActionTests(_Question):
    def test_no_action_waits_for_the_motion(self):
        for number in (1, 2):
            self.moving()
            self.click(next(i for i in shell2.walk(self.win.contentItem())     # new rows, new button
                            if i.objectName() == "copyButton" and i.isVisible()))
            self.assertEqual("Kopyalandı", self.item("copyNotice").property("text"))
            self.show(topic_view("d" if number == 1 else "a"))
            self.assertEqual("d" if number == 1 else "a", self.get("topicNow"))
            self.ask("restart")
            self.assertEqual(0, self.popup.property("opacity"))
            self.click(self.yes)                                       # PK6QML1: on the first frame Evet does nothing
            self.assertEqual(number - 1, self.said.count())
            self.assertTrue(wait_until(lambda: self.popup.property("opened"), WAIT_MS))
            self.click(self.yes)
            self.assertEqual((number, "restart"), (self.said.count(), self.said.at(number - 1)[0]))
            self.assertFalse(self.popup.property("opened"))
            self.gone()

    def show(self, view) -> None:
        self.face._service.views = [view]
        self.face.refresh()


class QuestionEndTests(_Question):
    ms = SHORT

    def test_question_same_end_with_and_without_motion(self):
        ends = []
        for on in (False, True, True):
            self.moving(on)
            self.ask()
            self.assertTrue(wait_until(lambda: self.popup.property("opened"), WAIT_MS))
            card = self.yes.parentItem().parentItem().parentItem()
            space = card.parentItem()
            self.assertAlmostEqual(space.width() / 2, card.x() + card.width() / 2, delta=0.5)      # in the middle
            shown = {**self.scene(), "drawn": self.drawn(), "focus": self.no.hasActiveFocus()}
            self.no.click()
            self.gone()
            ends.append((shown, self.scene()))
        for moved in ends[1:]:
            self.same(ends[0][0], moved[0])
            self.same(ends[0][1], moved[1])
