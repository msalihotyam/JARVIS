"""FACEPANE1B: the right pane's frame (RightPane.qml) against a fake `face`; zero QML warnings everywhere."""
from __future__ import annotations

import json
import os
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

os.environ["QT_QPA_PLATFORM"] = "offscreen"
os.environ.setdefault("QT_QUICK_CONTROLS_STYLE", "Basic")

from PySide6.QtCore import (Property, QCoreApplication, QDeadlineTimer, QEvent, QMetaObject, QObject,  # noqa: E402
                            QPointF, Qt, QtMsgType, QUrl, Signal, Slot, qInstallMessageHandler)
from PySide6.QtGui import QFont, QGuiApplication  # noqa: E402
from PySide6.QtQml import QQmlComponent, QQmlEngine  # noqa: E402
import PySide6.QtQuick  # noqa: E402,F401  -- side effect: comp.create() must return a QQuickWindow (contentItem)
from PySide6.QtTest import QSignalSpy, QTest  # noqa: E402
import shiboken6  # noqa: E402

import jarvis.face.view  # noqa: E402,F401  registers the Theme singleton of Arrive.qml
from jarvis.face.tokens import as_qml_dict  # noqa: E402

_APP = QGuiApplication.instance() or QGuiApplication([])
QML = Path(__file__).resolve().parents[1] / "jarvis" / "face" / "qml"
SOURCE = QML / "RightPane.qml"
T = as_qml_dict()
HINT = "JARVIS bir tablo, dosya ya da kod açınca burada yeni sekme olur"
FOOT = ("Yalnız gösterir; konveyör beş dakikada bir günceller, kota harcamaz. "
        "Yeniden başlatma ve acil durdurma telefondaki menüde.")
_MESSAGES: list[str] = []
_SEEN: list[str] = []
_RECORD = [False]


def _audit(event: str, args: tuple) -> None:
    if _RECORD[0] and (event.split(".")[0] in ("socket", "sqlite3", "subprocess", "urllib", "http")
                       or (event == "open" and "jarvis.db" in str(args[0]))):
        _SEEN.append(event)


sys.addaudithook(_audit)


def _message(kind, context, text) -> None:
    from_qml = (context.file or "").endswith(".qml") or (context.category or "").startswith("qml")
    if kind != QtMsgType.QtDebugMsg and (from_qml or re.search(r"\.qml|QML|Binding loop|Polish loop|Layout", text)):
        _MESSAGES.append(text)


qInstallMessageHandler(_message)


class FakeFace(QObject):
    tokensChanged = Signal()
    paneChanged = Signal()
    boardChanged = Signal()

    def __init__(self, **values) -> None:
        super().__init__()
        self.values = {"tokens": T, "pane": {"tab": "kalanlar"},
                       "board": {"state": "ok", "updatedLabel": "2 dk önce güncellendi"}}
        self.values.update(values)
        self.calls: list[tuple] = []

    def set(self, **kw) -> None:
        for key, value in kw.items():
            self.values[key] = value
            getattr(self, key + "Changed").emit()

    tokens = Property("QVariantMap", lambda s: s.values["tokens"], notify=tokensChanged)
    pane = Property("QVariantMap", lambda s: s.values["pane"], notify=paneChanged)
    board = Property("QVariantMap", lambda s: s.values["board"], notify=boardChanged)

    @Slot(str)
    def paneTab(self, name: str) -> None:
        self.calls.append(("paneTab", name))


HOST = """import QtQuick
Window {
    id: win
    property int unknownCount: 0
    property string lastUnknown: ""
    property var probe: null
    property string accJson: ""
    width: 900
    height: 700
    visible: true
    Component { id: kal; Rectangle { objectName: "kalBody"; color: face.tokens.color_surface1 } }
    Component { id: kon; Rectangle { objectName: "konBody"; color: face.tokens.color_surface1 } }
    readonly property int paneBorderWidth: thePane.border.width
    readonly property color paneBorderColor: thePane.border.color
    RightPane {
        id: thePane
        objectName: "rightPane"
        anchors.right: parent.right
        kalanlarItem: %(slot)s
        konveyorItem: %(slot2)s
        onUnknownTab: (value) => { win.unknownCount++; win.lastUnknown = value }
    }
    function readAcc() {
        var a = probe.Accessible
        accJson = JSON.stringify({ tab: a.role === Accessible.PageTab, name: a.name, selected: a.selected,
                                   list: probe.parent.Accessible.role === Accessible.PageTabList })
    }
}
"""


def walk(item):
    yield item
    for child in item.childItems():
        yield from walk(child)


def open_host(slots: bool = True, **values):
    """RightPane in a host window against a fresh FakeFace; returns (face, engine, window)."""
    face = FakeFace(**values)
    engine = QQmlEngine()
    engine.warnings.connect(lambda errors: _MESSAGES.extend(e.toString() for e in errors))
    engine.rootContext().setContextProperty("face", face)
    comp = QQmlComponent(engine, engine)
    names = {"slot": "kal", "slot2": "kon"} if slots else {"slot": "null", "slot2": "null"}
    comp.setData((HOST % names).encode(), QUrl.fromLocalFile(str(QML / "PaneHost.qml")))
    win = None
    try:
        win = comp.create()
        if win is None:
            raise AssertionError(comp.errorString())
        QTest.qWaitForWindowExposed(win)
        win.requestActivate()
        QTest.qWaitForWindowActive(win)
        settle(win)
    except BaseException:
        close_host(win, engine)         # WAITPANE1FIX: the caller never gets win, so close it here
        raise
    return face, engine, win


def close_host(win, engine) -> None:
    if win is not None:
        win.close()
        win.deleteLater()
        drain()
    engine.deleteLater()
    drain()


def drain() -> None:
    """What QTest.qWait does per turn, without the sleep: posted events, then deferred deletes."""
    QCoreApplication.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


def settle(win) -> None:
    """WAITPANE1: wait for one rendered frame (polish, layout and hover done), bounded at 5 s; no fixed sleep."""
    drain()
    frame = QSignalSpy(win.frameSwapped)
    win.update()
    if frame.count() == 0 and not frame.wait(5000):
        raise AssertionError("no frame within 5 s")
    drain()


def wait_for(condition) -> bool:
    """Poll events until condition() holds or a 5 s upper bound (as tests/test_face_astra1e_qml.py)."""
    deadline = QDeadlineTimer(5000)
    while not condition():
        if deadline.hasExpired():
            return False
        QTest.qWait(10)                 # poll step of a condition wait, not a fixed wait
    return True


def hexname(colour) -> str:
    return colour.name().upper()


class Rig(unittest.TestCase):
    slots = True
    start: dict = {}

    def setUp(self) -> None:
        _MESSAGES.clear()
        _SEEN.clear()
        _RECORD[0] = True
        self.win = self.engine = None
        self.addCleanup(self.release)   # WAITPANE1FIX: a raise in setUp skips tearDown, cleanups still run
        self.face, self.engine, self.win = open_host(self.slots, **self.start)
        self.pane = self.item("rightPane")

    def release(self) -> None:
        """Close the host once (tearDown, or this cleanup after a setUp raise) and stop recording."""
        if self.win is not None:
            win, engine, self.win, self.engine = self.win, self.engine, None, None
            close_host(win, engine)
        _RECORD[0] = False

    def tearDown(self) -> None:
        self.release()
        self.assertEqual(_MESSAGES, [], "QML warnings")
        self.assertEqual(_SEEN, [], "file, network or database access")

    def find(self, name: str):
        return next((it for it in walk(self.win.contentItem()) if it.objectName() == name), None)

    def item(self, name: str):
        it = self.find(name)
        if it is None:
            raise AssertionError(f"no item named {name}")
        return it

    def at(self, name: str) -> QPointF:
        """Top-left of an item in pane coordinates."""
        return self.item(name).mapToItem(self.pane, QPointF(0, 0))

    def right(self, name: str) -> float:
        return self.at(name).x() + self.item(name).width()

    def point(self, name: str):
        it = self.item(name)
        return it.mapToScene(QPointF(it.width() / 2, it.height() / 2)).toPoint()

    def click(self, name: str) -> None:
        QTest.mouseClick(self.win, Qt.LeftButton, Qt.NoModifier, self.point(name))
        settle(self.win)

    def set(self, **kw) -> None:
        self.face.set(**kw)
        settle(self.win)

    def color(self, name: str) -> str:
        return hexname(self.item(name).property("color"))

    def acc(self, name: str) -> dict:
        self.win.setProperty("probe", self.item(name))
        QMetaObject.invokeMethod(self.win, "readAcc")
        return json.loads(self.win.property("accJson"))


_LEX = re.compile(r'"(?:[^"\\\n]|\\.)*"|//[^\n]*')


class StaticContract(unittest.TestCase):
    """Negative 2 and the QML contract, read from the source."""

    src = SOURCE.read_text(encoding="utf-8")
    code = _LEX.sub('""', src)

    def test_no_hex_and_no_bare_sizes(self) -> None:
        self.assertIsNone(re.search(r"#[0-9A-Fa-f]{3,8}\b", self.src))
        self.sizes(self.code)

    def test_stop_opacity_061_fails_guard(self) -> None:
        named = "readonly property real stopOpacity: 0.6"
        for wrong in ("0.61", "0.62", "0.60", "0.6.1", "0.6 + 0.1", "0.6 * 2", "0.5", "1",
                      # the expression goes on: on the next line, after a comment or an empty line, in every operator form
                      '0.6 ""\n        / 2', "0.6\n / 2", "0.6\n\n / 2", '0.6\n ""\n / 2', "0.6\n * 2", "0.6\n - 0",
                      "0.6\n + 1", "0.6\n ? 0 : 1", "0.6\n && 0", "0.6\n , 0", "0.6\n > 1", "0.6\n in t",
                      "0.6\n instanceof t", "0.6\n /* */ / 2", "0.6\n [0]", "0.6\n (0)", "0.6\n .x", "0.6\r / 2",
                      "0.6\n as Item", "0.6\n as int", "0.6\n as real", "0.6\n as real / 2", '0.6\n ""\n as Item'):
            code = self.code.replace(named, named[:-3] + wrong)
            self.assertNotEqual(self.code, code)
            with self.subTest(wrong), self.assertRaises(AssertionError):
                self.sizes(code)

    def sizes(self, code: str) -> None:
        named = "readonly property real stopOpacity: 0.6"         # spec R7 of MOTIONPAGE1; no token holds it
        self.assertEqual(1, code.count(named))
        self.assertRegex(code, re.compile(re.escape(named) + r'[ \t]*(?:"")?$', re.M))    # exact: nothing after 0.6
        # nor on a later line: after comments and empty lines comes a new member, not an operator that goes on
        self.assertRegex(code, re.escape(named) + r'(?:\s|"")*(?:\}|(?!(?:in|instanceof|as)\b)[A-Za-z_])')
        code = code.replace(named, "")
        self.assertLessEqual(set(re.findall(r"(?<![\w.])\d+(?:\.\d+)?", code)), {"0", "1", "2"})

    def test_no_timer_hold_or_banned_api(self) -> None:
        self.assertIsNone(re.search(r"\bTimer\s*\{", self.code))
        for word in ("PressAndHold", "XMLHttpRequest", "openUrlExternally", "LocalStorage", "Qt.labs",
                     "http", "createQmlObject", "console."):
            self.assertNotIn(word, self.src)
        self.assertEqual(re.findall(r"^import\s+(\S+)", self.src, re.M), ["QtQuick"])

    def test_every_text_is_plain(self) -> None:
        texts = len(re.findall(r"\bText\s*\{", self.code))
        self.assertGreater(texts, 0)
        self.assertEqual(len(re.findall(r"textFormat:\s*Text\.PlainText\b", self.code)), texts)
        self.assertNotIn("textFormat: Text.RichText", self.code)

    def test_tab_names_face_surface_and_tokens(self) -> None:
        self.assertIn('name: "paneTabKalanlar"', self.src)
        self.assertIn('name: "paneTabKonveyor"', self.src)
        self.assertIn("objectName: modelData.name", self.src)
        self.assertEqual(set(re.findall(r"\bface\.(\w+)", self.code)), {"tokens", "pane", "board", "paneTab"})
        self.assertLessEqual(set(re.findall(r"(?:\bt|\bface\.tokens)\.(\w+)", self.code)), set(T))
        self.assertRegex(self.src, r"radius:\s*t\.space_10\s*// radius 10 per locked design")


class Hygiene(unittest.TestCase):
    """WAITPANE1FIX: one duration shard per class (F1); a setUp raise leaves no window or recording behind (F2)."""

    def test_each_duration_record_in_one_shard(self) -> None:
        shards = Path(__file__).resolve().parents[1] / "scripts" / "test_durations.d"
        owners: dict[str, list[str]] = {}
        for file in sorted(shards.glob("*.json")):
            data = json.loads(file.read_text(encoding="utf-8-sig"))
            for name in ("classes", "tests"):
                for key in data.get(name, {}):
                    if key.startswith(("tests.test_face_pane_qml.", "tests.test_face_astra1e_qml.")):
                        owners.setdefault(name + " " + key, []).append(file.name)
        self.assertIn("classes tests.test_face_pane_qml.Frame", owners)
        self.assertEqual({k: v for k, v in owners.items() if len(v) > 1}, {}, "duplicate duration records")

    def run_inner(self, rig: type) -> unittest.TestResult:
        result = unittest.TestResult()
        rig("test_nothing").run(result)
        return result

    def test_frame_timeout_in_open_host(self) -> None:
        made = []

        def no_frame(win) -> None:
            made.append(win)
            raise AssertionError("no frame within 5 s")

        class Inner(Rig):
            def test_nothing(self) -> None:
                pass

        with mock.patch(__name__ + ".settle", no_frame):
            result = self.run_inner(Inner)
        self.assertEqual(len(result.errors) + len(result.failures), 1)
        self.assertIn("no frame within 5 s", (result.errors + result.failures)[0][1])
        self.assertEqual(len(made), 1)
        self.assertFalse(shiboken6.isValid(made[0]), "window left open")
        self.assertFalse(_RECORD[0], "recording left on")

    def test_raise_after_open_host(self) -> None:
        made = []

        class Inner(Rig):
            def setUp(self) -> None:
                super().setUp()
                made.append((self.win, self.engine))
                raise AssertionError("late setUp failure")

            def test_nothing(self) -> None:
                pass

        result = self.run_inner(Inner)
        self.assertIn("late setUp failure", (result.errors + result.failures)[0][1])
        self.assertEqual(len(made), 1)
        self.assertFalse(shiboken6.isValid(made[0][0]), "window left open")
        self.assertFalse(shiboken6.isValid(made[0][1]), "engine left alive")
        self.assertFalse(_RECORD[0], "recording left on")

    def test_qml_error_in_open_host(self) -> None:
        engines, real = [], QQmlEngine

        def engine() -> QQmlEngine:
            engines.append(real())
            return engines[-1]

        class Inner(Rig):
            def test_nothing(self) -> None:
                pass

        with mock.patch(__name__ + ".HOST", "import QtQuick\nItem {"), mock.patch(__name__ + ".QQmlEngine", engine):
            result = self.run_inner(Inner)
        _MESSAGES.clear()
        self.assertEqual(len(result.errors) + len(result.failures), 1)
        self.assertEqual(len(engines), 1)
        self.assertFalse(shiboken6.isValid(engines[0]), "engine left alive")
        self.assertFalse(_RECORD[0], "recording left on")

    def test_clean_run_releases_once(self) -> None:
        class Inner(Rig):
            def test_nothing(self) -> None:
                pass

        result = self.run_inner(Inner)
        self.assertTrue(result.wasSuccessful(), result.errors + result.failures)
        self.assertFalse(_RECORD[0])


class Frame(Rig):
    """Acceptance 1-2: the pane box, the header and the tabs."""

    def test_pane_box(self) -> None:
        self.assertEqual(self.pane.width(), T["size_pane"])
        self.assertEqual(self.pane.height(), self.win.contentItem().height())
        self.assertEqual(self.color("rightPane"), T["color_surface3"])
        self.assertEqual(self.win.property("paneBorderWidth"), 1)
        self.assertEqual(hexname(self.win.property("paneBorderColor")), T["color_line1"])

    def test_header_and_rule(self) -> None:
        header = self.item("paneHeader")
        self.assertEqual(header.height(), T["size_pane_header"])
        rule = self.item("paneHeaderRule")
        self.assertEqual((rule.height(), rule.width()), (1, header.width()))
        self.assertEqual(self.at("paneHeaderRule").y() + 1, 1 + T["size_pane_header"])
        self.assertEqual(self.color("paneHeaderRule"), T["color_line1"])
        self.assertEqual(self.at("paneTabKalanlar").x(), 1 + T["space_16"])

    def test_tab_shape(self) -> None:
        for name in ("paneTabKalanlar", "paneTabKonveyor"):
            tab, fill, label = self.item(name), self.item(name + "Fill"), self.item(name + "Label")
            self.assertEqual(tab.height(), T["size_control_min"])
            self.assertGreaterEqual(tab.width(), T["size_control_min"])
            self.assertGreaterEqual(tab.width(), label.implicitWidth() + 2 * T["space_14"])
            self.assertEqual(fill.height(), T["size_tab"])
            self.assertEqual(fill.property("radius"), 10)
            self.assertEqual(self.color(name + "Fill"), T["color_surface2"])
            self.assertEqual(label.property("font").pixelSize(), T["type_control_size"])

    def test_active_and_other_tab(self) -> None:
        self.assertEqual(self.color("paneTabKalanlarLabel"), T["color_text1"])
        self.assertEqual(self.item("paneTabKalanlarLabel").property("font").weight(), QFont.DemiBold)
        self.assertTrue(self.item("paneTabKalanlarFill").isVisible())
        self.assertEqual(self.color("paneTabKonveyorLabel"), T["color_text2"])
        self.assertEqual(self.item("paneTabKonveyorLabel").property("font").weight(), QFont.Medium)
        self.assertFalse(self.item("paneTabKonveyorFill").isVisible())

    def test_hover_shows_surface2_only(self) -> None:
        QTest.mouseMove(self.win, self.point("paneTabKonveyor"))
        settle(self.win)
        self.assertTrue(self.item("paneTabKonveyorFill").isVisible())
        self.assertEqual(self.color("paneTabKonveyorLabel"), T["color_text2"])
        QTest.mouseMove(self.win, self.point("paneBody"))
        settle(self.win)
        self.assertFalse(self.item("paneTabKonveyorFill").isVisible())


class TabSource(Rig):
    """Acceptance 3: the active tab comes only from face.pane.tab."""

    def test_click_only_asks(self) -> None:
        self.click("paneTabKonveyor")
        self.assertEqual(self.face.calls, [("paneTab", "konveyor")])
        self.assertEqual(self.pane.property("active"), "kalanlar")
        self.assertEqual(self.color("paneTabKalanlarLabel"), T["color_text1"])
        self.click("paneTabKalanlar")
        self.assertEqual(self.face.calls, [("paneTab", "konveyor"), ("paneTab", "kalanlar")])

    def test_face_pane_switches(self) -> None:
        self.set(pane={"tab": "konveyor"})
        self.assertEqual(self.pane.property("active"), "konveyor")
        # FACECILA11 (F50): the tab label fades over motion_medium; wait for its end, bounded
        wait_for(lambda: (self.color("paneTabKonveyorLabel"), self.color("paneTabKalanlarLabel"))
                 == (T["color_text1"], T["color_text2"]))
        self.assertEqual(self.color("paneTabKonveyorLabel"), T["color_text1"])
        self.assertEqual(self.color("paneTabKalanlarLabel"), T["color_text2"])
        self.assertEqual(self.face.calls, [])

    def test_unknown_value_shows_kalanlar_and_signals(self) -> None:
        self.set(pane={"tab": "konveyor"})
        self.assertEqual(self.win.property("unknownCount"), 0)
        self.set(pane={"tab": "bogus"})
        self.assertEqual(self.pane.property("active"), "kalanlar")
        self.assertEqual((self.win.property("unknownCount"), self.win.property("lastUnknown")), (1, "bogus"))
        self.set(pane={})
        self.assertEqual(self.pane.property("active"), "kalanlar")
        self.assertEqual((self.win.property("unknownCount"), self.win.property("lastUnknown")), (2, ""))
        self.assertTrue(self.item("paneHint").isVisible())


class UnknownAtStart(Rig):
    start = {"pane": {"tab": 7}}

    def test_starts_on_kalanlar_with_signal(self) -> None:
        self.assertEqual(self.pane.property("active"), "kalanlar")
        self.assertGreaterEqual(self.win.property("unknownCount"), 1)  # onCompleted, maybe also the first tabChanged
        self.assertEqual(self.win.property("lastUnknown"), "7")


class Status(Rig):
    """Acceptance 4: the header's right side."""

    start = {"pane": {"tab": "konveyor"}}

    def test_dot_colour_per_state(self) -> None:
        dot = self.item("paneStatusDot")
        self.assertEqual((dot.width(), dot.height()), (T["size_badge"], T["size_badge"]))
        self.assertEqual(self.color("paneStatusDot"), T["color_ok"])
        for board, want in (({"state": "stale", "updatedLabel": "x"}, "color_needs_you"),
                            ({"state": "unknown", "updatedLabel": "x"}, "color_disabled_glyph"),
                            ({"state": "weird"}, "color_disabled_glyph"), ({}, "color_disabled_glyph")):
            self.set(board=board)
            self.assertEqual(self.color("paneStatusDot"), T[want], board)
            self.assertEqual(dot.isVisible(), "updatedLabel" in board, board)

    def test_blank_label_hides_dot_and_label(self) -> None:
        dot, label = self.item("paneStatusDot"), self.item("paneStatusLabel")
        for board in ({}, {"state": "ok"}, {"state": "ok", "updatedLabel": None}, {"state": "ok", "updatedLabel": ""},
                      {"state": "stale", "updatedLabel": " "}, {"state": "ok", "updatedLabel": "\t\n"},
                      {"state": "ok", "updatedLabel": "​"}):
            self.set(board={"state": "ok", "updatedLabel": "2 dk önce güncellendi"})
            self.assertTrue(dot.isVisible() and label.isVisible())
            self.set(board=board)
            self.assertFalse(dot.isVisible(), board)
            self.assertFalse(label.isVisible(), board)
        self.set(board={"state": "ok", "updatedLabel": "0"})
        self.assertTrue(dot.isVisible() and label.isVisible())

    def test_label_beside_dot(self) -> None:
        label = self.item("paneStatusLabel")
        self.assertTrue(label.isVisible())
        self.assertEqual(label.property("text"), "2 dk önce güncellendi")
        self.assertEqual(label.property("font").pixelSize(), T["type_meta_size"])
        self.assertEqual(self.color("paneStatusLabel"), T["color_text2"])
        self.assertEqual(self.right("paneStatusLabel"), T["size_pane"] - 1 - T["space_12"])
        self.assertLess(self.right("paneStatusDot"), self.at("paneStatusLabel").x())
        self.assertFalse(self.item("paneHint").isVisible())

    def test_kalanlar_shows_the_hint_instead(self) -> None:
        self.set(pane={"tab": "kalanlar"})
        hint = self.item("paneHint")
        self.assertTrue(hint.isVisible())
        self.assertFalse(self.item("paneStatusLabel").isVisible())
        self.assertFalse(self.item("paneStatusDot").isVisible())
        self.assertEqual(hint.property("text"), HINT)
        self.assertEqual(hint.property("font").pixelSize(), T["type_meta_size"])
        self.assertEqual(self.color("paneHint"), T["color_text3"])
        self.assertEqual(hint.property("lineCount"), 2)
        self.assertEqual(self.right("paneHint"), T["size_pane"] - 1 - T["space_12"])


class Body(Rig):
    """Acceptance 5: one Loader per tab; only the active one loads."""

    def loaded(self, name: str):
        loader = self.item(name)
        child = loader.property("item")
        return loader.isVisible(), (child.objectName() if child is not None else None)

    def test_only_active_slot_loads(self) -> None:
        self.assertEqual(self.loaded("paneBodyKalanlar"), (True, "kalBody"))
        self.assertEqual(self.loaded("paneBodyKonveyor"), (False, None))
        self.set(pane={"tab": "konveyor"})
        self.assertEqual(self.loaded("paneBodyKalanlar"), (False, None))
        self.assertEqual(self.loaded("paneBodyKonveyor"), (True, "konBody"))


class NullSlots(Body):
    slots = False

    def test_only_active_slot_loads(self) -> None:
        for tab in ("kalanlar", "konveyor"):
            self.set(pane={"tab": tab})
            self.assertEqual(self.loaded("paneBodyKalanlar"), (False, None))
            self.assertEqual(self.loaded("paneBodyKonveyor"), (False, None))


class Footer(Rig):
    """Acceptance 6: the footer note, Konveyör only."""

    def test_footer(self) -> None:
        self.assertFalse(self.item("paneFooter").isVisible())
        self.set(pane={"tab": "konveyor"})
        self.assertTrue(self.item("paneFooter").isVisible())
        rule, text = self.item("paneFooterRule"), self.item("paneFooterText")
        self.assertEqual((rule.height(), self.color("paneFooterRule")), (1, T["color_line1"]))
        self.assertEqual(text.property("text"), FOOT)
        self.assertEqual(text.property("font").pixelSize(), T["type_meta_size"])
        self.assertEqual(self.color("paneFooterText"), T["color_text3"])
        pads = [text.property(p + "Padding") for p in ("top", "left", "right", "bottom")]
        self.assertEqual(pads, [14, 24, 24, 18])
        self.assertEqual(self.at("paneFooter").y() + self.item("paneFooter").height(), self.pane.height() - 1)


class Access(Rig):
    """Acceptance 7: a tab list with selected state; focus order Kalanlar, Konveyör."""

    def test_tab_list_and_selected(self) -> None:
        self.assertEqual(self.acc("paneTabKalanlar"), {"tab": True, "name": "Kalanlar", "selected": True, "list": True})
        self.assertEqual(self.acc("paneTabKonveyor"), {"tab": True, "name": "Konveyör", "selected": False, "list": True})
        self.set(pane={"tab": "konveyor"})
        self.assertFalse(self.acc("paneTabKalanlar")["selected"])
        self.assertTrue(self.acc("paneTabKonveyor")["selected"])

    def test_focus_order_and_keys(self) -> None:
        kal = self.item("paneTabKalanlar")
        self.assertEqual(kal.nextItemInFocusChain(True).objectName(), "paneTabKonveyor")
        kal.forceActiveFocus()
        QTest.keyClick(self.win, Qt.Key_Space)
        settle(self.win)
        self.assertEqual(self.face.calls, [("paneTab", "kalanlar")])
        self.assertEqual(self.pane.property("active"), "kalanlar")


class Negatives(Rig):
    """Negatives 1, 3 and 4."""

    def test_zero_warnings_each_tab_and_empty_board(self) -> None:
        for pane in ({"tab": "konveyor"}, {"tab": "kalanlar"}, {"tab": "nope"}, {}):
            self.set(pane=pane)
            self.assertEqual(_MESSAGES, [], pane)
        self.set(pane={"tab": "konveyor"})
        self.set(board={})
        self.assertEqual(self.item("paneStatusLabel").property("text"), "")
        self.assertEqual(self.color("paneStatusDot"), T["color_disabled_glyph"])
        self.assertEqual(_MESSAGES, [])

    def count(self) -> tuple:
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        self.engine.collectGarbage()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        return len(list(walk(self.win.contentItem()))), len(self.win.findChildren(QObject))

    def test_thousand_switches_do_not_grow(self) -> None:
        for tab in ("konveyor", "kalanlar"):
            self.set(pane={"tab": tab})
        before = self.count()
        for i in range(1000):
            self.face.set(pane={"tab": ("konveyor", "kalanlar")[i % 2]})
        settle(self.win)
        self.assertEqual(self.pane.property("active"), "kalanlar")
        self.assertEqual(self.count(), before)

    def test_huge_label_stays_one_line(self) -> None:
        self.set(pane={"tab": "konveyor"})
        self.set(board={"state": "ok", "updatedLabel": "güncellendi " * 90_000})
        label = self.item("paneStatusLabel")
        self.assertEqual(label.property("lineCount"), 1)
        self.assertEqual(self.pane.width(), T["size_pane"])
        self.assertEqual(self.right("paneStatusLabel"), T["size_pane"] - 1 - T["space_12"])
        self.assertGreaterEqual(self.at("paneStatusDot").x(), self.right("paneTabKonveyor"))
        self.assertTrue(label.property("truncated"))


class NullSlotWarnings(Negatives):
    slots = False


if __name__ == "__main__":
    unittest.main()
