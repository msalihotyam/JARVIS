"""FACEBAR1: the bottom bar of canvas frame 5 (Composer.qml with TalkButton, ModeSwitch, SendButton, Waveform).

* One body at three widths (720 reader card, 736 full screen, 460 ring box = "mini"); it draws face.composer
  and calls face slots only; colour only on the listening talk button and on Send when canSend.
* Driven by a fake `face` (FACEVIEW1 is not awaited); tokens carry exactly the contract names and values.
* Zero QML warnings in every state and width; no file, network, clipboard or database access.
* `python tests/test_face_composer_qml.py --shots` writes offscreen screenshots to build/face_shots/FACEBAR1/.
"""
from __future__ import annotations

import dataclasses
import gc
import json
import math
import os
import re
import sys
import time
import unittest
import weakref
from unittest import mock
from pathlib import Path

os.environ["QT_QPA_PLATFORM"] = "offscreen"                 # an inherited platform must not win
os.environ.setdefault("QT_QUICK_CONTROLS_STYLE", "Basic")
if "--shots" in sys.argv:
    os.environ["QT_QUICK_BACKEND"] = "software"           # offscreen grabs need the software scene graph

from PySide6.QtCore import (Property, Q_ARG, QDeadlineTimer, QEvent, QMetaObject, QObject, QPointF,  # noqa: E402
                            Qt, QtMsgType, QUrl, Signal, Slot, qInstallMessageHandler)
from PySide6.QtGui import (QColor, QGuiApplication, QImage, QInputMethodEvent, QKeyEvent,  # noqa: E402
                           QPainter)
from PySide6.QtQml import QQmlComponent, QQmlEngine, QQmlProperty, qmlEngine  # noqa: E402
from PySide6.QtQuick import QQuickItem, QQuickWindow  # noqa: E402,F401 - items come back as QQuickItem
from PySide6.QtTest import QSignalSpy, QTest  # noqa: E402
from shiboken6 import getAllValidWrappers  # noqa: E402

from jarvis.face import speak_player, view  # noqa: E402,F401 - ASTRA1BRFIX: registers the JarvisFace Theme singleton
from jarvis.face.tokens import as_qml_dict  # noqa: E402
from tests.adversarial import HOSTILE_TEXT  # noqa: E402

_APP = QGuiApplication.instance() or QGuiApplication([])

ROOT = Path(__file__).resolve().parents[1]
QML = ROOT / "jarvis" / "face" / "qml"
OWNED = ["Composer.qml", "TalkButton.qml", "ModeSwitch.qml", "SendButton.qml", "Waveform.qml"]
WIDTHS = {"window": 720, "full": 736, "mini": 460}  # ASTRAFIX5SRB-PS: the Astra axis (cila1 acc 2)
STATES = ["empty", "typing", "listening", "transcribing", "understood"]
SHOTS = ROOT / "build" / "face_shots" / "FACEBAR1"

_SEEN: list[str] = []
_RECORD = [False]
_MESSAGES: list[str] = []
OPEN_LIMIT_MS = 30_000  # FLAKE10: one outer limit for a host window to be exposed and active, a slow CI runner included


def _audit(event: str, args: tuple) -> None:
    if not _RECORD[0]:
        return
    if event == "open" and ("jarvis.db" in str(args[0]) or re.search(r"[wax+]", str(args[1] or ""))):
        _SEEN.append(f"{event} {args[0]!r} {args[1]!r}")
    elif event.split(".")[0] in ("socket", "sqlite3", "subprocess", "urllib", "http", "winreg"):
        _SEEN.append(event)


sys.addaudithook(_audit)


def _message(kind, context, text) -> None:
    from_qml = (context.file or "").endswith(".qml") or (context.category or "").startswith("qml")
    if kind != QtMsgType.QtDebugMsg and (from_qml or re.search(r"\.qml|QML|Binding loop|Polish loop|Layout", text)):
        _MESSAGES.append(text)


qInstallMessageHandler(_message)

COLORS = {"base": "#0B0E13", "surface1": "#11161D", "surface2": "#171D26", "surface3": "#0E1218",
          "line1": "#1B222C", "line2": "#232B36", "text1": "#E7ECF2", "text2": "#AAB4C0", "text3": "#8793A1",
          "text_soft": "#C4CCD6", "accent": "#5BC8F5", "accent_ink": "#06202C", "accent_surface": "#0F1C24",
          "accent_line": "#1D3A4A", "needs_you": "#F2B34A", "error": "#F2777F", "ok": "#6FD3A3",
          "disabled_glyph": "#5E6978", "link": "#7FD3F7", "link_hover": "#A6E1FA",
          "line_menu": "#2A3442", "danger_text": "#F2B5BA"}                       # FACEATTCHIP1
TYPE = {"body": (16, 26), "h2": (22, 30), "h3": (17, 26), "code": (14.5, 22), "small": (13, 20),
        "label": (12.5, 16), "turn": (16, 26), "cell": (15, 24), "meta": (13, 20), "control": (14, 20)}
RADIUS = {"panel": 12, "composer": 16, "control": 12, "code": 5, "pill": 999, "button": 10}
SPACE = [4, 6, 8, 10, 12, 14, 16, 20, 24]
MOTION = {"fast": 120, "medium": 200, "slow": 320}
CURVE = {"x1": 0.2, "y1": 0, "x2": 0, "y2": 1}
ACCENTS = {COLORS[k].lower() for k in ("accent", "accent_ink", "accent_surface", "accent_line")}


def make_tokens(reduced: bool = False) -> dict:
    out = {f"color_{k}": v for k, v in COLORS.items()}
    for k, (size, line) in TYPE.items():
        out[f"type_{k}_size"], out[f"type_{k}_line"] = size, line
    out.update({f"radius_{k}": v for k, v in RADIUS.items()})
    out.update({f"space_{v}": v for v in SPACE})
    out.update({f"motion_{k}": 0 if reduced else v for k, v in MOTION.items()})
    out.update({f"motion_curve_{k}": v for k, v in CURVE.items()})
    out.update({"size_glyph": 18, "ring_outer_w": 1.5})                 # FACECILA5: mic and attach glyphs
    out.update({"size_control_min": 44, "size_chip": 24, "size_attach_name_max": 240, "size_attach_menu_w": 252,
                "type_label_weight": 600})                           # FACEATTCHIP1: chips, menu, IconButton
    out["type_family_sans"] = "Inter"                                # ASTRA1BR: Composer text family
    for k, v in as_qml_dict().items():                               # ASTRA1BRFIX: the keys Theme.qml reads
        if k.startswith(("color_", "type_", "space_", "radius_", "size_", "shadow_")):
            out.setdefault(k, v)
    return out


def make_composer(state: str = "empty", text: str = "", can_send: bool = False, **kw) -> dict:
    out = {"state": state, "text": text, "canSend": can_send, "sendReason": "" if can_send else "empty",
           "talkLabel": "Bitir" if state == "listening" else "Konuş",
           "elapsed": 65 if state == "listening" else None, "mode": "sesli", "corrections": []}
    out.update(kw)
    return out


LEVELS = [0.15, 0.4, 0.8, 0.55, 1.0, 0.3, 0.65, 0.2, 0.9, 0.45]
VIEW = {"empty": make_composer("empty"),
        "typing": make_composer("typing", "Yarın saat üçte toplantı var mı?", True),
        "listening": make_composer("listening"),
        "transcribing": make_composer("transcribing"),
        "understood": make_composer("understood", "Yarın saat üçte toplantı var mı?", True,
                                    corrections=[["üç", "üçte"]])}


class FakeFace(QObject):
    """The `face` context object of the QML contract, with recording slots and settable values."""
    tokensChanged = Signal()
    composerChanged = Signal()
    linkChanged = Signal()
    talkAvailableChanged = Signal()
    attachAvailableChanged = Signal()
    levelsChanged = Signal()
    draftChipsChanged = Signal()
    shotBusyChanged = Signal()
    phoneReadyChanged = Signal()
    speechAvailableChanged = Signal()
    speakingChanged = Signal()
    fileAttachAvailableChanged = Signal()

    def __init__(self, reduced: bool = False, **values) -> None:
        super().__init__()
        self.values = {"tokens": make_tokens(reduced), "composer": make_composer(), "link": "ok",
                       "talkAvailable": True, "attachAvailable": True, "levels": [],
                       "draftChips": [], "shotBusy": False, "phoneReady": False,
                       "speechAvailable": True, "speaking": False, "fileAttachAvailable": False}
        self.values.update(values)
        self.calls: list[tuple] = []

    def set(self, **kw) -> None:
        for key, value in kw.items():
            self.values[key] = value
            getattr(self, key + "Changed").emit()

    echo = True                                           # False: a model that does not write the edit back
    tokens = Property("QVariantMap", lambda s: s.values["tokens"], notify=tokensChanged)
    composer = Property("QVariantMap", lambda s: s.values["composer"], notify=composerChanged)
    link = Property(str, lambda s: s.values["link"], notify=linkChanged)
    talkAvailable = Property(bool, lambda s: s.values["talkAvailable"], notify=talkAvailableChanged)
    attachAvailable = Property(bool, lambda s: s.values["attachAvailable"], notify=attachAvailableChanged)
    levels = Property("QVariantList", lambda s: s.values["levels"], notify=levelsChanged)
    draftChips = Property("QVariant", lambda s: s.values["draftChips"], notify=draftChipsChanged)  # None: undefined
    shotBusy = Property(bool, lambda s: s.values["shotBusy"], notify=shotBusyChanged)
    phoneReady = Property(bool, lambda s: s.values["phoneReady"], notify=phoneReadyChanged)
    speechAvailable = Property(bool, lambda s: s.values["speechAvailable"], notify=speechAvailableChanged)
    speaking = Property(bool, lambda s: s.values["speaking"], notify=speakingChanged)
    fileAttachAvailable = Property(bool, lambda s: s.values["fileAttachAvailable"],   # FILEATT1FIX
                                   notify=fileAttachAvailableChanged)

    @Slot()
    def stopSpeaking(self) -> None:
        self.calls.append(("stopSpeaking",))

    @Slot(str)
    def textEdited(self, text: str) -> None:
        self.calls.append(("textEdited", text))
        if self.echo:
            self.values["composer"] = {**self.values["composer"], "text": text}   # the model echoes the text back
            self.composerChanged.emit()

    @Slot()
    def send(self) -> None:
        self.calls.append(("send",))

    @Slot(str)
    def talkToggle(self, source: str) -> None:
        self.calls.append(("talkToggle", source))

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

    @Slot()
    def attachScreenshot(self) -> None:
        self.calls.append(("attachScreenshot",))

    @Slot(str)
    def detach(self, attachment_id: str) -> None:
        self.calls.append(("detach", attachment_id))

    @Slot(str)
    def sendToPhone(self, attachment_id: str) -> None:
        self.calls.append(("sendToPhone", attachment_id))


HOST = """import QtQuick
Window {
    id: win
    property string auditJson: ""
    property int attachCount: 0
    width: %(w)d + 2 * face.tokens.space_24
    height: %(h)d
    color: face.tokens.color_base
    visible: true
    Composer {
        id: comp
        objectName: "composer"
        variant: "%(v)s"
        x: face.tokens.space_24
        width: %(w)d
        anchors.bottom: parent.bottom
        anchors.bottomMargin: face.tokens.space_24
        onAttachRequested: win.attachCount++
    }
    function owner(it) {
        for (var p = it; p; p = p.parent)
            if (p.objectName !== "")
                return p.objectName
        return ""
    }
    function audit() {
        var rows = []
        var walk = function (it) {
            var k = String(it)
            var at = it.mapToItem(comp, 0, 0)
            var r = { k: k, s: it.objectName, n: owner(it), x: at.x, y: at.y, w: it.width, h: it.height,
                      v: it.visible, en: it.enabled,
                      fmt: it.textFormat === undefined ? -1 : it.textFormat,
                      text: typeof it.text === "string" ? it.text.slice(0, 80) : "",
                      color: it.color === undefined ? "" : String(it.color),
                      bc: it.border !== undefined && it.border.width > 0 ? String(it.border.color) : "",
                      font: it.font === undefined ? "" : it.font.family,
                      radius: it.radius === undefined ? -1 : it.radius }
            var o = k.indexOf("QQuickMouseArea") === 0 ? it.parent : k.indexOf("QQuickTextEdit") === 0 ? it : null
            if (o) {
                r.on = o.objectName
                r.acc = o.Accessible.name
                r.ow = o.width
                r.oh = o.height
            }
            rows.push(r)
            for (var i = 0; i < it.children.length; i++)
                walk(it.children[i])
        }
        walk(comp)
        auditJson = JSON.stringify(rows)
    }
}
"""


def _next_frame(win) -> None:
    """Let Qt Quick polish layouts and positioners before inspecting or hitting items."""
    frame = QSignalSpy(win.frameSwapped)
    win.update()
    if not frame.count() and not frame.wait(5000):
        raise AssertionError("Composer did not render a frame")


def _wait_until(signal, ready, description: str) -> None:
    """Wait for a property to settle, including when it changed synchronously."""
    changes = QSignalSpy(signal)
    deadline = QDeadlineTimer(5000)
    while not ready():
        if deadline.hasExpired() or not changes.wait(deadline.remainingTime()):
            raise AssertionError(f"Timed out waiting for {description}")


def close_hosts(opened: list) -> None:
    """Take (face, engine, window) hosts down in one order: every window, then its engine, then its face.

    FLAKE6: a face that goes first leaves a live engine whose bindings all read null.
    FLAKE10: so a step that raises does not stop the later ones; the first error is raised after the last step."""
    def flush() -> None:
        _APP.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    steps = []
    for _face, _engine, win in opened:
        if win is not None:
            steps += [lambda win=win: win.close(), lambda win=win: win.deleteLater()]
    steps += [flush, *(engine.deleteLater for _face, engine, _win in opened),
              flush, *(face.deleteLater for face, _engine, _win in opened), flush]
    errors = []
    for step in steps:
        try:
            step()
        except Exception as err:
            errors.append(err)
    if errors:
        raise errors[0]


def _wait_for_window(win, wait, state: str, limit: QDeadlineTimer) -> None:
    """Wait for one window state within the shared limit; the error says what the window was like.

    FLAKE10: a wait that raises is reported as an AssertionError with its cause, the line a saved CI log keeps."""
    try:
        if wait(win, limit.remainingTime()):
            return
        size, screen = win.size(), win.screen()
        seen = f"visible={win.isVisible()}, size={size.width()}x{size.height()}, screen=" + (
            f"{screen.name()!r} {screen.size().width()}x{screen.size().height()}" if screen else "none")
    except Exception as err:
        raise AssertionError(f"Composer window: the wait for {state} broke on a {type(win).__name__}: {err!r}") from err
    raise AssertionError(f"Composer window did not become {state} within {OPEN_LIMIT_MS // 1000} s: {seen}")


def open_host(key: str = "window", reduced: bool = False, **values):
    """Composer at one width in a host window, against a fresh FakeFace; returns (face, engine, window).

    A host that fails to open is closed here in the same order, and the error goes on to the test."""
    face = FakeFace(reduced, **values)
    engine = QQmlEngine()
    win = None
    try:
        engine.warnings.connect(lambda errors: _MESSAGES.extend(e.toString() for e in errors))
        engine.rootContext().setContextProperty("face", face)
        comp = QQmlComponent(engine, engine)
        comp.setData((HOST % {"w": WIDTHS[key], "h": 420, "v": key}).encode(),
                     QUrl.fromLocalFile(str(QML / "FacebarHost.qml")))
        win = comp.create()
        if win is None:
            raise AssertionError(comp.errorString())
        if not isinstance(win, QQuickWindow):           # FLAKE10FIX: a stale wrapper at the new window's address
            raise AssertionError(f"Composer window: create() gave a {type(win).__name__}, not a QQuickWindow")
        limit = QDeadlineTimer(OPEN_LIMIT_MS)
        _wait_for_window(win, QTest.qWaitForWindowExposed, "exposed", limit)
        win.requestActivate()
        _wait_for_window(win, QTest.qWaitForWindowActive, "active", limit)
        _next_frame(win)
    except BaseException as err:
        try:
            close_hosts([(face, engine, win)])
        except Exception as second:
            err.add_note(f"closing the host failed too: {second!r}")    # it must not stand in front of the real error
        raise
    return face, engine, win


def loose_metaobjects() -> list[str]:
    """Class names of the live QMetaObject wrappers that no Python type owns.

    FLAKE10FIX: a type's own staticMetaObject lives as long as the process; any other one can outlive the QML type
    it describes, and then a new window at that address may come back as a QMetaObject."""
    types, todo = set(), [object]
    while todo:
        kind = todo.pop()
        if kind not in types:
            types.add(kind)
            todo.extend(type.__subclasses__(kind))
    owned = {id(vars(kind).get("staticMetaObject")) for kind in types}
    return [w.className() for w in getAllValidWrappers() if isinstance(w, QMetaObject) and id(w) not in owned]


def find(win, name: str):
    held = []                               # FLAKE6: no wrapper of this walk is freed before the walk ends
    todo = [win.contentItem()]
    while todo:
        it = todo.pop()
        held.append(it)
        if it.objectName() == name:
            return it
        todo.extend(it.childItems())
    raise AssertionError(f"no item named {name}")


class Rig(unittest.TestCase):
    def setUp(self) -> None:
        self.opened: list = []
        _MESSAGES.clear()
        _SEEN.clear()
        _RECORD[0] = True

    def tearDown(self) -> None:
        self.close_all()
        _RECORD[0] = False
        self.assertEqual(_MESSAGES, [], "QML warnings")
        self.assertEqual(_SEEN, [], "file, network or database access")

    def open_bar(self, key: str = "window", reduced: bool = False, **values):
        self.face, self.engine, self.win = open_host(key, reduced, **values)
        self.opened.append((self.face, self.engine, self.win))
        return self.win

    def close_all(self) -> None:
        close_hosts(self.opened)
        self.opened.clear()

    def set(self, **kw) -> None:
        self.face.set(**kw)
        _next_frame(self.win)

    def item(self, name: str):
        return find(self.win, name)

    def click(self, name: str, double: bool = False) -> None:
        it = self.item(name)
        pt = it.mapToScene(QPointF(it.width() / 2, it.height() / 2)).toPoint()
        (QTest.mouseDClick if double else QTest.mouseClick)(self.win, Qt.LeftButton, Qt.NoModifier, pt)
        _next_frame(self.win)

    def rows(self) -> list:
        QMetaObject.invokeMethod(self.win, "audit")
        return json.loads(self.win.property("auditJson"))

    def row(self, name: str, rows: list) -> dict:
        return next(r for r in rows if r["s"] == name)

    def texts(self, rows: list, name: str) -> list:
        # FACECILA11: a Text with a colour Behavior reports QQuickText_QML_<n>(...)
        return [r["text"] for r in rows if r["n"] == name and re.match(r"QQuickText(?:_QML_\d+)?\(", r["k"]) and r["v"]]

    def check_frame(self, width: int, composer: dict, link: str = "ok") -> list:
        """Plain text everywhere, accent only where allowed, every control named, 44 x 44, inside the bar."""
        # Check both enabling and disabling after the send colours finish fading.
        for name in ("sendFillMotion", "sendBorderMotion", "sendGlyphMotion"):
            motion = self.win.findChild(QObject, name)
            if motion is not None:  # QML defers creating a Behavior's animation until the first change.
                _wait_until(motion.runningChanged, lambda: not motion.property("running"), name)
        rows = self.rows()
        allowed = ({"talkHalo", "talkFace", "talkGlyph", "composerBody", "waveBars"} if composer.get("state") == "listening" else set()) | \
            ({"sendButton", "sendGlyph", "sendFace"} if composer.get("canSend") is True and link != "unreachable" else set()) | \
            ({"transcribingRunner"} if composer.get("state") == "transcribing" else set())   # FACECILA5FIX2: accent runner
        for r in rows:
            if not r["v"]:
                continue
            tag = f'{r["k"]} {r["n"]}'
            if r["color"].lower() in ACCENTS or r["bc"].lower() in ACCENTS:
                self.assertIn(r["s"] or r["n"], allowed, tag)
            if re.match(r"QQuickText(?:Edit)?(?:_QML_\d+)?\(", r["k"]):
                self.assertEqual(r["fmt"], 0, tag)
            if "on" in r:
                self.assertTrue(r["on"] and r["acc"], tag)
                self.assertGreaterEqual(min(r["ow"], r["oh"]), 44, tag)
                self.assertTrue(-2 <= r["x"] and r["x"] + r["w"] <= width + 2, tag)
        return rows


_LEX = re.compile(r'"(?:[^"\\\n]|\\.)*"|//[^\n]*')
_BANNED = re.compile(r'Clipboard|clipboard|grabWindow|grabToImage|FileDialog|FolderDialog|XMLHttpRequest|'
                     r'openUrlExternally|QtMultimedia|MediaDevices|AudioInput|Camera|LocalStorage|Qt\.labs|'
                     r'QtWebSockets|WebSocket|https?://|jarvis\.db|import\s+"\.\./|bridge\.')
COMPOSER_FIELDS = {"state", "text", "canSend", "sendReason", "talkLabel", "elapsed", "mode", "corrections",
                   "caret", "splitNote", "dictStep"}   # FACEVIEWDICT1FIX3: caret offset after a dictated insert; FACESENDSPLIT1B
FACE_NAMES = {"fileAttachAvailable", "draftChips", "shotBusy", "attachScreenshot", "tokens", "composer", "link", "talkAvailable", "attachAvailable", "levels",
              "textEdited", "send", "talkToggle", "talkCancel", "modeSet", "undoCorrections",
              "notices", "noticeAction", "composerCursor",   # FACEVIEWDICT1FIX: dict notice + caret
              "speechAvailable", "speaking", "stopSpeaking",  # FACESPEAKBIND1B: selector gate + Sustur
              "shotQuestion", "shotSend", "shotCancel",  # DORASHOT2: the question before a screenshot is sent
              "talkReady", "talkHint"}  # DICTAVAIL1: dictation readiness + reason hint


def _view(name: str, keep_strings: bool = False) -> str:
    """The QML source without comments; string literals emptied unless keep_strings."""
    text = (QML / name).read_text(encoding="utf-8")
    return _LEX.sub(lambda m: "" if m.group().startswith("//") else (m.group() if keep_strings else '""'), text)


class StaticContract(unittest.TestCase):
    """Negative 2: the QML contract read from the source of the five owned files."""

    def test_fixture_tables_follow_the_real_tokens(self) -> None:          # ASTRAFIX5SRB-PS: no stale copy
        real = as_qml_dict()
        for k, (size, line) in TYPE.items():
            self.assertEqual((size, line), (real[f"type_{k}_size"], real[f"type_{k}_line"]), k)
        self.assertEqual(RADIUS["code"], real["radius_code"])
        self.assertEqual(WIDTHS["full"], real["size_reading_col_max"])

    def test_no_bare_numbers_and_no_literal_colours(self) -> None:
        for name in OWNED:
            with self.subTest(name):
                numbers = set(re.findall(r"(?<![\w.])\d+(?:\.\d+)?",            # a module version is not a size
                                     re.sub(r"(?m)^import .*$", "", _view(name))))
                self.assertLessEqual(numbers, {"0", "1", "2"})
                kept = _view(name, keep_strings=True)
                self.assertIsNone(re.search(r"#[0-9A-Fa-f]{3,8}\b", kept))
                self.assertIsNone(re.search(r"Qt\.(?:rgba|rgb|hsla|hsva|hsl|tint|color)\s*\(", kept))
                self.assertIsNone(re.search(r"color\s*:\s*\"", kept))

    def test_no_state_machinery_in_qml(self) -> None:
        for name in OWNED:
            with self.subTest(name):
                code = _view(name)
                self.assertEqual(len(re.findall(r"\bShortcut\b", code)), 1 if name == "Composer.qml" else 0)
                if name == "Composer.qml":
                    self.assertRegex(_view(name, keep_strings=True),
                                     r'(?m)^\s*Shortcut\s*\{[^{}]*?\bsequence\s*:\s*"Esc"\s*$')
                for pattern in (r"\bBehavior\s+on\s+(?!(?:color|border\.color|opacity)\b)", r"PressAndHold",
                                r"\bConnections\b", r"\bStates?\s*\{", r"face(?:\.\w+)+\s*=(?!=)"):
                    self.assertIsNone(re.search(pattern, code), pattern)
                # DORASHOT2: the field's handler and TextButton's (the question's two buttons are keyboard reachable)
                self.assertEqual(len(re.findall(r"\bKeys\.", code)), 2 if name == "Composer.qml" else 0)
        keys = set(re.findall(r"Qt\.Key_(\w+)", _view("Composer.qml")))
        self.assertEqual(keys, {"Return", "Enter"})                    # no other key is bound

    def test_face_is_the_only_door(self) -> None:
        for name in OWNED:
            with self.subTest(name):
                code, kept = _view(name), _view(name, keep_strings=True)
                self.assertLessEqual(set(re.findall(r"\bface\.(\w+)", code)), FACE_NAMES)
                fields = set(re.findall(r"\bface\.composer\.(\w+)", code))
                if name == "Composer.qml":
                    fields |= set(re.findall(r"(?<![\w.])c\.(\w+)", code))
                self.assertLessEqual(fields, COMPOSER_FIELDS)
                self.assertTrue(all(a == '"button"' for a in re.findall(r"talkToggle\(([^)]*)\)", kept)))
                imports = set(re.findall(r"^import\s+(.+?)\s*$", code, re.M))
                self.assertLessEqual(imports, {"QtQuick", "QtQuick.Layouts", "QtQuick.Shapes", "JarvisFace 1.0"})
                self.assertIsNone(_BANNED.search((QML / name).read_text(encoding="utf-8")))

    def test_contract_admits_only_our_own_module(self) -> None:
        """ASTRA1BRFIXRFIX: ACCESS lets exactly "import JarvisFace 1.0" through; every other non-Qt import stays refused."""
        from tests import qml_contract
        allowed = ("import JarvisFace 1.0", "  import JarvisFace\t1.0;", "import JarvisFace 1.0  // Theme", "import QtQuick")
        refused = ("import Foo 1.0", "import JarvisFace2 1.0", "import XJarvisFace 1.0", "import JarvisFace.Sub 1.0",
                   "import JarvisFace 1.0 as X", "import JarvisFace 1.0 as Theme", "import JarvisFace",
                   "import JarvisFace 2.0", "import JarvisFace 1.01", "import JarvisFace 1.0.1",
                   "import jarvisface 1.0", "import JARVISFACE 1.0", "import JarvisFаce 1.0",
                   'import "JarvisFace" 1.0', "import JarvisFace 1.0; import Foo 1.0")
        for src in allowed:
            self.assertEqual([], qml_contract.check(src), src)
        for src in refused:
            self.assertEqual(["ACCESS"], [f.rule for f in qml_contract.check(src)], src)

    def test_every_text_is_plain(self) -> None:
        for name in OWNED:
            with self.subTest(name):
                code = _view(name)
                formats = re.findall(r"\btextFormat\s*:\s*([\w.]+)", code)
                self.assertEqual(len(re.findall(r"\b(?:Text|TextEdit)\s*\{", code)), len(formats))
                self.assertTrue(formats == [] or all(f.endswith(".PlainText") for f in formats), formats)

    def test_tokens_are_contract_names(self) -> None:
        known = set(make_tokens())
        for name in OWNED:
            with self.subTest(name):
                used = set(re.findall(r"(?:\bt|\bface\.tokens)\.(\w+)", _view(name)))
                self.assertTrue(used)
                self.assertLessEqual(used, known)

    def test_no_foreign_module_names(self) -> None:
        pattern = re.compile("|".join(p + "_" for p in ("talk", "telegram", "brain")))
        for path in [QML / n for n in OWNED] + [Path(__file__)]:
            with self.subTest(path.name):
                self.assertIsNone(pattern.search(path.read_text(encoding="utf-8")))


def colour(name: str) -> str:
    return (COLORS[name] if name in COLORS else as_qml_dict()["color_" + name]).lower()


def bars(rows: list) -> list:
    return [r for r in rows if r["n"] == "waveBars" and r["s"] == "" and r["v"]
            and not r["k"].startswith("QQuickRepeater(")]


class FrameMatrix(Rig):
    """Negatives 1 and 6: each state at each width, normal and reduced motion, with zero QML warnings."""

    def test_states_widths_and_motion(self) -> None:
        for key, width in WIDTHS.items():
            for reduced in (False, True):
                self.open_bar(key, reduced)
                for state, levels in [(s, LEVELS) for s in VIEW] + [("listening", [])]:
                    with self.subTest(key=key, reduced=reduced, state=state, levels=len(levels)):
                        self.set(composer=VIEW[state], levels=levels)
                        self.check_frame(width, VIEW[state])
                        self.assertEqual(_MESSAGES, [])
                with self.subTest(key=key, reduced=reduced, link="unreachable"):
                    self.set(composer=VIEW["typing"], link="unreachable")
                    self.check_frame(width, VIEW["typing"], "unreachable")
                self.assertEqual(self.face.calls, [])
                self.close_all()


class Look(Rig):
    """Acceptance 1-3: the body, the tool row, the two places colour appears and the five states."""

    def test_family_falls_back_when_the_preferred_font_is_missing(self) -> None:
        """ASTRA1BRFIX F1: Composer text takes its family from Theme.sans, so a missing family falls back."""
        base = make_tokens
        missing = "ASTRA-NoSuchFont"
        with mock.patch.object(sys.modules[__name__], "make_tokens",
                               lambda reduced=False: {**base(reduced), "type_family_sans": missing}):
            self.open_bar()
        fonts = {r["font"] for r in self.rows() if r["font"]}
        self.assertNotIn(missing, fonts)
        self.assertIn(base()["type_family_sans_fallback"], fonts)

    def near(self, a: float, b: float) -> None:
        self.assertAlmostEqual(a, b, delta=1)

    def test_a1_body_and_tool_row(self) -> None:
        width = WIDTHS["window"]
        self.open_bar()
        rows = self.check_frame(width, VIEW["empty"])
        body, glow = self.row("composerBody", rows), self.row("composerHighlight", rows)
        self.assertEqual((body["radius"], body["color"], body["bc"]), (18, colour("field"), colour("rim")))
        self.assertEqual((glow["v"], glow["h"]), (True, 1))
        hint = self.row("composerPlaceholder", rows)
        self.assertEqual((hint["v"], hint["text"], hint["color"]),
                         (True, "JARVIS'e yaz ya da Konuş'a tıkla", colour("muted")))
        talk, plus, mode, send, field = (self.row(n, rows) for n in
                                         ("talkButton", "attachButton", "modeSwitch", "sendButton", "composerScroll"))
        self.near(talk["x"], 10)
        self.near(field["x"] - (talk["x"] + talk["w"]), 6)
        self.near(plus["x"] - (field["x"] + field["w"]), 10)
        self.near(send["x"] - (mode["x"] + mode["w"]), 6)
        self.near(send["x"] + send["w"], width - 10)
        self.near(body["y"] + body["h"] - (send["y"] + send["h"]), 10)
        self.near(send["y"], field["y"])
        self.assertEqual((send["w"], send["h"], mode["h"]), (44, 44, 36))
        fills = {r["n"]: r["color"] for r in rows if r["n"] in ("modeYazili", "modeSesli")
                 and r["k"].startswith("QQuickRectangle") and r["v"]}
        self.assertEqual(fills, {"modeSesli": colour("dim_surface")})
        self.set(composer=make_composer("typing", "bir\niki\nüç", True))     # grows with the text
        scroll = self.item("composerScroll")
        self.near(scroll.height(), 3 * scroll.property("lineH"))

    def test_a2_colour_in_two_places(self) -> None:
        self.open_bar()
        rows = self.rows()
        self.assertEqual(self.row("sendButton", rows)["color"], colour("surface2"))
        self.assertEqual(self.row("sendGlyph", rows)["color"], colour("disabled_glyph"))
        self.set(composer=VIEW["typing"])
        rows = self.check_frame(WIDTHS["window"], VIEW["typing"])
        self.assertEqual(self.row("sendButton", rows)["color"], colour("accent"))
        self.assertEqual(self.row("sendGlyph", rows)["color"], colour("accent_ink"))
        self.set(composer=VIEW["listening"], levels=[0.3, 0.0])
        rows = self.check_frame(WIDTHS["window"], VIEW["listening"])
        face, halo, talk = (self.row(n, rows) for n in ("talkFace", "talkHalo", "talkButton"))
        self.assertEqual((face["color"], face["bc"], halo["color"]),
                         (colour("accent_surface"), colour("accent"), colour("accent_line")))
        self.near(halo["w"] - face["w"], 2 * 4)
        self.set(levels=[0.3, 1.0])                                        # the halo widens with the newest level
        rows = self.rows()
        self.near(self.row("talkHalo", rows)["w"] - self.row("talkFace", rows)["w"], 2 * 8)

    def test_a3_states(self) -> None:
        width = WIDTHS["window"]
        self.open_bar()
        # Keep the displayed time at the model's sample even if rendering stalls.
        QQmlProperty.write(self.win.findChild(QObject, "talkTimer"), "running", False)
        self.set(composer=VIEW["listening"], levels=LEVELS)
        rows = self.check_frame(width, VIEW["listening"])
        found = bars(rows)
        self.assertEqual(len(found), 24)
        self.assertEqual({b["w"] for b in found}, {2.5})
        xs = sorted(b["x"] for b in found)
        self.assertEqual({round(b - a, 3) for a, b in zip(xs, xs[1:])}, {4.5})
        self.assertGreater(len({b["h"] for b in found}), 2)
        self.assertEqual((self.row("waveFlat", rows)["v"], self.row("composerScroll", rows)["v"]), (False, False))
        self.assertEqual(self.texts(rows, "listeningRow"), ["Dinliyorum"])
        self.assertEqual(self.row("talkGlyph", rows)["radius"], 3)       # the stop square, 12 x 12 (FACECILA5)
        clock = self.row("talkClock", rows)
        self.assertEqual((clock["v"], clock["text"], clock["font"]), (True, "1:05", "JetBrains Mono"))
        self.assertEqual((self.texts(rows, "talkButton"), self.texts(rows, "cancelTalk")), ([], ["Vazgeç"]))
        self.set(levels=[])
        rows = self.rows()
        self.assertEqual(self.row("waveFlat", rows)["v"], False)      # no levels yet: silence bars
        self.assertEqual({b["color"] for b in bars(rows)}, {colour("accent")})
        self.set(composer=VIEW["transcribing"])
        rows = self.check_frame(width, VIEW["transcribing"])
        line, label = self.row("transcribingLine", rows), self.row("transcribingLabel", rows)
        self.assertEqual((line["v"], line["h"]), (True, 2))
        self.assertEqual((label["v"], label["text"], label["color"]), (True, "Yazıya çevriliyor…", colour("text2")))
        self.assertFalse(self.row("talkButton", rows)["en"])
        self.assertTrue(self.item("transcribingLine").property("moving"))
        self.set(composer=VIEW["understood"])
        rows = self.check_frame(width, VIEW["understood"])
        self.assertEqual(self.texts(rows, "understoodStrip"), ["Anladığım"])
        self.assertEqual(self.row("correctionSummary", rows)["text"], "1 düzeltme: “üç” → üçte")
        self.assertTrue(self.row("composerScroll", rows)["v"])
        self.assertFalse(self.item("composerText").property("readOnly"))


class Behaviour(Rig):
    """Acceptance 4-8 and negatives 3-5: clicks, availability, keys, the link notice, reduced motion, input."""
    near = Look.near

    def press(self, key, modifier=Qt.NoModifier) -> None:
        QTest.keyClick(self.win, key, modifier)
        _APP.processEvents()

    def sends(self) -> int:
        return self.face.calls.count(("send",))

    def shown(self, *names) -> tuple:
        rows = self.rows()
        return tuple(self.row(n, rows)["v"] for n in names)

    def names(self, rows: list) -> dict:
        return {r["on"]: r["acc"] for r in rows if "on" in r and r["v"]}

    def commit(self, text: str) -> None:
        ev = QInputMethodEvent()                                            # an input-method commit, not a key
        ev.setCommitString(text)
        QGuiApplication.sendEvent(self.win, ev)
        _APP.processEvents()

    def test_a4_clicks_call_only_face_slots(self) -> None:
        self.open_bar(composer=VIEW["listening"], levels=LEVELS)
        for name in ("talkButton", "cancelTalk", "modeYazili", "modeSesli"):
            self.click(name)
        self.set(composer=VIEW["typing"])
        self.click("sendButton")
        self.set(composer=VIEW["understood"])
        self.click("undoCorrections")
        self.click("attachButton")
        self.set(composer=VIEW["transcribing"])
        self.click("talkButton")                                            # disabled while transcribing
        self.assertEqual(self.face.calls, [("talkToggle", "button"), ("talkCancel",), ("modeSet", "yazili"),
                                           ("modeSet", "sesli"), ("send",), ("undoCorrections",)])
        self.assertEqual(self.win.property("attachCount"), 0)

    def test_a5_no_dead_controls(self) -> None:
        self.open_bar(talkAvailable=False, attachAvailable=False)
        self.assertEqual(self.shown("talkButton", "attachButton"), (True, True))
        self.check_frame(WIDTHS["window"], make_composer())
        self.set(talkAvailable=True, attachAvailable=True)
        self.assertEqual(self.shown("talkButton", "attachButton"), (True, True))
        self.close_all()
        self.open_bar("mini")
        self.assertEqual(self.shown("talkButton", "attachButton"), (True, False))
        self.check_frame(WIDTHS["mini"], make_composer())

    def test_a6_enter_sends_shift_enter_breaks_the_line(self) -> None:
        self.open_bar(composer=VIEW["typing"])
        self.item("composerText").forceActiveFocus()
        self.press(Qt.Key_Return)
        self.press(Qt.Key_Enter, Qt.KeypadModifier)
        self.assertEqual(self.sends(), 2)
        for key, mod in ((Qt.Key_Escape, Qt.NoModifier), (Qt.Key_Return, Qt.ControlModifier),
                         (Qt.Key_Return, Qt.AltModifier)):
            self.press(key, mod)
        self.assertEqual(self.sends(), 2)                                   # no other key is bound
        self.set(composer=make_composer())
        self.face.calls.clear()
        self.press(Qt.Key_Return)
        self.assertEqual(self.face.calls, [])                               # Enter with nothing to send
        self.press(Qt.Key_A)
        self.press(Qt.Key_Return, Qt.ShiftModifier)
        self.press(Qt.Key_B)
        self.assertEqual(self.sends(), 0)
        self.assertEqual(self.face.calls[-1][1].splitlines(), ["a", "b"])

    def test_esc_while_only_reading_aloud_silences(self) -> None:           # KEYHUSH1FIX F4
        for name in ("empty", "typing"):
            with self.subTest(name=name):
                self.open_bar(composer=VIEW[name], speaking=True)
                self.item("composerText").forceActiveFocus()
                self.press(Qt.Key_Escape)
                self.assertEqual(self.face.calls, [("talkCancel",)])
                self.set(speaking=False)
                self.press(Qt.Key_Escape)                                   # nothing to silence: Esc is not taken
                self.assertEqual(self.face.calls, [("talkCancel",)])

    def test_a7_unreachable_link_keeps_the_text(self) -> None:
        self.open_bar(composer=VIEW["typing"], link="unreachable")
        rows = self.check_frame(WIDTHS["window"], VIEW["typing"], "unreachable")
        notice, body = self.row("linkNotice", rows), self.row("composerBody", rows)
        self.assertEqual((notice["v"], notice["text"], notice["color"]),
                         (True, "Predator'a ulaşılamıyor", colour("text2")))
        self.assertEqual(self.item("linkNotice").property("lineCount"), 1)
        self.assertLessEqual(notice["y"] + notice["h"], body["y"])           # above the bar
        self.assertEqual(self.row("sendButton", rows)["color"], colour("surface2"))
        self.click("sendButton")
        self.item("composerText").forceActiveFocus()
        self.press(Qt.Key_Return)
        self.assertEqual(self.face.calls, [])
        self.assertEqual(self.row("composerText", self.rows())["text"], VIEW["typing"]["text"])
        self.set(link="ok")
        self.assertEqual(self.shown("linkNotice"), (False,))

    def test_a8_reduced_motion_is_still(self) -> None:
        self.open_bar(reduced=True, composer=VIEW["listening"], levels=[1.0])
        rows = self.rows()
        self.near(self.row("talkHalo", rows)["w"] - self.row("talkFace", rows)["w"], 2 * 4)
        self.assertEqual((self.row("waveFlat", rows)["v"], [b["h"] for b in bars(rows)]), (False, [12] * 24))
        self.set(composer=VIEW["transcribing"])
        line, runner = self.item("transcribingLine"), self.item("transcribingRunner")
        start = runner.x()
        moves = QSignalSpy(runner.xChanged)
        _next_frame(self.win)
        self.assertEqual(moves.count(), 0)
        self.assertEqual((line.property("moving"), runner.x(), runner.width()), (False, start, line.width()))
        self.close_all()
        self.open_bar(composer=VIEW["transcribing"])
        runner = self.item("transcribingRunner")
        start = runner.x()
        _wait_until(runner.xChanged, lambda: runner.x() != start, "runner movement")
        self.assertTrue(self.item("transcribingLine").property("moving"))
        self.assertNotEqual(runner.x(), start)

    def test_n3_dim_send_calls_nothing_and_a_double_click_sends_once(self) -> None:
        self.open_bar()
        self.click("sendButton")
        self.click("sendButton", double=True)
        self.assertEqual(self.face.calls, [])
        self.set(composer=VIEW["typing"])
        self.click("sendButton", double=True)
        self.assertEqual(self.face.calls, [("send",)])

    def test_n4_eight_line_cap_and_a_megabyte_paste(self) -> None:
        text = "\n".join(f"satır {i}" for i in range(12))
        self.open_bar(composer=make_composer("typing", text, True))
        field, edit = self.item("composerScroll"), self.item("composerText")
        line = field.property("lineH")
        self.near(field.height(), self.item("composer").property("draftMax"))
        self.assertGreater(edit.height(), field.height() + line)
        edit.setProperty("cursorPosition", len(text))
        _wait_until(field.contentYChanged, lambda: field.property("contentY") > 0, "cursor scroll")
        self.assertGreater(field.property("contentY"), 0)                   # scrolls inside, following the cursor
        self.set(composer=make_composer())
        self.face.calls.clear()
        payload = (("Merhaba ğüşİıöç dünya. " * 4 + "\n") * 12000)[:1_000_000]
        began = time.perf_counter()                                         # monotonic, not a wall-clock read
        QMetaObject.invokeMethod(edit, "insert", Q_ARG(int, 0), Q_ARG(str, payload))
        _next_frame(self.win)
        self.assertLess(time.perf_counter() - began, 20)
        self.assertEqual(len(self.face.calls), 1)
        self.assertTrue(self.face.calls[0] == ("textEdited", payload), "the paste reaches textEdited unchanged")
        self.assertLessEqual(field.height(), self.item("composer").property("draftMax") + 1)

    def test_n5_exact_labels_and_names(self) -> None:
        self.open_bar()
        rows = self.check_frame(WIDTHS["window"], make_composer())
        self.assertEqual(self.names(rows), {"attachButton": "Ek ekle", "talkButton": "Konuş", "modeYazili": "Yazılı",
                                            "modeSesli": "Sesli", "sendButton": "Gönder", "composerText": "Mesaj"})
        self.assertEqual([self.texts(rows, n) for n in ("talkButton", "modeYazili", "modeSesli", "attachButton")],
                         [[], ["Yazılı"], ["Sesli"], []])
        self.set(composer=VIEW["listening"])
        rows = self.check_frame(WIDTHS["window"], VIEW["listening"])
        names = self.names(rows)
        self.assertEqual((names["talkButton"], names["cancelTalk"]), ("Bitir", "Vazgeç"))
        self.assertEqual((self.texts(rows, "talkButton"), self.texts(rows, "cancelTalk")), ([], ["Vazgeç"]))
        self.set(composer=VIEW["understood"])
        rows = self.check_frame(WIDTHS["window"], VIEW["understood"])
        self.assertEqual(self.texts(rows, "understoodStrip"), ["Anladığım"])
        self.assertEqual((self.texts(rows, "undoCorrections"), self.names(rows)["undoCorrections"]),
                         (["Düzeltmeleri geri al"], "Düzeltmeleri geri al"))

    def test_adversarial_model_values(self) -> None:
        html = "<b>kalın</b> <a href='x'>bağ</a> &amp;"
        cases = [{"state": 5}, {"canSend": "yes", "text": "x"}, {"canSend": 1}, {"text": None}, {"text": 3},
                 {"state": "listening", "elapsed": "abc"}, {"state": "listening", "elapsed": -5},
                 {"state": "listening", "elapsed": 1e13}, {"state": "understood", "corrections": "x"},
                 {"state": "understood", "corrections": [[1, 2], None, ["a"]]}, {"mode": 7},
                 {"state": "listening", "talkLabel": None}, {"state": "listening", "talkLabel": html},
                 {"text": html}, {"state": "understood", "corrections": [[html, "<i>x</i>"]]}]
        self.open_bar()
        for kw in cases:
            with self.subTest(kw=kw):
                composer = {**make_composer(), **kw}
                self.set(composer=composer)
                rows = self.check_frame(WIDTHS["window"], composer)
                if "elapsed" in kw:
                    self.assertEqual(self.row("talkClock", rows)["text"], "")
                if kw.get("text") == html:
                    self.assertEqual(self.row("composerText", rows)["text"], html)
                if "talkLabel" in kw:
                    self.assertEqual(self.texts(rows, "talkButton"), [])
                if kw.get("state") == "understood":
                    want = "1 düzeltme: “" + html + "” → <i>x</i>" if kw["corrections"] == [[html, "<i>x</i>"]] else ""
                    self.assertEqual(self.row("correctionSummary", rows)["text"], want)
        self.set(composer=VIEW["listening"], levels=[math.nan, 5, -1, "x", None])
        rows = self.check_frame(WIDTHS["window"], VIEW["listening"])
        self.assertEqual(len(bars(rows)), 24)
        self.set(composer={}, levels=[])
        self.check_frame(WIDTHS["window"], {})
        self.assertEqual(self.face.calls, [])

    def key(self, key, modifier=Qt.NoModifier, repeat=False, kind=QEvent.Type.KeyPress) -> None:
        QGuiApplication.sendEvent(self.win, QKeyEvent(kind, key.value, modifier, "\r", repeat))
        _APP.processEvents()

    def test_n6_hidden_text_takes_no_input(self) -> None:
        typed = VIEW["typing"]["text"]
        keys = ((Qt.Key_X, Qt.NoModifier), (Qt.Key_Return, Qt.NoModifier), (Qt.Key_Space, Qt.NoModifier),
                (Qt.Key_Backspace, Qt.NoModifier), (Qt.Key_Delete, Qt.NoModifier), (Qt.Key_Z, Qt.ControlModifier),
                (Qt.Key_Return, Qt.ShiftModifier), (Qt.Key_Enter, Qt.KeypadModifier), (Qt.Key_Tab, Qt.NoModifier))
        for width in WIDTHS:
            with self.subTest(width=width):
                self.open_bar(width, composer=VIEW["typing"])
                edit = self.item("composerText")
                edit.forceActiveFocus()
                self.assertTrue(edit.hasActiveFocus())
                for state in ("listening", "transcribing"):
                    self.face.calls.clear()
                    self.set(composer=make_composer(state, typed, True))    # the CDX repro: focused, then hidden
                    edit.forceActiveFocus()                                 # refused while hidden
                    for key, mod in keys:
                        self.press(key, mod)
                    self.commit("q")
                    self.click("composerScroll")
                    self.assertEqual(self.face.calls, [], state)
                    self.assertEqual((edit.hasActiveFocus(), edit.isEnabled(), edit.property("text")),
                                     (False, False, typed))
                    self.set(composer=make_composer("typing", typed, True))
                    self.assertTrue(edit.hasActiveFocus(), "focus comes back with the field")
                    self.press(Qt.Key_Return)
                    self.assertEqual(self.face.calls, [("send",)])
                self.face.calls.clear()
                self.item("composerBody").setVisible(False)                 # hidden by an ancestor, not by state
                _next_frame(self.win)
                edit.forceActiveFocus()
                self.press(Qt.Key_X)
                self.press(Qt.Key_Return)
                self.commit("q")
                self.assertEqual((self.face.calls, edit.isEnabled()), ([], False))
                self.item("composerBody").setVisible(True)
                self.close_all()

    def test_n7_model_text_and_held_enter(self) -> None:
        for text in ("a\r\nb", "a\rb", "a b", "a b", "a b"):
            with self.subTest(text=repr(text)):
                self.open_bar(composer=make_composer("typing", text, True))
                self.set(composer=make_composer("typing", text + "c", True))
                self.assertEqual(self.face.calls, [])                       # Qt's own rewrite is not a user edit
                self.item("composerText").forceActiveFocus()
                self.press(Qt.Key_Z)
                self.assertEqual([c[0] for c in self.face.calls], ["textEdited"])
                self.close_all()
        self.open_bar(composer=VIEW["typing"])
        edit = self.item("composerText")
        edit.forceActiveFocus()
        for repeat in (False, True, True):
            self.key(Qt.Key_Return, repeat=repeat)
        self.key(Qt.Key_Enter, Qt.KeypadModifier, True)
        self.key(Qt.Key_Return, repeat=True, kind=QEvent.Type.KeyRelease)
        self.assertEqual(self.face.calls, [("send",)])                      # a held Enter sends once
        self.assertEqual(edit.property("text"), VIEW["typing"]["text"])     # and adds no line

    def test_n8_stopped_runner_starts_at_zero(self) -> None:
        self.open_bar(composer=VIEW["transcribing"])
        line, runner = self.item("transcribingLine"), self.item("transcribingRunner")
        start = runner.x()
        _wait_until(runner.xChanged, lambda: runner.x() not in (start, 0), "runner away from zero")
        self.assertTrue(line.property("moving"))
        self.set(tokens=make_tokens(reduced=True))                          # reduced motion switched on mid-run
        self.assertEqual((line.property("moving"), runner.x(), runner.width()), (False, 0, line.width()))
        self.close_all()
        self.open_bar(composer=VIEW["transcribing"])
        line, runner = self.item("transcribingLine"), self.item("transcribingRunner")
        start = runner.x()
        _wait_until(runner.xChanged, lambda: runner.x() not in (start, 0), "runner away from zero")
        self.set(composer=VIEW["typing"])
        self.set(tokens=make_tokens(reduced=True))
        self.set(composer=VIEW["transcribing"])                             # a still transcribe after an animated one
        self.assertEqual((line.property("moving"), runner.x(), runner.width()), (False, 0, line.width()))

    def test_n9_edit_back_to_model_text_is_reported(self) -> None:
        self.open_bar(composer=make_composer("typing", "ab", True))
        self.face.echo = False
        self.item("composerText").forceActiveFocus()
        for k in (Qt.Key_End, Qt.Key_C, Qt.Key_Backspace):
            self.press(k)
        self.assertEqual(self.face.calls, [("textEdited", "abc"), ("textEdited", "ab")])   # ending on the model text is an edit too


class HostOwners(Rig):
    """FLAKE6: the owners of a host outlive its window, also when opening it fails half way."""

    def watch(self, win, gone: list) -> None:
        engine = qmlEngine(win)
        face = engine.rootContext().contextProperty("face")
        for label, thing in (("window", win), ("engine", engine), ("face", face)):
            thing.destroyed.connect(lambda *_, label=label: gone.append(label))

    def test_a_host_that_fails_to_open_goes_down_in_order_without_null_warnings(self) -> None:
        gone: list = []

        def fail(win) -> None:
            self.watch(win, gone)
            raise RuntimeError("forced")

        with mock.patch.object(sys.modules[__name__], "_next_frame", fail):
            with self.assertRaisesRegex(RuntimeError, "forced"):
                self.open_bar()
        gc.collect()
        self.assertEqual(_MESSAGES, [], "bindings of a live engine read a face that is gone")
        self.assertEqual(gone, ["window", "engine", "face"])

    def test_a_host_without_a_window_reports_the_qml_error(self) -> None:
        with mock.patch.object(sys.modules[__name__], "HOST", "Broken {"):
            with self.assertRaisesRegex(AssertionError, "FacebarHost.qml"):
                self.open_bar()

    def test_a_window_python_holds_wrongly_keeps_the_first_error_and_gives_no_null_warnings(self) -> None:
        """FLAKE10: close() raised on the window, engine and face were skipped, and the live window read a null face."""
        gone: list = []
        real: list = []

        def close_the_real_window() -> None:
            for win in _APP.topLevelWindows():              # with its engine the first wrapper went, not the window
                if win not in before:
                    win.close()
                    win.deleteLater()
            _APP.sendPostedEvents(None, QEvent.Type.DeferredDelete)

        test, before = self, _APP.topLevelWindows()
        self.addCleanup(close_the_real_window)
        for wrong in (QObject(), QObject.staticMetaObject):    # FLAKE10FIX: the second is what the red run got
            class WrongWindow(QQmlComponent):
                def create(self, wrong=wrong):
                    real.append(super().create())
                    test.watch(real[-1], gone)
                    return wrong

            kind = type(wrong).__name__
            with self.subTest(kind=kind):
                gone.clear()
                with mock.patch.object(sys.modules[__name__], "QQmlComponent", WrongWindow):
                    with self.assertRaisesRegex(AssertionError, rf"create\(\) gave a {kind}, not a QQuickWindow") as caught:
                        self.open_bar(reduced=True)
                gc.collect()
                self.assertEqual(_MESSAGES, [], "bindings of a live engine read a face that is gone")
                self.assertEqual(gone, ["engine", "face"])
                self.assertRegex(caught.exception.__notes__[0], "closing the host failed too: AttributeError.*close")
                close_the_real_window()
                self.assertEqual(gone, ["engine", "face", "window"])

    def test_a_wait_that_raises_names_the_state_and_the_window_type(self) -> None:
        for state in ("exposed", "active"):
            with self.subTest(state=state), \
                    mock.patch.object(QTest, f"qWaitForWindow{state.title()}", side_effect=TypeError("forced")):
                with self.assertRaisesRegex(AssertionError, rf"the wait for {state} broke on a QQuick\w+: TypeError"):
                    self.open_bar()

    def test_every_step_of_the_takedown_runs_and_the_first_error_is_raised(self) -> None:
        deck = mock.Mock()
        deck.win.close.side_effect = ValueError("first")
        deck.engine.deleteLater.side_effect = ValueError("second")
        with mock.patch.object(sys.modules[__name__], "_APP", deck.app):
            with self.assertRaisesRegex(ValueError, "first"):
                close_hosts([(deck.face, deck.engine, deck.win)])
        self.assertEqual([name for name, _args, _more in deck.mock_calls],
                         ["win.close", "win.deleteLater", "app.sendPostedEvents", "engine.deleteLater",
                          "app.sendPostedEvents", "face.deleteLater", "app.sendPostedEvents"])

    def test_exposed_and_active_share_one_limit_and_the_error_says_what_the_window_was_like(self) -> None:
        for state, answers, waited in (("exposed", (False, True), [30_000]), ("active", (True, False), [30_000, 12_000])):
            with self.subTest(state=state):
                limit = mock.Mock(return_value=mock.Mock(remainingTime=mock.Mock(side_effect=[30_000, 12_000])))
                wait = mock.Mock(side_effect=answers)
                with mock.patch.object(sys.modules[__name__], "QDeadlineTimer", limit), \
                        mock.patch.object(QTest, "qWaitForWindowExposed", wait), \
                        mock.patch.object(QTest, "qWaitForWindowActive", wait):
                    with self.assertRaisesRegex(AssertionError, rf"did not become {state} within 30 s: "
                                                r"visible=True, size=\d+x420, screen='.*' \d+x\d+"):
                        self.open_bar()
                limit.assert_called_once_with(30_000)
                self.assertEqual([call.args[1] for call in wait.call_args_list], waited)

    def test_close_all_takes_window_engine_and_face_down_in_order(self) -> None:
        gone: list = []
        for key in ("window", "mini"):
            self.watch(self.open_bar(key), gone)
        self.close_all()
        self.assertEqual(gone, ["window"] * 2 + ["engine"] * 2 + ["face"] * 2)

    def test_find_frees_no_item_before_the_walk_ends(self) -> None:
        items: list = []
        live: list = []

        class Item:
            def __init__(self, depth: int) -> None:
                self.depth = depth
                items.append(weakref.ref(self))

            def objectName(self) -> str:
                gc.collect()
                live.append(sum(ref() is not None for ref in items))
                return "last" if self.depth == 4 else ""

            def childItems(self) -> list:
                return [Item(self.depth + 1)]

        find(mock.Mock(contentItem=lambda: Item(0)), "last")
        self.assertEqual(live, [1, 2, 3, 4, 5])


def shots() -> None:
    """Offscreen screenshots of each state into build/face_shots/FACEBAR1/ (gitignored) plus a contact sheet."""
    SHOTS.mkdir(parents=True, exist_ok=True)
    plan = [("window", s, False, {"composer": VIEW[s], "levels": LEVELS}) for s in VIEW] + [
        ("window", "listening-flat", False, {"composer": VIEW["listening"]}),
        ("window", "typing-unreachable", False, {"composer": VIEW["typing"], "link": "unreachable"}),
        ("full", "understood", False, {"composer": VIEW["understood"]}),
        ("mini", "listening", False, {"composer": VIEW["listening"], "levels": LEVELS}),
        ("window", "listening-reduced", True, {"composer": VIEW["listening"], "levels": LEVELS})]
    images = []
    for key, label, reduced, values in plan:
        face, engine, win = open_host(key, reduced, **values)
        # open_host already waited for a rendered frame; grabWindow renders synchronously.
        top = max(0, int(find(win, "composer").mapToScene(QPointF(0, 0)).y()) - 8)
        image = win.grabWindow()
        image = image.copy(0, top, image.width(), image.height() - top)
        image.save(str(SHOTS / f"{key}-{label}.png"))
        images.append(image)
        close_hosts([(face, engine, win)])
    sheet = QImage(max(i.width() for i in images) + 16, sum(i.height() + 8 for i in images) + 8,
                   QImage.Format.Format_RGB32)
    sheet.fill(QColor(COLORS["line1"]))
    painter = QPainter(sheet)
    y = 8
    for image in images:
        painter.drawImage(8, y, image)
        y += image.height() + 8
    painter.end()
    sheet.save(str(SHOTS / "contact_sheet.png"))
    print(f"{len(images)} shots and contact_sheet.png in {SHOTS}")


class EscWithAnOpenCard(unittest.TestCase):
    """KEYHUSH1FIX F4: the real window and FaceView; one owner of Esc in every state, and an open drawer comes first."""

    def setUp(self) -> None:
        gc.collect()
        gc.disable()                                        # a collection on the way would hide what a test leaves
        self.addCleanup(gc.enable)
        self.loose = len(loose_metaobjects())

    def tearDown(self) -> None:
        """FLAKE10FIX: 141 wrappers stayed after the shortcut search, and the next classes opened windows over them."""
        loose = loose_metaobjects()
        self.assertLessEqual(len(loose), self.loose, f"QMetaObject wrappers left behind: {sorted(set(loose))[:5]}")

    def open_window(self) -> tuple:
        from tests import test_face_astra1c_qml as astra                    # module alias: no TestCase rerun
        rig = astra.AstraShellTests("test_columns_header_and_reading_axis")  # its window helpers only
        self.addCleanup(rig.doCleanups)
        rig.setUp()
        self.addCleanup(rig.tearDown)
        return rig, *rig.open(900, 900, True)

    def speak(self, face, state: str = speak_player.PLAYING) -> mock.Mock:
        player = face._player = mock.Mock(state=state)
        player.sustur_visible.side_effect = lambda: player.state == speak_player.PLAYING
        player.stop.side_effect = lambda: setattr(player, "state", speak_player.STOPPED)
        face._speaking = state == speak_player.PLAYING
        face.speakingChanged.emit()
        return player

    def test_esc_has_one_owner_in_every_shell_state(self) -> None:
        """The ring's dock holds a second Composer in the same window; two enabled Esc shortcuts would fire neither."""
        _rig, win, face = self.open_window()
        keys = lambda: [o for o in win.findChildren(QObject)  # noqa: E731
                        if o.inherits("QQuickShortcut") and o.property("enabled")]    # no metaObject(): see tearDown
        for shell in ("full", "reader", "ring"):
            win.setProperty("shellState", shell)
            for draft, step, word in (("", "idle", "empty"), ("", "recording", "listening"),
                                      ("", "transcribing", "transcribing"), ("", "transcribing", "understood"),
                                      ("taslak", "idle", "typing"), ("taslak", "review", "typing")):
                face.textEdited(draft)
                with self.subTest(shell=shell, draft=draft, step=step, word=word), \
                        mock.patch.object(face, "_c", dataclasses.replace(face._c, state=word)), \
                        mock.patch.object(face, "_step") as cancel:
                    face._d3.state = step
                    player = self.speak(face, speak_player.PLAYING if step == "idle" else speak_player.STOPPED)
                    face.composerChanged.emit()
                    win.requestActivate()
                    _APP.processEvents()
                    _APP.sendPostedEvents(None, QEvent.Type.DeferredDelete)    # the dock's old box, else counted too
                    now = face.composer
                    self.assertEqual((win.property("shellState"), now["text"], now["dictStep"], now["state"]),
                                     (shell, draft, step, word))
                    self.assertEqual(len(keys()), 1)
                    QTest.keyClick(win, Qt.Key_Escape)
                    _APP.processEvents()
                    self.assertEqual((player.stop.call_count, face.speaking), (int(step == "idle"), False))
                    cancel.assert_called_once_with("talk" + "_cancel")    # test_no_foreign_module_names
                    face._d3.state = "idle"
                    face.composerChanged.emit()
                    _APP.processEvents()
                    self.assertEqual(len(keys()), 0)

    def test_esc_closes_the_open_card_first(self) -> None:
        rig, win, face = self.open_window()
        for width, left in ((900, False), (700, True)):
            with self.subTest(width=width):
                rig.resize_full(win, width)
                player = self.speak(face)
                opener = rig.button(win, left)
                centre = opener.mapToScene(QPointF(opener.width() / 2, opener.height() / 2)).toPoint()
                QTest.mouseClick(win, Qt.LeftButton, Qt.NoModifier, centre)
                _APP.processEvents()
                card = win.findChild(QObject, "railSlot" if left else "paneSlot")
                self.assertTrue(card.property("active"))
                QTest.keyClick(win, Qt.Key_Escape)
                _APP.processEvents()
                self.assertFalse(card.property("active"))
                self.assertEqual((player.stop.call_count, face.speaking), (0, True))
                QTest.keyClick(win, Qt.Key_Escape)
                _APP.processEvents()
                self.assertEqual((player.stop.call_count, face.speaking), (1, False))


class AstraFix2Negative(Rig):
    """ASTRAFIX2 F1 C1-C8: icon-only mic, 40/32/30 faces in 44 hits, full-width draft, the hint box with Vazgeç."""

    def ancestors(self, name: str) -> list:
        out, it = [], self.item(name).parentItem()
        while it is not None:
            out.append(it)
            it = it.parentItem()
        return out

    def test_c1_mic_draws_no_text(self) -> None:
        self.open_bar()
        odd = [{**make_composer("listening"), "talkLabel": v} for v in (None, 7, "<b>x</b> " * 40, *HOSTILE_TEXT[:6])]
        for composer in (make_composer(), make_composer("listening"), *odd):
            with self.subTest(composer=composer):
                self.set(composer=composer)
                rows = self.rows()
                self.assertEqual(self.texts(rows, "talkButton"), [])
                if composer["talkLabel"] in ("Konuş", "Bitir"):
                    names = {r["on"]: r["acc"] for r in rows if "on" in r and r["v"]}
                    self.assertEqual(names["talkButton"], composer["talkLabel"])

    def test_c2_c3_faces_in_44_hits(self) -> None:
        for variant in WIDTHS:
            with self.subTest(variant=variant):
                self.open_bar(variant, composer=make_composer("typing", "x", True))
                for name, size, radius in (("talkFace", 40, 12), ("sendFace", 40, 12), ("attachFace", 32, 10)):
                    it = self.item(name)
                    self.assertEqual((it.width(), it.height(), it.property("radius")), (size, size, radius), name)
                for name in ("modeYazili", "modeSesli"):
                    pill = self.item(name).childItems()[0]
                    self.assertEqual((pill.height(), pill.property("radius")), (30, 8), name)
                for name in ("talkButton", "sendButton", "attachButton", "modeYazili", "modeSesli"):
                    self.assertGreaterEqual(min(self.item(name).width(), self.item(name).height()), 44, name)
                self.close_all()

    def test_c4_c5_vazgec_lives_in_the_hint_box(self) -> None:
        self.open_bar()
        for state, step in (("empty", "idle"), ("typing", "idle"), ("typing", "edit")):
            self.set(composer=make_composer(state, "x" if state == "typing" else "", state == "typing", dictStep=step))
            self.assertEqual((self.item("hintBox").isVisible(), self.item("cancelTalk").isVisible()), (False, False), step)
        tools = self.item("sendButton").parentItem()
        for composer in (VIEW["listening"], make_composer("typing", "taslak", True, dictStep="review")):
            self.set(composer=composer)
            self.assertTrue(self.item("cancelTalk").isVisible())
            chain = self.ancestors("cancelTalk")
            self.assertIn(self.item("hintBox"), chain)
            self.assertNotIn(tools, chain)

    def test_c6_draft_takes_the_free_width(self) -> None:
        self.open_bar()
        for composer in (make_composer("typing", "x", True), make_composer("typing", "taslak", True, dictStep="review")):
            self.set(composer=composer)
            rows = self.rows()
            field, plus = self.row("composerScroll", rows), self.row("attachButton", rows)
            self.assertAlmostEqual(field["x"] + field["w"] + 10, plus["x"], delta=1)

    def test_c7_draft_height_cap(self) -> None:
        self.open_bar(composer=make_composer("typing", "\n".join("satır" for _ in range(40)), True))
        cap = self.item("composer").property("draftMax")
        self.assertAlmostEqual(cap, min(158, self.win.height() * 21 / 100), places=3)
        self.assertLessEqual(self.item("composerScroll").height(), cap + 1)

    def test_c8_long_split_note_wraps_in_240(self) -> None:
        self.open_bar(composer=make_composer("typing", "x", True, splitNote="uzun bölme notu " * 30))
        box, note = self.item("hintBox"), self.item("splitCounter")
        self.assertTrue(box.isVisible())
        self.assertLessEqual(box.width(), 240)
        self.assertGreater(note.property("lineCount"), 1)


if __name__ == "__main__":
    if "--shots" in sys.argv:
        shots()
    else:
        unittest.main()
