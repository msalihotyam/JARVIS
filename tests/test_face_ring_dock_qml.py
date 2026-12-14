"""FACERINGDOCK1B: the ring-state dock of canvas frame 7 (RingDock.qml).

* StatusRing 72 px bottom-right (24 right, 26 bottom), the 44 px round talk button 12 above it, and the
  mini Composer (460 wide) 16 left of the ring, bottom-aligned, only while a talk turn or a draft is open.
* The dock sends nothing itself; only a ringMic click calls face.talkToggle("ring"). The root takes no mouse.
* Runs offscreen against a fake `face` carrying the real flat tokens; a single QML warning fails.
"""
from __future__ import annotations

import os
import re
import unittest
from pathlib import Path

os.environ["QT_QPA_PLATFORM"] = "offscreen"
os.environ.setdefault("QT_QUICK_CONTROLS_STYLE", "Basic")

from PySide6.QtCore import Property, Q_ARG, QMetaObject, QObject, QPointF, Qt, QUrl, Signal, Slot  # noqa: E402
from PySide6.QtCore import qInstallMessageHandler, QtMsgType  # noqa: E402
from PySide6.QtGui import QColor, QGuiApplication  # noqa: E402
from PySide6.QtQml import QQmlComponent, QQmlEngine  # noqa: E402
from PySide6.QtQuick import QQuickItem  # noqa: E402,F401 - items come back as QQuickItem
from PySide6.QtTest import QSignalSpy, QTest  # noqa: E402

from jarvis.face import view  # noqa: E402,F401
from jarvis.face.tokens import as_qml_dict  # noqa: E402
from tests import qml_contract  # noqa: E402

_APP = QGuiApplication.instance() or QGuiApplication([])

ROOT = Path(__file__).resolve().parents[1]
QML = ROOT / "jarvis" / "face" / "qml"
DOCK_QML = QML / "RingDock.qml"
W, H = 640, 360
TOKENS = as_qml_dict()
_MESSAGES: list[str] = []


def _message(kind, context, text) -> None:
    from_qml = (context.file or "").endswith(".qml") or (context.category or "").startswith("qml")
    if kind != QtMsgType.QtDebugMsg and (from_qml or re.search(r"\.qml|QML|Binding loop|Polish loop", text)):
        _MESSAGES.append(text)


qInstallMessageHandler(_message)


def make_tokens(reduced: bool = False) -> dict:
    out = dict(TOKENS)
    if reduced:
        out.update({k: 0 for k, v in TOKENS.items() if k.startswith("motion_") and "curve" not in k
                    and isinstance(v, int)})
    return out


def composer(state: str = "empty", text: str = "", **kw) -> dict:
    out = {"state": state, "text": text, "canSend": bool(text), "sendReason": "" if text else "empty",
           "talkLabel": "Bitir" if state == "listening" else "Konuş",
           "elapsed": 5 if state == "listening" else 0, "mode": "sesli", "corrections": []}
    out.update(kw)
    return out


SCENES = {"idle": {}, "listening": {"composer": composer("listening")},
          "transcribing": {"composer": composer("transcribing")},
          "understood": {"composer": composer("understood", "Yarın üçte toplantı var mı?",
                                              corrections=[["üç", "üçte"]])},
          "typing": {"composer": composer("typing", "Yarın")}, "no_talk": {"talkAvailable": False}}


class FakeFace(QObject):
    """The `face` context object of the QML contract, with recording slots and settable values."""
    tokensChanged = Signal()
    ringChanged = Signal()
    linkChanged = Signal()
    talkAvailableChanged = Signal()
    attachAvailableChanged = Signal()
    levelsChanged = Signal()
    composerChanged = Signal()
    toggled = Signal(str)

    def __init__(self, reduced: bool = False, **values) -> None:
        super().__init__()
        self.values = {"tokens": make_tokens(reduced), "composer": composer(), "ring": "idle", "link": "ok",
                       "talkAvailable": True, "attachAvailable": True, "levels": []}
        self.values.update(values)
        self.calls: list[tuple] = []

    def set(self, **kw) -> None:
        for key, value in kw.items():
            self.values[key] = value
            getattr(self, key + "Changed").emit()

    tokens = Property("QVariantMap", lambda s: s.values["tokens"], notify=tokensChanged)
    ring = Property(str, lambda s: s.values["ring"], notify=ringChanged)
    link = Property(str, lambda s: s.values["link"], notify=linkChanged)
    talkAvailable = Property(bool, lambda s: s.values["talkAvailable"], notify=talkAvailableChanged)
    attachAvailable = Property(bool, lambda s: s.values["attachAvailable"], notify=attachAvailableChanged)
    levels = Property("QVariantList", lambda s: s.values["levels"], notify=levelsChanged)
    composer = Property("QVariantMap", lambda s: s.values["composer"], notify=composerChanged)

    @Slot(str)
    def talkToggle(self, source: str) -> None:
        self.calls.append(("talkToggle", source))
        self.toggled.emit(source)

    @Slot(str)
    def textEdited(self, text: str) -> None:
        self.calls.append(("textEdited", text))

    @Slot()
    def send(self) -> None:
        self.calls.append(("send",))

    @Slot()
    def talkCancel(self) -> None:
        self.calls.append(("talkCancel",))

    @Slot(str)
    def modeSet(self, mode: str) -> None:
        self.calls.append(("modeSet", mode))

    @Slot()
    def undoCorrections(self) -> None:
        self.calls.append(("undoCorrections",))

    @Slot(str)
    def copyText(self, entry_id: str) -> None:
        self.calls.append(("copyText", entry_id))

    @Slot(str)
    def linkActivated(self, url: str) -> None:
        self.calls.append(("linkActivated", url))


class BareFace(QObject):
    """A `face` without a composer property (PySide QObject fakes cannot be subclassed safely)."""
    tokensChanged = Signal()

    def __init__(self, reduced: bool = False) -> None:
        super().__init__()
        self.values = {"tokens": make_tokens(reduced)}
        self.calls: list[tuple] = []

    tokens = Property("QVariantMap", lambda s: s.values["tokens"], notify=tokensChanged)

    @Slot(str)
    def talkToggle(self, source: str) -> None:
        self.calls.append(("talkToggle", source))


HOST = """import QtQuick
Window {
    id: win
    width: %d; height: %d; visible: true
    color: face.tokens.color_base
    property string lastAcc: ""
    property string lastPen: ""
    property int opened: 0
    RingDock { objectName: "dock"; onAnswerOpened: win.opened += 1 }
    function acc(name) {
        var walk = function (it) {
            if (it.objectName === name) return it
            for (var i = 0; i < it.children.length; i++) { var f = walk(it.children[i]); if (f) return f }
            return null
        }
        var it = walk(win.contentItem)
        lastAcc = it ? it.Accessible.name : ""
        lastPen = it && it.border ? it.border.width + " " + it.border.color : ""
    }
}
""" % (W, H)


def find(win, name: str):
    todo = [win.contentItem()]
    while todo:
        it = todo.pop()
        if it.objectName() == name:
            return it
        todo.extend(it.childItems())
    return None


def rect(win, it) -> tuple[float, float, float, float]:
    p = it.mapToItem(win.contentItem(), QPointF(0, 0))
    return p.x(), p.y(), it.width(), it.height()


def colour(key: str) -> QColor:
    return QColor(TOKENS[key])


def near(px: QColor, c: QColor, tol: int = 3) -> bool:
    return max(abs(px.red() - c.red()), abs(px.green() - c.green()), abs(px.blue() - c.blue())) <= tol


class Rig(unittest.TestCase):
    def setUp(self) -> None:
        self.opened: list = []
        _MESSAGES.clear()

    def tearDown(self) -> None:
        for _face, engine, win in self.opened:
            win.close()
            win.deleteLater()
            engine.deleteLater()
        QTest.qWait(1)
        self.assertEqual(_MESSAGES, [], "QML warnings")

    def open(self, cls=FakeFace, reduced: bool = False, **values):
        face = cls(reduced, **values)
        engine = QQmlEngine()
        engine.warnings.connect(lambda errors: _MESSAGES.extend(e.toString() for e in errors))
        engine.rootContext().setContextProperty("face", face)
        comp = QQmlComponent(engine, engine)
        comp.setData(HOST.encode(), QUrl.fromLocalFile(str(QML / "RingDockHost.qml")))
        win = comp.create()
        if win is None:
            raise AssertionError(comp.errorString())
        QTest.qWaitForWindowExposed(win)
        QTest.qWait(50)
        self.opened.append((face, engine, win))
        self.face, self.win = face, win
        return win

    def item(self, name: str):
        return find(self.win, name)

    def acc(self, name: str) -> str:
        QMetaObject.invokeMethod(self.win, "acc", Q_ARG("QVariant", name))
        return self.win.property("lastAcc")

    def pen(self, name: str) -> tuple:
        self.acc(name)
        width, color = self.win.property("lastPen").split()
        return float(width), QColor(color)

    def click(self, x: float, y: float) -> None:
        QTest.mouseClick(self.win, Qt.LeftButton, Qt.NoModifier, QPointF(x, y).toPoint())
        QTest.qWait(10)

    def hover(self, name: str | None = None) -> None:
        """Move the mouse onto the middle of item `name`, or onto the empty top-left corner."""
        x, y = 10, 10
        if name:
            x, y, w, h = rect(self.win, self.item(name))
            x, y = x + w / 2, y + h / 2
        QTest.mouseMove(self.win, QPointF(x, y).toPoint())
        QTest.qWait(20)

    def show_strip(self, minutes: float = 3):
        """What RingWindow does when a reply lands in the ring state (FACECILA7)."""
        dock = self.item("dock")
        dock.setProperty("answerMinutes", minutes)
        dock.setProperty("answerShown", True)
        QTest.qWait(30)
        return dock


class LayoutTests(Rig):
    def test_answer_strip_left_of_ring_and_centred_on_it(self) -> None:
        # FACECILA7-PS: the strip sits space_16 left of the ring, centred on it; the dock reports its width
        self.open()
        dock = self.show_strip(3)
        rx, ry, _, rh = rect(self.win, self.item("dockRing"))
        x, y, w, h = rect(self.win, self.item("answerStrip"))
        self.assertGreater(w, 0)
        self.assertAlmostEqual(rx - (x + w), TOKENS["space_16"], places=3)
        self.assertAlmostEqual(y + h / 2, ry + rh / 2, delta=0.5)  # anchors align centred items to whole pixels
        self.assertAlmostEqual(dock.property("stripWidth"), w, places=3)
        self.assertIn("3", self.item("answerMinutes").property("text"))
        self.assertEqual(self.acc("answerOpen"), "Aç")

    def test_dock_fills_window_and_ring_sits_bottom_right(self) -> None:
        self.open(ring="thinking")
        dock, ring = self.item("dock"), self.item("dockRing")
        self.assertEqual((dock.width(), dock.height()), (W, H))
        x, y, w, h = rect(self.win, ring)
        self.assertEqual((w, h), (TOKENS["size_ring"], TOKENS["size_ring"]))
        self.assertEqual(W - (x + w), TOKENS["space_24"])
        self.assertEqual(H - (y + h), TOKENS["space_24"] + 2)
        self.assertEqual(ring.property("mood"), "thinking")

    def test_mic_round_centred_above_ring(self) -> None:
        self.open()
        rx, ry, rw, _ = rect(self.win, self.item("dockRing"))
        x, y, w, h = rect(self.win, self.item("ringMic"))
        self.assertEqual((w, h), (TOKENS["size_control_min"],) * 2)
        self.assertEqual(x + w / 2, rx + rw / 2)
        self.assertEqual(ry - (y + h), TOKENS["space_12"])
        body = self.item("ringMicFace")
        self.assertEqual(body.property("radius"), w / 2)
        self.assertEqual(body.property("color"), colour("color_surface1"))
        self.assertEqual(self.pen("ringMicFace"), (1, colour("color_line2")))
        glyph = self.item("ringMicGlyph")
        self.assertTrue(glyph.isVisible())
        self.assertEqual((glyph.width(), glyph.height()), (TOKENS["size_glyph"],) * 2)
        self.assertFalse(self.item("ringMicStop").isVisible())
        self.assertFalse(self.item("ringMicHalo").isVisible())
        self.assertEqual(self.acc("ringMic"), "Konuş")

    def test_mic_while_listening(self) -> None:
        self.open(composer=composer("listening"), levels=[1.0])
        body, stop = self.item("ringMicFace"), self.item("ringMicStop")
        self.assertEqual(body.property("color"), colour("color_accent_surface"))
        self.assertEqual(self.pen("ringMicFace"), (1, colour("color_accent")))
        self.assertFalse(self.item("ringMicGlyph").isVisible())
        self.assertTrue(stop.isVisible())
        self.assertEqual((stop.width(), stop.height(), stop.property("radius")), (TOKENS["space_12"],) * 2 + (2,))
        self.assertEqual(stop.property("color"), colour("color_accent"))
        halo = self.item("ringMicHalo")
        self.assertTrue(halo.isVisible())
        self.assertEqual(halo.property("color"), colour("color_accent_line"))
        self.assertEqual(halo.property("spread"), 2 * TOKENS["space_4"])
        self.assertEqual(self.acc("ringMic"), "Bitir")

    def test_halo_still_under_reduced_motion(self) -> None:
        self.open(reduced=True, composer=composer("listening"), levels=[1.0])
        self.assertEqual(self.item("ringMicHalo").property("spread"), TOKENS["space_4"])

    def test_composer_left_of_ring_bottom_aligned(self) -> None:
        self.open(composer=composer("typing", "Yarın"))
        rx, ry, _, rh = rect(self.win, self.item("dockRing"))
        comp = self.item("dockComposer")
        x, y, w, h = rect(self.win, comp)
        self.assertEqual(comp.property("variant"), "mini")
        self.assertEqual(w, TOKENS["size_mini_box"])
        self.assertEqual(rx - (x + w), TOKENS["space_16"])
        self.assertEqual(y + h, ry + rh)


class PresenceTests(Rig):
    def test_composer_exists_only_while_open(self) -> None:
        for state, text, shown in [("listening", "", True), ("transcribing", "", True), ("understood", "a", True),
                                   ("typing", "a", True), ("empty", "a", True), ("empty", "", False),
                                   ("typing", "", False)]:
            with self.subTest(state=state, text=text):
                self.open(composer=composer(state, text))
                self.assertEqual(self.item("dockComposer") is not None, shown)

    def test_composer_follows_state_changes(self) -> None:
        self.open()
        self.assertIsNone(self.item("dockComposer"))
        self.face.set(composer=composer("listening"))
        QTest.qWait(30)
        self.assertIsNotNone(self.item("dockComposer"))
        self.face.set(composer=composer())
        QTest.qWait(30)
        self.assertIsNone(self.item("dockComposer"))

    def test_no_talk_means_no_mic(self) -> None:
        self.open(talkAvailable=False)
        self.assertIsNone(self.item("ringMic"))
        self.face.set(talkAvailable=True)
        QTest.qWait(30)
        self.assertIsNotNone(self.item("ringMic"))

    def test_zero_warnings_in_every_scene(self) -> None:
        for name, values in SCENES.items():
            with self.subTest(scene=name):
                self.open(**values)
        self.open(BareFace)  # no composer and no talkAvailable: ring only
        self.assertIsNone(self.item("dockComposer"))
        self.assertIsNone(self.item("ringMic"))
        self.assertIsNotNone(self.item("dockRing"))

    def test_answer_strip_only_while_shown_and_the_box_closed(self) -> None:
        # FACECILA7-PS: answerShown shows the strip; an open box beats it and it comes back when the box closes
        self.open()
        self.assertIsNone(self.item("answerStrip"))
        dock = self.show_strip()
        self.assertIsNotNone(self.item("answerStrip"))
        for value, shown in ((composer("typing", "a"), False), (composer("listening"), False),
                             (composer("empty", "a"), False), (composer(), True), (composer("typing", ""), True)):
            self.face.set(composer=value)
            QTest.qWait(30)
            with self.subTest(state=value["state"], text=value["text"]):
                self.assertEqual(self.item("answerStrip") is not None, shown)
                self.assertEqual(self.item("dockComposer") is not None, not shown)
        dock.setProperty("answerShown", False)
        QTest.qWait(30)
        self.assertIsNone(self.item("answerStrip"))
        self.assertEqual(self.face.calls, [])


class InputTests(Rig):
    def test_only_open_fires_answer_opened_once_and_calls_nothing(self) -> None:
        # FACECILA7-PS: "Aç" opens the answer once; the title and the dock call no face slot
        self.open()
        self.show_strip()
        x, y, w, h = rect(self.win, self.item("answerTitle"))
        self.click(x + w / 2, y + h / 2)
        self.assertEqual(self.win.property("opened"), 0)
        x, y, w, h = rect(self.win, self.item("answerOpen"))
        self.click(x + w / 2, y + h / 2)
        self.assertEqual(self.win.property("opened"), 1)
        self.assertEqual(self.face.calls, [])

    def test_hover_faces_on_mic_and_open(self) -> None:
        # FACECILA7-PS (F46): hovering the mic or "Aç" gives surface2; leaving gives the resting face back
        self.open()
        self.show_strip()
        mic, button = self.item("ringMicFace"), self.item("answerOpen")
        self.hover("ringMic")
        self.assertEqual(mic.property("color"), colour("color_surface2"))
        self.hover()
        self.assertEqual(mic.property("color"), colour("color_surface1"))
        self.hover("answerOpen")
        self.assertEqual(button.property("color"), colour("color_surface2"))
        self.hover()
        self.assertEqual(button.property("color").alpha(), 0)
        self.assertEqual((self.face.calls, self.win.property("opened")), ([], 0))

    def test_hover_keeps_the_accent_while_listening(self) -> None:
        # FACECILA7-PS (F46): hover never paints over the listening face
        self.open(composer=composer("listening"), levels=[1.0])
        for name in ("ringMic", None):
            self.hover(name)
            self.assertEqual(self.item("ringMicFace").property("color"), colour("color_accent_surface"))

    def test_mic_click_toggles_once(self) -> None:
        self.open()
        spy = QSignalSpy(self.face.toggled)
        x, y, w, h = rect(self.win, self.item("ringMic"))
        self.click(x + w / 2, y + h / 2)
        self.assertEqual(spy.count(), 1)
        self.assertEqual(spy.at(0), ["ring"])
        self.assertEqual(self.face.calls, [("talkToggle", "ring")])

    def test_dock_sends_nothing_and_is_click_through(self) -> None:
        self.open()
        for name, values in SCENES.items():
            self.face.set(**{"composer": composer(), "talkAvailable": True, **values})
            QTest.qWait(20)
        self.face.set(composer=composer(), talkAvailable=True)
        QTest.qWait(20)
        dock = self.item("dock")
        self.assertEqual(dock.acceptedMouseButtons(), Qt.NoButton)
        self.assertIsNone(dock.childAt(10, 10))
        self.click(10, 10)
        x, y, w, h = rect(self.win, self.item("dockRing"))
        self.click(x + w / 2, y + h / 2)
        self.assertEqual(self.face.calls, [])


class ColourTests(Rig):
    ACCENTS = ("color_accent", "color_accent_surface", "color_accent_line")

    def accent_outside(self, allowed: list[tuple]) -> list[tuple]:
        shot = self.win.grabWindow()
        accents = [colour(k) for k in self.ACCENTS]
        bad = []
        for y in range(0, shot.height(), 2):
            for x in range(0, shot.width(), 2):
                if any(ax - 1 <= x <= ax + aw + 1 and ay - 1 <= y <= ay + ah + 1 for ax, ay, aw, ah in allowed):
                    continue
                px = shot.pixelColor(x, y)
                if any(near(px, a) for a in accents):
                    bad.append((x, y))
        return bad

    def test_accent_only_on_mic_while_listening(self) -> None:
        self.open()
        ring = rect(self.win, self.item("dockRing"))
        mx, my, mw, mh = rect(self.win, self.item("ringMic"))
        shot = self.win.grabWindow()
        self.assertTrue(near(shot.pixelColor(int(mx + 6), int(my + mh / 2)), colour("color_surface1")))
        self.assertEqual(self.accent_outside([ring, (mx, my, mw, mh)]), [])
        self.face.set(composer=composer("listening"))
        QTest.qWait(50)
        shot = self.win.grabWindow()
        self.assertTrue(near(shot.pixelColor(int(mx + 6), int(my + mh / 2)), colour("color_accent_surface")))
        spread = TOKENS["space_4"] * 2
        halo = (mx - spread, my - spread, mw + 2 * spread, mh + 2 * spread)
        comp = rect(self.win, self.item("dockComposer"))
        self.assertEqual(self.accent_outside([ring, halo, comp]), [])


class ContractTests(unittest.TestCase):
    text = DOCK_QML.read_text(encoding="utf-8")

    def test_contract_checker_passes(self) -> None:
        self.assertEqual(qml_contract.check(self.text, ("ringMic",)), [])

    def test_no_timer_hold_log_or_keys(self) -> None:
        for word in ("Timer", "onPressAndHold", "console.", "Shortcut", "Keys."):
            self.assertNotIn(word, self.text)

    def test_no_network_file_or_python(self) -> None:
        banned = r"XMLHttpRequest|openUrlExternally|FileDialog|Clipboard|grabToImage|http:|https:|file:|Qt\.labs"
        self.assertIsNone(re.search(banned, self.text))
        self.assertEqual(re.findall(r"^\s*import\s+(\S+)", self.text, re.M), ["QtQuick", "QtQuick.Shapes"])
        names = set(re.findall(r"\b([a-z]\w*)\.\w+", re.sub(r'"[^"]*"|//[^\n]*', "", self.text)))
        self.assertLessEqual(names, {"face", "dock", "ring", "parent", "c", "t", "l", "anchors", "border"})


if __name__ == "__main__":
    unittest.main()
