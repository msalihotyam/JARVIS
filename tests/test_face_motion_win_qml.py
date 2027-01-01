"""MOTIONWIN1: ring, reader, full screen and tray as one reversible picture (FaceWindow.qml).

A half-way state is reached with windowMs at SLOW and is always SEEN (0 < p < 1) before the test goes on; the way to the
end is then made short. No assert depends on how long something took.
"""
from __future__ import annotations

import itertools
import unittest
from unittest import mock

from tests import test_face_dicthide as dicthide
from tests import test_face_shell2 as shell2        # module alias: its TestCase is not collected twice

from PySide6.QtCore import SIGNAL, QObject, QPointF, Qt
from PySide6.QtGui import QIcon, QWindow
from PySide6.QtTest import QSignalSpy, QTest

from jarvis.face import port
from tests.helpers import wait_until
from tests.loose_wrappers import class_name

SLOW, SHORT, WAIT_MS = 2000, 60, 20000
WAYS = ("surface", "native")
SIX = [pair for pair in itertools.permutations(("ring", "reader", "full"), 2)]
SEEN = QWindow.Visibility
CARD = {"cardId": "c1", "canDecide": True, "waiting": True}
JOB = {"id": "j1", "kind": "", "title": "Rapor", "state": "sürüyor", "stoppable": True, "parent": ""}


class _Window(unittest.TestCase):
    _message, _close, tearDown = shell2.ShellTests._message, shell2.ShellTests._close, shell2.ShellTests.tearDown
    item, go, at, rect = (shell2.ShellTests.item, shell2.ShellTests.go, shell2.ShellTests.at, shell2.ShellTests.rect)

    def setUp(self) -> None:
        shell2.ShellTests.setUp(self)

    def get(self, *names):
        values = tuple(self.win.property(name) for name in names)
        return values if len(values) > 1 else values[0]

    def rest(self, name) -> None:
        """Start picture of a case: `name`, with no motion on the way."""
        self.win.setProperty("reducedMotion", True)
        self.go(name)
        self.assertFalse(self.get("animating"))

    def motion(self, ms, way=None) -> None:
        if way is not None:
            self.win.setProperty("morphWay", way)
        self.win.setProperty("windowMs", ms)
        self.win.setProperty("reducedMotion", False)

    def half(self) -> float:
        self.win.setProperty("p", 0.4)                         # by hand, no clock: a stalled machine cannot miss it
        p = self.get("p")
        self.assertTrue(0 < p < 1 and self.get("animating"), f"not reached: p={p}")
        self.assertEqual(1, len(self.running()))               # one animation draws the change, and running() sees it
        return p

    def ends(self, name) -> None:
        """At rest in `name`: the picture has no scale, offset or fade left and the window has its own rect."""
        wait_until(lambda: not self.get("animating"), WAIT_MS)
        shell2.frame(self, self.win)
        self.assertEqual((False, name, 0), self.get("animating", "shellState", "p"))
        self.assertEqual((1, 1, 0, 0, 1, 1), self.get("sx", "sy", "tx", "ty", "ink", "ringInk"))
        self.assertEqual(self.rect(name), shell2.geo(self.win))
        self.assertEqual((self.win.minimumWidth(), self.win.minimumHeight()), (self.win.width(), self.win.height()))
        self.assertEqual((self.win.maximumWidth(), self.win.maximumHeight()), (self.win.width(), self.win.height()))
        self.assertEqual(1.0, self.win.contentItem().opacity())

    def scene(self) -> dict:
        """The visible scene once it is still (a list lays its parts out late): path -> what is drawn there."""
        seen = [self.look()]

        def still():
            shell2.pump(60)
            seen.append(self.look())
            return seen[-1] == seen[-2] == seen[-3] if len(seen) > 2 else False
        self.assertTrue(wait_until(still, WAIT_MS), "the scene never settled")
        return seen[-1]

    def look(self) -> dict:
        out = {}

        def visit(item, path):
            if not item.isVisible():
                return
            spot = item.mapRectToScene(item.boundingRect())
            out[path] = (item.objectName(), item.isEnabled(), round(item.opacity(), 3), round(item.scale(), 3),
                         *(round(v, 2) for v in (item.x(), item.y(), item.width(), item.height(),
                                                 spot.x(), spot.y(), spot.width(), spot.height())), item.property("contentY"))
            for i, child in enumerate(item.childItems()):
                visit(child, f"{path}/{i}")
        visit(self.win.contentItem(), "")
        focus = self.win.activeFocusItem()
        out["focus"] = focus.objectName() if focus is not None else None
        return out

    def running(self) -> list:
        """The picture's own animations that run: the change (p) and the two helpers on the content."""
        def kind(o):
            return class_name(o).split("_")[0]
        return [o for o in self.win.findChildren(QObject) if o.property("running") and (
            kind(o) in ("Arrive", "Leave") or (o.inherits("QQuickNumberAnimation") and o.property("property") == "p"))]

    def listen(self) -> None:
        self.now = 0.0
        self.face._clock = lambda: self.now
        self.mic = dicthide.FakeMic(dicthide.WAV)
        self.face._service.upload = lambda *_data: dicthide.BLOB
        self.face.setDictation(lambda: self.mic, True)
        self.now += 5
        self.face.talkToggle("button")
        self.now += 5
        self.assertEqual("listening", self.face.composer["state"])


class MorphTests(_Window):
    def test_morph_same_end_with_and_without_motion(self):
        for way, (start, end) in itertools.product(WAYS, SIX):
            with self.subTest(way=way, start=start, end=end):
                self.rest(start)
                self.rest(end)
                plain = self.scene()
                self.rest(start)
                for _again in range(2):
                    self.motion(SHORT, way)
                    self.assertTrue(self.win.go(end))
                    self.assertEqual((True, end), self.get("animating", "shellState"))
                    self.ends(end)
                    moved = self.scene()
                    self.assertEqual({}, {k: (str(plain.get(k))[:80], str(moved.get(k))[:80])
                                          for k in plain.keys() | moved.keys() if plain.get(k) != moved.get(k)})
                    self.assertTrue(self.win.go(start))
                    self.ends(start)

    def test_second_click_half_way_turns_back(self):
        for way, (start, end) in itertools.product(WAYS, SIX):
            with self.subTest(way=way, start=start, end=end):
                self.rest(start)
                self.motion(SLOW, way)
                self.win.go(end)
                self.half()
                self.win.setProperty("windowMs", SHORT)
                before = self.get("p")
                self.win.go(start)
                self.assertEqual((True, start, before), self.get("animating", "shellState", "p"))   # no jump, no queue
                self.glides(before, 0)
                self.ends(start)
                self.motion(SLOW)
                self.win.go(end)
                self.half()
                self.win.go(start)
                self.win.setProperty("windowMs", SHORT)
                before = self.get("p")
                self.win.go(end)                                               # turned twice
                self.assertEqual((True, end, before), self.get("animating", "shellState", "p"))
                self.glides(before, 1)
                self.ends(end)

    def glides(self, p, to) -> None:
        """From `p` the picture goes straight to `to`; at rest p is put back to 0, which is no part of the way."""
        seen = [p]

        def note():
            if self.running():
                seen.append(self.get("p"))
        self.win.pChanged.connect(note)
        self.assertTrue(wait_until(lambda: not self.get("animating"), WAIT_MS))
        self.win.pChanged.disconnect(note)
        self.assertGreater(len(seen), 1)
        self.assertEqual(sorted(seen, reverse=to == 0), seen)
        self.assertAlmostEqual(to, seen[-1], delta=0.01)       # drawn up to its end: it does not stop short and jump

    def test_a_third_state_half_way_starts_from_the_picture(self):
        for way in WAYS:
            with self.subTest(way=way):
                self.rest("ring")
                self.motion(SLOW, way)
                self.win.go("reader")
                self.half()
                before = self.outline(way)
                self.win.setProperty("windowMs", SHORT)
                self.win.go("full")
                self.assertEqual((True, "full"), self.get("animating", "shellState"))
                for old, new in zip(before, self.outline(way)):
                    self.assertAlmostEqual(old, new, delta=2)
                self.ends("full")
                self.win.go("ring")
                self.ends("ring")

    def outline(self, way) -> tuple:
        """What is seen of the panel on the screen: the drawn panel, or in the native way the window that shows it."""
        if way == "native":
            return shell2.geo(self.win)
        item = self.item("panel")
        r = item.mapRectToScene(item.boundingRect())
        return (r.x() + self.win.x(), r.y() + self.win.y(), r.width(), r.height())

    def test_asking_again_for_the_same_state_does_not_start_again(self):
        self.rest("ring")
        self.motion(SLOW)
        self.win.go("reader")
        self.half()
        slide = self.running()[0]
        stops = QSignalSpy(slide, SIGNAL("runningChanged(bool)"))
        self.win.go("reader")
        self.assertEqual((0, [slide]), (stops.count(), self.running()))
        self.motion(SHORT)
        self.win.go("ring")
        self.ends("ring")

    def test_the_state_it_is_in_starts_nothing(self):
        for name in ("reader", "full", "ring", "reader"):
            with self.subTest(name=name):
                self.rest(name)
                self.motion(SLOW)
                self.win.go(name)
                self.assertEqual([], self.running())
                self.ends(name)

    def test_a_dropped_card_slides_and_a_late_snap_does_not_cut_it_short(self):
        for again in (1, 2):
            with self.subTest(again=again):
                self.rest("reader")
                x, y, *_size = self.rect("reader")
                self.win.setPosition(x - 200, y)
                self.motion(SLOW)
                self.win.snapCard()
                self.half()
                self.win.snap()                                                # one that was queued before the drop
                self.assertTrue(x - 200 <= self.win.x() < x, self.win.x())
                self.win.setProperty("reducedMotion", True)
                self.ends("reader")
        self.win.hide()
        self.motion(SLOW)
        self.win.snapCard()                                                    # unseen: at once
        self.assertEqual([], self.running())

    def test_card_drop_moves_on_the_running_clock(self):
        """Nothing here sets p: the wait is for a middle value that the clock drew, not for a time."""
        self.rest("reader")
        x, y, *size = self.rect("reader")
        self.win.setPosition(x - 200, y)
        seen = []

        def note():
            if self.running():
                seen.append((self.get("p"), shell2.geo(self.win)))
        self.win.pChanged.connect(note)
        self.motion(3 * WAIT_MS)                               # longer than the wait: it cannot end unseen
        self.win.snapCard()

        def middle():
            return [(p, at) for p, at in seen if 0 < p < 1 and x - 200 < at[0] < x]
        self.assertTrue(wait_until(middle, WAIT_MS), seen)
        self.win.pChanged.disconnect(note)
        for _p, at in middle():
            self.assertEqual((y, *size), at[1:])
        self.motion(SHORT)
        self.win.setProperty("reducedMotion", True)
        self.ends("reader")

    def test_neg_a_half_pixel_never_makes_the_window_wider(self):
        """The far edge stays on the screen's last pixel all the way; past it lies a screen of another scale."""
        keys = ("x", "y", "width", "height")
        rects = self.win.property("rects")
        rects = rects.toVariant() if hasattr(rects, "toVariant") else rects
        for name, a, b in (("x", (585, 100, 1335, 700), (600, 100, 1320, 700)),        # half way 592.5 and 1327.5
                           ("y", (100, 85, 700, 955), (100, 100, 700, 940)),           # half way 92.5 and 947.5
                           ("x end between pixels", (585, 100, 1335, 700), (600.4, 100, 1320, 700)),
                           ("y end between pixels", (100, 85, 700, 955), (100, 100.4, 700, 940))):
            with self.subTest(name=name):
                self.rest("reader")
                past = (1920, 0, 500, 1040) if name[0] == "x" else (0, 1040, 1920, 500)
                self.win.setProperty("displays", [
                    dict(zip(("virtualX", "virtualY", "width", "height", "devicePixelRatio"), d))
                    for d in ((0, 0, 1920, 1040, 1), (*past, 1.5))])
                self.win.setProperty("freed", True)                            # the size lock, as in put()
                self.win.setProperty("rects", {**rects, "reader": dict(zip(keys, b))})
                self.win.setGeometry(*a)
                self.assertEqual(a, shell2.geo(self.win))
                self.motion(SLOW)
                self.win.snapCard()
                self.assertTrue(self.get("animating"))                         # the way never enters the other screen
                for tenth in range(1, 10):
                    self.win.setProperty("p", tenth / 10)
                    x, y, wide, high = shell2.geo(self.win)
                    far = (x + wide, y + high)
                    self.assertEqual((1920, 800) if name[0] == "x" else (800, 1040), far, tenth)
                self.win.setProperty("reducedMotion", True)
                self.win.setProperty("rects", {**rects, "reader": dict(zip(keys, b)), "full": dict(zip(keys, b))})
                self.motion(SLOW, "surface")
                self.win.go("full")                                            # the box of the way is tested alike
                self.assertTrue(self.get("animating"))
                self.win.setProperty("reducedMotion", True)
                self.win.go("reader")
                self.win.setProperty("rects", rects)
                self.win.snap()
                self.ends("reader")

    def test_two_native_rects_per_change_not_one_per_frame(self):
        for start, end in SIX:
            with self.subTest(start=start, end=end):
                self.rest(start)
                a, b = self.rect(start), self.rect(end)
                left, top = min(a[0], b[0]), min(a[1], b[1])
                union = (left, top, max(a[0] + a[2], b[0] + b[2]) - left, max(a[1] + a[3], b[1] + b[3]) - top)
                expected = [r for r, old in ((union, a), (b, union)) if r != old]
                for _again in range(2):
                    self.motion(SHORT, "surface")
                    seen = [a]

                    def note(*_value, seen=seen):
                        if shell2.geo(self.win) != seen[-1]:
                            seen.append(shell2.geo(self.win))
                    signals = (self.win.xChanged, self.win.yChanged, self.win.widthChanged, self.win.heightChanged)
                    for signal in signals:
                        signal.connect(note)
                    self.win.go(end)
                    self.assertEqual(union, shell2.geo(self.win))
                    self.ends(end)
                    for signal in signals:
                        signal.disconnect(note)
                    self.assertEqual(expected, seen[1:])
                    self.rest(start)

    def test_native_way_moves_the_window_itself_and_the_content_comes_in_the_second_half(self):
        self.rest("reader")
        self.motion(SLOW, "native")
        self.win.go("full")
        self.half()
        self.assertEqual((1, 1, 0, 0), self.get("sx", "sy", "tx", "ty"))       # no picture is scaled
        a, b, now = self.rect("reader"), self.rect("full"), shell2.geo(self.win)
        self.assertTrue(a[2] < now[2] < b[2], (a, now, b))
        self.assertTrue(wait_until(lambda: self.get("p") > 0.5, WAIT_MS))
        self.assertTrue(0.6 <= self.get("ink") < 1, self.get("ink"))           # dimmed, never blank
        self.motion(SHORT)
        self.win.go("reader")
        self.ends("reader")

    def test_card_is_saved_at_the_start(self):
        for way in WAYS:
            with self.subTest(way=way):
                self.rest("reader")
                self.motion(SLOW, way)
                self.win.go("full")
                self.assertEqual(("full", True), (self.store.load_card()["panel"], self.get("animating")))
                self.half()
                self.win.go("reader")
                self.assertEqual(("reader", True), (self.store.load_card()["panel"], self.get("animating")))
                self.win.go("ring")
                self.assertEqual("reader", self.store.load_card()["panel"])     # the ring is no panel

    def test_an_outside_size_change_half_way_is_put_back_to_the_union(self):
        self.rest("ring")
        self.motion(SLOW)
        self.win.go("reader")
        self.half()
        union = shell2.geo(self.win)
        self.assertEqual((union[2], union[3]), (self.win.minimumWidth(), self.win.maximumHeight()))
        self.win.setProperty("width", union[2] + 50)
        wait_until(lambda: shell2.geo(self.win) == union, WAIT_MS)
        self.assertEqual((union, True), (shell2.geo(self.win), self.get("animating")))

    def test_different_scale_factors_snap(self):
        def screens(second):
            return [{"virtualX": 0, "virtualY": 0, "width": 1500, "height": 1040, "devicePixelRatio": 1},
                    {"virtualX": 1500, "virtualY": 0, "width": 420, "height": 1040, "devicePixelRatio": second}]
        for way, _again in itertools.product(WAYS, range(2)):
            with self.subTest(way=way):
                self.rest("ring")
                self.motion(SHORT, way)
                self.win.setProperty("displays", screens(1.5))
                self.win.go("full")
                self.assertEqual((False, "full"), self.get("animating", "shellState"))
                self.ends("full")
                self.win.setProperty("displays", screens(1))
                self.win.go("ring")
                self.assertTrue(self.get("animating"))                         # the same scale: one picture
                self.ends("ring")

    def test_card_drop_between_scales_settles(self):
        self.rest("reader")
        x, y, *_size = self.rect("reader")

        def screens(second):                                   # the dropped card lies on both, its place on the second
            return [{"virtualX": 0, "virtualY": 0, "width": x, "height": 1040, "devicePixelRatio": 1},
                    {"virtualX": x, "virtualY": 0, "width": 1920, "height": 1040, "devicePixelRatio": second}]
        for second, glides in ((1.5, False), (1, True), (1.5, False)):
            with self.subTest(second=second):
                self.rest("reader")
                self.win.setProperty("displays", screens(second))
                self.win.setPosition(x - 200, y)
                self.motion(SLOW)
                self.win.snapCard()
                self.assertEqual((glides, int(glides)), (self.get("animating"), len(self.running())))
                self.assertEqual((x if not glides else x - 200, y), shell2.geo(self.win)[:2])   # at once, no frame between
                if glides:
                    self.half()
                    self.win.setProperty("displays", screens(1.5))             # dropped again, now between two scales
                    self.win.snapCard()
                    self.assertEqual((False, []), (self.get("animating"), self.running()))
                    self.assertEqual(self.rect("reader"), shell2.geo(self.win))
                self.ends("reader")

    def test_a_screen_of_another_scale_on_the_way_settles(self):
        x, y, wide, _high = self.rect("reader")
        left = x - wide - 300                                  # the card's old place, clear of the middle screen

        def screens(middle):                                   # the outer two, where it starts and ends, are alike
            return [{"virtualX": left - 100, "virtualY": 0, "width": wide + 200, "height": 1040, "devicePixelRatio": 1},
                    {"virtualX": x - 200, "virtualY": 0, "width": 100, "height": 1040, "devicePixelRatio": middle},
                    {"virtualX": x - 100, "virtualY": 0, "width": 1920, "height": 1040, "devicePixelRatio": 1}]
        for way, ask, middle in itertools.product(WAYS, ("card", "ring"), (1.5, 1)):
            with self.subTest(way=way, ask=ask, middle=middle):
                self.rest("reader")
                self.win.setProperty("displays", screens(middle))
                self.win.setPosition(left, y)
                self.motion(SLOW, way)
                end = "reader" if ask == "card" else ask
                self.assertGreater(self.rect(end)[0], x - 100)                 # start and end do not touch the middle
                self.win.snapCard() if ask == "card" else self.win.go(ask)
                self.assertEqual((middle == 1, end), self.get("animating", "shellState"))
                if middle != 1:
                    self.assertEqual(self.rect(end), shell2.geo(self.win))
                self.motion(SHORT)
                self.win.setProperty("reducedMotion", True)
                self.ends(end)

    def test_only_a_screen_the_way_enters_settles(self):
        """The way runs down and right; the other screen has its own scale and touches neither end."""
        def cases(a, b):                                       # name, glides (surface, native), x, y, width, height
            (ax, ay, *_size), (bx, by, bw, bh) = a, b
            wide, high = bx + bw - ax, by + bh - ay
            return (("above", (True, True), ax, ay - 500, wide, 500), ("below", (True, True), ax, by + bh, wide, 500),
                    ("left", (True, True), ax - 500, ay, 500, high), ("right", (True, True), bx + bw, ay, 500, high),
                    ("top corner", (False, True), bx, ay, 500, 50), ("low corner", (False, True), ax, by, 50, 500),
                    ("top entered", (False, False), bx, ay, 500, by - 20 - ay),
                    ("low entered", (False, False), ax, by, bx - 20 - ax, 500))
        for way, end, i in itertools.product(WAYS, ("card", "ring"), range(8)):
            self.rest("reader")
            panel = "reader" if end == "card" else end
            goal, size = self.rect(panel), self.rect("reader")[2:]
            far = sum(size) + 200
            old = (goal[0] - far, goal[1] - far, *size)
            name, glides, *other = cases(old, goal)[i]
            with self.subTest(way=way, end=end, screen=name):
                keys = ("virtualX", "virtualY", "width", "height", "devicePixelRatio")
                self.win.setProperty("displays", [dict(zip(keys, (*r, scale))) for r, scale in (
                    (old, 1), (other, 1.5), (goal, 1))])
                self.win.setPosition(*old[:2])
                self.assertEqual(old, shell2.geo(self.win))
                self.motion(SLOW, way)
                self.win.snapCard() if end == "card" else self.win.go(end)
                self.assertEqual((glides[end == "card" or way == "native"], panel), self.get("animating", "shellState"))
                self.win.setProperty("reducedMotion", True)
                self.ends(panel)

    def test_pane_request_during_motion_applied(self):
        saved = QSignalSpy(self.win, SIGNAL("panelSettled(QString)"))
        for way, (start, first, panel) in itertools.product(WAYS, (
                ("ring", "reader", "full"), ("ring", "full", "reader"), ("reader", "ring", "full"),
                ("full", "ring", "reader"), ("reader", "ring", "reader"), ("reader", "card", "full"))):
            with self.subTest(way=way, start=start, first=first, panel=panel):
                self.rest(start)
                self.motion(SLOW, way)
                if first == "card":                                            # a dropped card is on its way
                    x, y, *_size = self.rect(start)
                    self.win.setPosition(x - 200, y)
                    self.win.snapCard()
                else:
                    self.win.go(first)
                self.half()
                before, count = self.outline(way), saved.count()
                self.win.setProperty("windowMs", SHORT)
                self.assertTrue(self.win.go(panel))
                self.assertEqual((True, panel, count + 1), (*self.get("animating", "shellState"), saved.count()))
                for old, new in zip(before, self.outline(way)):                # it goes on from the picture
                    self.assertAlmostEqual(old, new, delta=2)
                self.assertEqual(panel, self.store.load_card()["panel"])
                self.ends(panel)

    def shape(self, name, way="surface") -> tuple:
        """Where `name` is seen at rest, from its rect alone: the ring's disc or the panel inside its shadow."""
        x, y, w, h = self.rect(name)
        by = 0 if way == "native" or name == "full" else self.face.tokens["space_4" if name == "ring" else "space_8"]
        return (x + by, y + by, w - 2 * by, h - 2 * by)

    def test_mid_glide_scale_and_place(self):
        for start, end in SIX:
            with self.subTest(start=start, end=end):
                self.rest(start)
                self.motion(SLOW, "surface")
                self.win.go(end)
                self.half()
                p, now = self.get("p"), self.get("sx", "sy", "tx", "ty")
                a, b, seen = self.shape(start), self.shape(end), self.outline("surface")
                drawn = tuple(one + (two - one) * p for one, two in zip(a, b))   # half way between the two shapes
                panel = self.shape(start if end == "ring" else end)              # the panel that is laid out
                one, two = self.rect(start), self.rect(end)
                by = panel[0] - self.rect(start if end == "ring" else end)[0]    # its place in the window
                want = (drawn[2] / panel[2], drawn[3] / panel[3],
                        drawn[0] - min(one[0], two[0]) - by, drawn[1] - min(one[1], two[1]) - by)
                for name, value, real in zip(("sx", "sy", "tx", "ty"), want, now):
                    self.assertAlmostEqual(value, real, places=3, msg=name)
                for value, real in zip(drawn, seen):
                    self.assertAlmostEqual(value, real, places=1)

    def test_last_sample_near_target(self):
        for way, (start, end) in itertools.product(WAYS, SIX):
            with self.subTest(way=way, start=start, end=end):
                self.rest(start)
                self.motion(SLOW, way)
                self.win.go(end)
                self.running()[0].setProperty("running", False)                # p is set by hand, no clock
                a, b = self.shape(start, way), self.shape(end, way)
                self.assertTrue(any(abs(i - j) > 8 for i, j in zip(a, b)))     # a quarter of the way is no end
                for p in (0.25, 0.5, 0.75, 1):                                 # at 1 it is drawn before settle() puts it there
                    self.win.setProperty("p", p)
                    self.assertTrue(self.get("animating"))
                    for one, two, real in zip(a, b, self.outline(way)):
                        self.assertAlmostEqual(one + (two - one) * p, real, delta=1, msg=p)
                self.win.setProperty("reducedMotion", True)
                self.ends(end)

    def test_native_fade_rises(self):
        for start, end in (("reader", "full"), ("full", "reader"), ("ring", "reader")):
            with self.subTest(start=start, end=end):
                self.rest(start)
                self.motion(SLOW, "native")
                self.win.go(end)
                self.running()[0].setProperty("running", False)                # p is set by hand, no clock
                self.assertTrue(self.get("animating"))
                dim = self.get("dim")
                seen = []
                for p in (0.5, 0.6, 0.75, 0.9, 1):
                    self.win.setProperty("p", p)
                    seen.append(self.get("ink"))
                    self.assertAlmostEqual(dim + (1 - dim) * (2 * p - 1), seen[-1], places=6)
                self.assertEqual(sorted(set(seen)), seen)                      # it only rises
                self.win.setProperty("reducedMotion", True)
                self.ends(end)

    def test_both_off_ways_and_a_missing_ring_rect_change_at_once(self):
        self.motion(0)
        self.win.go("reader")
        self.assertFalse(self.get("animating"))
        self.ends("reader")
        for off, on in (("windowMs", 0), ("reducedMotion", True)):             # switched off half way
            with self.subTest(off=off):
                self.rest("reader")
                self.motion(SLOW)
                self.win.go("full")
                self.half()
                self.win.setProperty(off, on)
                self.assertFalse(self.get("animating"))
                self.ends("full")
        self.rest("reader")
        self.motion(SLOW)
        rects = self.win.property("rects")
        rects = rects.toVariant() if hasattr(rects, "toVariant") else rects
        self.win.setProperty("rects", {k: v for k, v in rects.items() if k != "ring"})
        self.win.go("full")
        self.assertEqual((False, "full"), self.get("animating", "shellState"))
        self.assertFalse(self.win.go("ring"))
        self.win.setProperty("rects", rects)
        self.ends("full")


class ActionTests(_Window):
    """Nothing waits: every read is in the event turn of the action, with the motion at SLOW."""

    def ask(self):
        self.win.setProperty("ctlAsk", "stop")

    def test_keys_reach_the_composer_during_the_morph(self):
        text = self.item("composerText")                       # typing makes a second, unseen item of this name
        for way in WAYS:
            with self.subTest(way=way):
                self.rest("reader")
                text.setProperty("text", "")
                text.forceActiveFocus()
                self.motion(SLOW, way)
                self.win.go("full")
                self.half()
                QTest.keyClick(self.win, Qt.Key.Key_A)
                self.win.go("reader")
                QTest.keyClick(self.win, Qt.Key.Key_B)
                self.assertEqual(("ab", True), (text.property("text"), self.get("animating")))
                self.motion(SHORT)
                self.win.go("full")
                self.ends("full")
                self.assertTrue(text.hasActiveFocus())

    def test_no_action_waits_for_the_motion(self):
        for way in WAYS:
            with self.subTest(way=way):
                self.rest("ring")
                self.motion(SLOW, way)
                self.win.go("reader")
                self.assertEqual(("reader", True), self.get("shellState", "animating"))
                self.assertTrue(self.item("panel").isEnabled())
                self.assertGreaterEqual(self.get("ink"), 0.6)
                self.win.go("full")
                self.assertEqual("full", self.get("shellState"))
                self.ask()                                                      # the question is there at once, at rest
                self.assertEqual((False, "full"), self.get("animating", "shellState"))
                self.assertTrue(self.item("ctlPopup").property("visible"))
                self.item("ctlPopup").close()
                self.win.go("ring")
                self.assertEqual("ring", self.get("shellState"))

    def test_a_queued_panel_is_kept_when_a_question_opens(self):
        for panel, _again in itertools.product(("full", "reader"), range(2)):
            with self.subTest(panel=panel):
                self.rest("reader" if panel == "full" else "full")
                self.motion(SLOW)
                self.win.go("ring")
                self.half()
                self.win.go(panel)
                self.ask()
                self.assertFalse(self.get("animating"))      # the question opens in a panel at rest
                self.item("ctlPopup").close()
                self.ends(panel)
                self.assertEqual(panel, self.store.load_card()["panel"])

    def speaking(self, on):
        self.face._speech_ok = self.face._speaking = on
        self.face.speechChanged.emit()
        self.face.speakingChanged.emit()

    def cards(self, on, **change):
        self.face._cards = {"c1": dict(CARD, **change)} if on else {}
        self.face.cardsChanged.emit()

    def jobs(self, on, key="running", **change):
        self.face._jobs = {"running": [], "queued": [], "done": [], **({key: [dict(JOB, **change)]} if on else {})}
        self.face.jobsChanged.emit()

    def test_job_stop_is_hit_at_its_final_place_in_the_first_frame_of_full(self):
        self.jobs(True)
        self.rest("full")
        shell2.frame(self, self.win)
        button = next(i for i in shell2.walk(self.win.contentItem()) if i.objectName() == "jobStop")
        place = button.mapToScene(QPointF(button.width() / 2, button.height() / 2)).toPoint()  # without motion
        sent = []
        self.face._submit = lambda key, command, busy: sent.append(command)
        for way, start in itertools.product(WAYS, ("ring", "reader")):
            with self.subTest(way=way, start=start):
                sent.clear()
                self.rest(start)
                self.motion(SLOW, way)
                self.win.go("full")
                self.assertEqual((False, self.rect("full")), (self.get("animating"), shell2.geo(self.win)))
                shell2.frame(self, self.win)
                QTest.mouseClick(self.win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, place)
                self.assertEqual([("stop_job", "j1")], [(c["name"], c["job_id"]) for c in sent])

    def test_only_a_job_that_shows_its_stop_button_holds_the_window(self):
        for held, key, change in ((True, "running", {}), (True, "queued", {"state": "sırada"}),
                                  (True, "running", {"state": "durdurulamadı"}),
                                  (False, None, {}), (False, "running", {"stoppable": False}),
                                  (False, "running", {"id": ""}), (False, "running", {"state": "durduruluyor"}),
                                  (False, "done", {"state": "bitti"})):
            with self.subTest(key=key, change=change):
                self.jobs(key is not None, key, **change)
                self.rest("full")
                shell2.frame(self, self.win)
                shown = [i for i in shell2.walk(self.win.contentItem()) if i.objectName() == "jobStop" and i.isVisible()]
                self.assertEqual(held, bool(shown))                            # the pane's own answer
                self.rest("reader")
                self.motion(SLOW)
                self.win.go("full")
                self.assertEqual(not held, self.get("animating"))              # without one it still glides

    def test_stop_button_is_hit_at_its_final_place_in_the_first_frame(self):
        self.rest("reader")
        self.speaking(True)
        shell2.frame(self, self.win)
        place = self.at("susturButton")                                        # where it is without motion
        stops = []
        self.face._play = stops.append
        for way, again in itertools.product(WAYS, (1, 2)):
            with self.subTest(way=way, again=again):
                stops.clear()
                self.rest("ring")
                self.motion(SLOW, way)
                self.win.go("reader")
                self.assertEqual((False, self.rect("reader")), (self.get("animating"), shell2.geo(self.win)))
                shell2.frame(self, self.win)
                QTest.mouseClick(self.win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, place)
                self.assertEqual(["stop"], stops)

    def dictate(self, state) -> None:
        self.listen()
        if state == "notice":
            self.face._service.upload = lambda *_data: port.Refusal("no_engine")
        if state != "listening":
            self.face.talkToggle("button")
        if state == "reviewing":
            done = port.ViewModel((), "idle", "", "yazili", "normal", link="ok",
                                  transcripts=(port.Transcript(dicthide.BLOB, "done", "merhaba"),))
            with mock.patch.object(self.face._service, "view", return_value=done):
                self.face.refresh()

    def test_dictation_cancel_is_hit_at_its_final_place_in_the_first_frame(self):
        bar = self.item("composer")
        button = next(i for i in shell2.walk(bar) if i.objectName() == "cancelTalk")   # the ring's dock has a twin
        flags = ("listening", "transcribing", "reviewing")
        turns = (("ring", "reader"), ("reader", "full"), ("full", "reader"))
        for state, way, (start, end) in itertools.product((*flags, "notice"), WAYS, turns):
            with self.subTest(state=state, way=way, start=start, end=end):
                self.dictate(state)
                self.assertEqual([state == name for name in flags], [bar.property(name) for name in flags])
                self.assertEqual(state == "notice", "dict" in self.face.property("notices"))
                self.rest(end)
                shell2.frame(self, self.win)
                place = button.mapToScene(QPointF(button.width() / 2, button.height() / 2)).toPoint()  # without motion
                self.rest(start)
                self.motion(SLOW, way)
                self.win.go(end)
                self.assertEqual((False, self.rect(end)), (self.get("animating"), shell2.geo(self.win)))
                shell2.frame(self, self.win)
                flow = self.face._dict._flow                                   # both of the button's ways end here
                with mock.patch.object(flow, "cancel", wraps=flow.cancel) as cancel:
                    QTest.mouseClick(self.win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, place)
                self.assertEqual((1, False), (cancel.call_count, bar.property("cancelShown")))
                self.win.go(start)
                self.assertTrue(self.get("animating"))                         # without it the window glides

    def test_window_request_keeps_the_destination(self):
        # Point 32, decided as (A), 24 Dec 14:36: a window request ends the motion at once and keeps the destination.
        for way, (start, end) in itertools.product(WAYS, SIX):
            with self.subTest(way=way, start=start, end=end):
                self.rest(start)
                self.motion(SLOW, way)
                self.win.go(end)
                self.half()
                self.ask()                                                      # the tray asks half way
                shown = start if end == "ring" else end                         # the ring has no room for a question
                self.assertEqual((False, shown), self.get("animating", "shellState"))
                self.assertTrue(self.item("ctlPopup").property("visible"))
                self.assertEqual(self.rect(shown), shell2.geo(self.win))
                self.motion(SHORT)
                self.item("ctlPopup").close()                                   # Vazgeç: the change that ran is not lost
                self.ends(end)
                self.assertEqual(shown, self.store.load_card()["panel"])

    def test_cancel_control_at_ring(self):
        bar = self.item("composer")

        def button():                                                           # the ring's own cancel, in its dock
            return next(i for i in shell2.walk(self.item("dockComposer")) if i.objectName() == "cancelTalk")
        for state, way, start in itertools.product(("listening", "transcribing", "reviewing"), WAYS, ("reader", "full")):
            with self.subTest(state=state, way=way, start=start):
                self.dictate(state)
                self.rest("ring")
                shell2.frame(self, self.win)
                self.assertTrue(button().isVisible())
                size = button().width() / 2, button().height() / 2
                place, geo = button().mapToScene(QPointF(*size)).toPoint(), shell2.geo(self.win)  # without motion
                self.rest(start)
                self.motion(SLOW, way)
                self.win.go("ring")
                self.assertEqual((False, "ring", geo), (*self.get("animating", "shellState"), shell2.geo(self.win)))
                shell2.frame(self, self.win)
                flow = self.face._dict._flow
                with mock.patch.object(flow, "cancel", wraps=flow.cancel) as cancel:
                    QTest.mouseClick(self.win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, place)
                self.assertEqual((1, False), (cancel.call_count, bar.property("cancelShown")))
                self.win.go(start)
                self.assertTrue(self.get("animating"))                          # without it the window glides

    def test_a_card_or_a_stop_button_puts_the_window_at_rest(self):
        for name, begin in (("speaking", self.speaking), ("card", self.cards)):
            with self.subTest(case=name):
                begin(False)
                self.rest("reader")
                self.motion(SLOW)
                self.win.go("full")
                self.half()
                begin(True)                                                    # it comes half way
                self.assertEqual((False, self.rect("full")), (self.get("animating"), shell2.geo(self.win)))
                self.win.go("reader")                                          # it is there before the change
                self.assertEqual((False, self.rect("reader")), (self.get("animating"), shell2.geo(self.win)))
                begin(False)
                self.win.go("full")
                self.assertTrue(self.get("animating"))
        self.rest("reader")
        self.cards(True, canDecide=False)                                      # a decided card holds nothing
        self.motion(SHORT)
        self.win.go("full")
        self.assertTrue(self.get("animating"))
        self.ends("full")


class CardTests(_Window):
    """A waiting approval card of the service, in the real list."""

    def setUp(self) -> None:
        port = shell2.shell.view.port
        self.service = port.FakeService([port.ViewModel(
            (port.Row("j1", "text", "JARVIS", "", "Bir onay bekliyor.", "09:24"),
             port.Row("c1", "approval_card", "JARVIS", "", "Eski yedekler silinecek.", "09:25", card_id="c1",
                      buttons=port.BUTTONS)),
            "idle", "Proje · Konu", "yazili", "reader", link="ok", open_cards=frozenset({"c1"}))])
        with mock.patch.object(shell2.shell, "sample_service", return_value=self.service):
            super().setUp()
        self.face.setConnection("local", "")
        self.face.refresh()

    def test_approval_card_is_hit_at_its_final_place_in_the_first_frame(self):
        self.assertTrue(self.face.property("cards")["c1"]["canDecide"])
        self.rest("reader")
        shell2.frame(self, self.win)
        button = next(i for i in shell2.walk(self.win.contentItem()) if i.objectName() == "cardApproveArea")
        place = button.mapToScene(QPointF(button.width() / 2, button.height() / 2)).toPoint()  # without motion
        for way, again in itertools.product(WAYS, (1, 2)):
            with self.subTest(way=way, again=again):
                self.service.commands.clear()
                self.face._inflight.clear()
                self.rest("ring")
                self.motion(SLOW, way)
                self.win.go("reader")
                self.assertEqual((False, self.rect("reader")), (self.get("animating"), shell2.geo(self.win)))
                shell2.frame(self, self.win)
                QTest.mouseClick(self.win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, place)
                self.assertEqual([("card_tap", "c1", "approve")],
                                 [(c.name, c.card_id, c.choice) for c in self.service.commands])


class HideTests(_Window):
    def setUp(self) -> None:
        super().setUp()
        self.win.setProperty("stowable", True)

    def leaves(self):
        return [o for o in self.running() if class_name(o).startswith("Leave")]

    def shut(self) -> None:
        self.win.close()
        wait_until(lambda: self.win.visibility() == SEEN.Hidden, WAIT_MS)
        self.assertEqual(SEEN.Hidden, self.win.visibility())
        self.assertEqual(([], 1.0, False), (self.running(), self.win.contentItem().opacity(), self.get("stowing")))

    def reopen(self) -> None:
        self.win.show()
        wait_until(lambda: not self.running(), WAIT_MS)
        self.assertEqual((True, 1.0), (self.win.isVisible(), self.win.contentItem().opacity()))

    def test_hide_stops_the_microphone_before_the_picture(self):
        self.rest("reader")
        self.motion(SHORT)
        self.listen()
        seen, stop = [], self.mic.stop

        def noted():
            seen.append((self.win.isVisible(), self.win.contentItem().opacity(), len(self.leaves())))
            return stop()
        self.mic.stop = noted
        self.win.close()
        self.assertEqual([(True, 1.0, 0)], seen)                               # whole picture, no fade begun
        self.assertEqual((True, 1), (self.win.isVisible(), len(self.leaves())))
        wait_until(lambda: self.win.visibility() == SEEN.Hidden, WAIT_MS)
        self.assertEqual((SEEN.Hidden, 1), (self.win.visibility(), len(seen)))
        self.reopen()
        self.shut()
        self.assertEqual(1, len(seen))

    def test_a_microphone_that_does_not_stop_keeps_the_window(self):
        self.rest("reader")
        self.motion(SHORT)
        self.listen()

        def broken():
            raise OSError("device")
        self.mic.stop = broken
        self.win.close()
        self.assertEqual((False, [], True, 1.0), (self.get("stowing"), self.leaves(), self.win.isVisible(),
                                                  self.win.contentItem().opacity()))

    def test_nothing_runs_after_hide(self):
        turns = (("reader", "full"), ("reader", "ring"), ("ring", "reader"))
        for way, how, (start, end) in itertools.product(WAYS, ("close", "hide", "showMinimized"), turns):
            with self.subTest(way=way, how=how, start=start, end=end):
                self.rest(start)
                self.motion(SLOW, way)
                self.win.go(end)
                self.half()
                if how == "close":
                    self.shut()
                else:
                    getattr(self.win, how)()
                    wait_until(lambda: self.win.visibility() in (SEEN.Hidden, SEEN.Minimized), WAIT_MS)
                self.assertEqual(([], False, 0), (self.running(), *self.get("animating", "p")))
                self.back(end)
                self.motion(SLOW, way)
                self.win.hide()
                self.win.go(start)                                             # unseen: at once
                self.assertEqual(([], False), (self.running(), self.get("animating")))
                self.back(start)

    def back(self, name) -> None:
        self.win.showNormal()
        self.assertTrue(wait_until(lambda: len(self.running()) == 1, WAIT_MS), "it did not arrive")
        self.assertTrue(wait_until(lambda: not self.running(), WAIT_MS))
        self.ends(name)

    def test_a_recording_that_starts_half_way_puts_the_window_at_rest(self):
        self.rest("reader")
        self.motion(SLOW)
        self.win.go("full")
        self.half()
        self.listen()
        self.assertEqual((False, self.rect("full")), (self.get("animating"), shell2.geo(self.win)))
        self.win.go("reader")                                                  # and none starts during it
        self.assertEqual((False, self.rect("reader")), (self.get("animating"), shell2.geo(self.win)))

    def test_a_window_wanted_again_during_the_fade_stays(self):
        self.rest("reader")
        self.motion(SHORT)
        tray = mock.Mock(**{"picture.return_value": (QIcon(), True)})          # the real show, no icon is made
        tray_show, _icon = shell2.shell.stow(mock.Mock(), self.win, tray)
        for wanted in (tray_show, lambda: self.win.go("full"), lambda: self.win.setProperty("ctlAsk", "stop"),
                       self.listen):
            self.win.close()
            self.assertEqual((True, 1), (self.get("stowing"), len(self.leaves())))
            wanted()
            self.assertEqual((False, []), (self.get("stowing"), self.leaves()))
            wait_until(lambda: not self.running() and not self.get("animating"), WAIT_MS)
            self.assertEqual((True, 1.0), (self.win.isVisible(), self.win.contentItem().opacity()))
            self.item("ctlPopup").close()


if __name__ == "__main__":
    unittest.main()
