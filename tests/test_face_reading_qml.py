"""FACEREAD1: canvas frame 1, the reading view - one 640 px reading column, no chat bubbles, an open page.

* Salih's turns are thin panels; JARVIS answers are open article text with a row of text buttons.
* It draws face.rows only and calls face slots; here it runs against a fake `face` (no backend).
* Typed refusal: an unknown or malformed block draws nothing and throws nothing; one QML warning fails.
* Nothing is wider than the column; a wide table or code block scrolls sideways inside its own box.
"""
from __future__ import annotations

import os
import re
import sys
import unittest
from contextlib import contextmanager
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_CONTROLS_STYLE", "Basic")

from PySide6.QtCore import (QAbstractListModel, QModelIndex, QObject, QPoint, QPointF, Property,  # noqa: E402
                            Qt, QtMsgType, QUrl, Signal, Slot, qInstallMessageHandler)
from PySide6.QtGui import QFont, QGuiApplication, QWheelEvent  # noqa: E402
from PySide6.QtQml import QQmlExpression  # noqa: E402
from PySide6.QtQuick import QQuickView  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402

import jarvis.face.view  # MOTIONMSG1: registers the Theme singleton the motion helpers read  # noqa: E402, F401
from jarvis.face import tokens as face_tokens  # noqa: E402
from tests import qml_contract  # noqa: E402
from tests.adversarial import HOSTILE_TEXT  # noqa: E402

_APP = QGuiApplication.instance() or QGuiApplication([])

ROOT = Path(__file__).resolve().parents[1]
QML = ROOT / "jarvis" / "face" / "qml"
OWNED = ("ReadingView.qml", "SalihTurn.qml", "JarvisTurn.qml", "Blocks.qml")
COLUMN, LEFT, HIT = 736, 82, 44                   # the test window is 900 wide, so the column starts at 82
LONG = "Ü" * 10_000                               # one 10 000-character word

COLORS = {"base": "#0B0E13", "surface1": "#11161D", "surface2": "#171D26", "surface3": "#0E1218",
          "line1": "#1B222C", "line2": "#232B36", "text1": "#E7ECF2", "text2": "#AAB4C0", "text3": "#8793A1",
          "text_soft": "#9AA5B2", "accent": "#5BC8F5", "accent_ink": "#06202C", "accent_surface": "#0F1C24",
          "accent_line": "#1D3A4A", "needs_you": "#F2B34A", "error": "#F2777F", "ok": "#6FD3A3",
          "disabled_glyph": "#5E6978", "link": "#7FD3F7", "link_hover": "#A9E2FA"}
TYPE = {"body": (16, 26), "h2": (22, 30), "h3": (17, 26), "code": (14.5, 22), "small": (13, 20),
        "label": (12.5, 16), "turn": (16, 26), "cell": (15, 24), "meta": (13, 20), "control": (14, 20)}
TOKENS: dict = {f"color_{k}": v for k, v in COLORS.items()}
TOKENS.update({f"type_{k}_size": size for k, (size, _) in TYPE.items()})
TOKENS.update({f"type_{k}_line": line for k, (_, line) in TYPE.items()})
TOKENS.update({"radius_panel": 12, "radius_composer": 16, "radius_control": 12, "radius_code": 5, "radius_pill": 999})
TOKENS.update({f"space_{n}": n for n in (4, 6, 8, 10, 12, 14, 16, 20, 24)})
TOKENS.update({"motion_fast": 120, "motion_base": 200, "motion_slow": 320, "motion_curve": [0.2, 0, 0, 1]})
TOKENS.update({"size_col_part": 170, "size_col_status": 150})
TOKENS.update({"size_chip": 24, "size_control_min": 44, "size_glyph": 16, "ring_outer_w": 2, "radius_button": 8,
               "color_needs_you_line": "#5A4520", "color_needs_you_surface": "#1E1A12",
               "color_danger_surface": "#22141A", "color_danger_line": "#4A2229", "color_danger_strong": "#F59AA0",
               "color_danger_text": "#E8C4C7", "type_family_mono": "monospace",
               "type_pane_title_size": 15, "type_pane_title_line": 22, "type_pane_title_weight": 600,
               "type_mono_size": 13, "type_mono_line": 20, "type_mono_weight": 400,
               "type_table_size": 14, "type_table_line": 22, "type_table_weight": 400})   # the card and notice set
COMPOSER = {"state": "idle", "text": "", "canSend": False, "sendReason": "", "talkLabel": "", "elapsed": 0,
            "mode": "text", "corrections": []}

ROLES = ("entryId", "kind", "who", "sourceLabel", "time", "voiceSeconds", "readMinutes", "blocks", "cardId", "chips")
DEFAULTS = {"entryId": "", "kind": "turn", "who": "jarvis", "sourceLabel": "", "time": "", "voiceSeconds": -1,
            "readMinutes": 0, "blocks": [], "cardId": "", "chips": []}
FIRST_ROLE = 0x0101                               # Qt.UserRole + 1


class Rows(QAbstractListModel):
    """face.rows as the view sees it: ten roles, one dict per row, a default for every missing role."""

    def __init__(self, rows=()) -> None:
        super().__init__()
        self._rows = [dict(r) for r in rows]

    def rowCount(self, parent=QModelIndex()) -> int:  # noqa: B008
        return 0 if parent.isValid() else len(self._rows)

    def roleNames(self) -> dict:
        return {FIRST_ROLE + i: name.encode() for i, name in enumerate(ROLES)}

    def data(self, index, role=0):
        k = getattr(role, "value", role) - FIRST_ROLE
        if not index.isValid() or not 0 <= index.row() < len(self._rows) or not 0 <= k < len(ROLES):
            return None
        return self._rows[index.row()].get(ROLES[k], DEFAULTS[ROLES[k]])

    def append(self, row: dict) -> None:
        self.beginInsertRows(QModelIndex(), len(self._rows), len(self._rows))
        self._rows.append(dict(row))
        self.endInsertRows()

    def clear(self) -> None:                          # every row out with one signal, not a reset
        self.beginRemoveRows(QModelIndex(), 0, len(self._rows) - 1)
        self._rows = []
        self.endRemoveRows()

    def extend_last(self, blocks: list) -> None:      # a streamed answer grows in place
        self._rows[-1]["blocks"] = blocks
        last = self.index(len(self._rows) - 1)
        self.dataChanged.emit(last, last)

    def reset(self, rows) -> None:
        self.beginResetModel()
        self._rows = [dict(r) for r in rows]
        self.endResetModel()


class Face(QObject):
    """The fake `face`: tokens, rows, the rest of the contract, and the eight slots, each call recorded."""

    talkChanged = Signal()
    readAloudChanged = Signal()

    def __init__(self, rows: Rows, talk: bool = False) -> None:
        super().__init__()
        self._rows, self._talk, self._read, self.calls = rows, talk, False, []

    def set_talk(self, on: bool) -> None:
        self._talk = on
        self.talkChanged.emit()

    def set_read_aloud(self, on: bool) -> None:
        self._read = on
        self.readAloudChanged.emit()

    tokens = Property("QVariantMap", lambda self: TOKENS, constant=True)
    rows = Property(QObject, lambda self: self._rows, constant=True)
    composer = Property("QVariantMap", lambda self: dict(COMPOSER), constant=True)
    link = Property(str, lambda self: "ok", constant=True)
    talkAvailable = Property(bool, lambda self: self._talk, notify=talkChanged)
    readAloudAvailable = Property(bool, lambda self: self._read, notify=readAloudChanged)
    attachAvailable = Property(bool, lambda self: False, constant=True)
    levels = Property("QVariantList", lambda self: [], constant=True)

    @Slot(str)
    def textEdited(self, text: str) -> None:
        self.calls.append(("textEdited", text))

    @Slot()
    def send(self) -> None:
        self.calls.append(("send",))

    @Slot(str)
    def talkToggle(self, origin: str) -> None:
        self.calls.append(("talkToggle", origin))

    @Slot(str)
    def speakEntry(self, entry_id: str) -> None:
        self.calls.append(("speakEntry", entry_id))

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
    def copyText(self, entry: str) -> None:
        self.calls.append(("copyText", entry))

    @Slot(str)
    def linkActivated(self, url: str) -> None:
        self.calls.append(("linkActivated", url))


CARD = {"cardId": "c1", "title": "Dosyayı sil", "body": "Bir dosya silinecek.", "classLabel": "Onay", "waiting": True,
        "leftLabel": "2 dk", "canDecide": True, "lockNote": "", "basisAvailable": True, "resultLabel": ""}
NOTICE = {"kind": "error", "strong": "Hata", "text": "Cevap alınamadı.", "actionLabel": "Yeniden dene", "actionId": "a1"}


class CardFace(Face):
    """The fake face with the two row maps; None leaves a map out, as an older face does."""

    mapsChanged = Signal()

    def __init__(self, rows: Rows, talk: bool = False) -> None:
        super().__init__(rows, talk)
        self._cards = self._notices = None

    def set_maps(self, cards, notices) -> None:
        self._cards, self._notices = cards, notices
        self.mapsChanged.emit()

    cards = Property("QVariant", lambda self: self._cards, notify=mapsChanged)
    notices = Property("QVariant", lambda self: self._notices, notify=mapsChanged)

    @Slot(str, str)
    def cardTap(self, card: str, choice: str) -> None:
        self.calls.append(("cardTap", card, choice))

    @Slot(str)
    def cardBasis(self, card: str) -> None:
        self.calls.append(("cardBasis", card))

    @Slot(str)
    def noticeAction(self, action: str) -> None:
        self.calls.append(("noticeAction", action))


CLAMP = {**TOKENS, "size_salih_clamp_lines": face_tokens.TOKENS["size"]["salih_clamp_lines"]}   # MSGACTIONS1: TOKENS stays pre-K55
LONG_ANSWER = "kelime " * 90                     # ~12 lines: past the 8 line clamp, its turn shorter than the view


class ClampFace(Face):
    tokens = Property("QVariantMap", lambda self: CLAMP, constant=True)


class ClampCardFace(CardFace):
    tokens = Property("QVariantMap", lambda self: CLAMP, constant=True)


NO_END = {**face_tokens.as_qml_dict(), "motion_medium": 3_600_000}   # READTEST1: a motion never ends by itself in a test


class MotionFace(Face):
    tokens = Property("QVariantMap", lambda self: NO_END, constant=True)


class MotionView(QQuickView):
    """READTEST1: a window that allows motion; a plain QQuickView has no reducedMotion, so nothing moves in it."""

    reducedMotion = Property(bool, lambda self: False, constant=True)


_SEEN: list = []                                  # network, process or live-database events seen while a view is up
_RECORD = [False]
_WATCH = ("socket.", "urllib.", "subprocess.", "os.system", "os.exec", "os.spawn", "os.startfile", "webbrowser.")


def _audit(event, args):
    if _RECORD[0] and (event.startswith(_WATCH) or (event == "open" and "jarvis.db" in str(args[0] if args else ""))):
        _SEEN.append(event)


sys.addaudithook(_audit)


def pump(ms=30):
    QTest.qWait(ms)


def walk(item):
    yield item
    for child in item.childItems():
        yield from walk(child)


def num(value):
    return getattr(value, "value", value)


def source(name):
    return (QML / name).read_text(encoding="utf-8")


def no_comments(text):
    return re.sub(r"//[^\n]*", "", text)


def code_only(text):                              # comments and string literals removed
    return re.sub(r'"(?:[^"\\\n]|\\.)*"', '""', no_comments(text))


class StaticContractTests(unittest.TestCase):
    """The QML contract read from the source: what the files may name, draw with and react to."""

    def test_fixture_tables_follow_the_real_tokens(self):                  # ASTRAFIX5SRB-PS: no stale copy
        from jarvis.face.tokens import as_qml_dict
        real = as_qml_dict()
        for k, (size, line) in TYPE.items():
            self.assertEqual((size, line), (real[f"type_{k}_size"], real[f"type_{k}_line"]), k)
        self.assertEqual(TOKENS["radius_code"], real["radius_code"])
        self.assertEqual(COLUMN, real["size_reading_col_max"])

    def test_imports_and_no_outside_world(self):
        allowed = {"import QtQuick", "import QtQuick.Templates as T"}
        banned = re.compile(r"openUrlExternally|XMLHttpRequest|LocalStorage|FileDialog|WebSocket|"
                            r"\bQt\.(?:include|createComponent|createQmlObject|resolvedUrl)\b|\bsource\s*:|\bfetch\s*\(")
        for name in OWNED:
            with self.subTest(name):
                text = source(name)
                imports = {line.strip() for line in text.splitlines() if line.strip().startswith("import ")}
                self.assertLessEqual(imports, allowed)
                self.assertIsNone(banned.search(code_only(text)))

    def test_msgactions1_turn_keeps_the_qml_contract(self):
        """MSGACTIONS1 acceptance: qml_contract == [] with its names present; every turn.tk token it reads exists."""
        names = ("answerClamp", "answerBlocks", "answerActions", "copyButton", "collapseButton")
        text = source("JarvisTurn.qml")
        self.assertEqual(qml_contract.check(text, names), [])
        read = re.compile(r"\btk\s*\??\.\s*(\w+)")      # turn.tk.x, tk.x, tk?.x, spaced
        used = set(read.findall(code_only(text)))
        self.assertIn("size_salih_clamp_lines", used)
        self.assertLessEqual(used, set(face_tokens.as_qml_dict()))
        for name in names:                     # negative: a dropped name is a finding, also when only a comment keeps it
            with self.subTest(dropped=name):
                gone = text.replace(f'objectName: "{name}"', f'// objectName: "{name}"')
                self.assertIn(("NAME", name), [(f.rule, f.detail) for f in qml_contract.check(gone, names)])
        for alias in ("turn.tk.", "tk.", "turn.tk?.", "turn . tk . "):   # negative: an unknown token fails the subset
            with self.subTest(alias=alias):
                fake = set(read.findall(code_only(text + f"\nx: {alias}size_no_such_token")))
                self.assertIn("size_no_such_token", fake)

    def test_colours_and_sizes_come_from_tokens(self):
        named ={"ReadingView.qml": {"readonly property int columnWidth: 736", "readonly property int hitMin: 44",
                                   "readonly property int quoteMax: 4000"},
                "Blocks.qml": {"readonly property var niceSteps: [1, 2, 5]", "readonly property int decade: 10",  # CHARTPOL1 chart
                               "readonly property int maxIntervals: 5", "readonly property int minIntervals: 3",
                               'readonly property var groupDigits: new RegExp("\\\\B(?=(\\\\d{3})+(?!\\\\d))", "g")',
                               "readonly property real areaAlpha: 0.28", "readonly property real badgeAlpha: 0.1",
                               "readonly property real tension: 0.35", "readonly property real strokeWidth: 2.5",
                               "readonly property var dash: [3, 4]"}}
        for name in OWNED:
            with self.subTest(name):
                text = no_comments(source(name))
                self.assertIsNone(re.search(r"#[0-9A-Fa-f]{3,8}\b", text))
                self.assertIsNone(re.search(r"\bQt\.(?:rgba|hsla|hsva|lighter|darker|tint|color)\b", text))
                self.assertIsNone(re.search(r'\bcolor\s*:\s*"(?!transparent")', text))
                for line in code_only(source(name)).splitlines():
                    if line.strip() in named.get(name, set()):
                        continue
                    bare = re.findall(r"(?<![\w.])\d+(?:\.\d+)?(?![\w.])", line)
                    self.assertLessEqual(set(bare), {"0", "1", "2"}, line)

    def test_every_text_is_plain(self):
        for name in OWNED:
            with self.subTest(name):
                text = code_only(source(name))
                texts = len(re.findall(r"\b(?:Text|TextEdit)\s*\{", text))
                plain = len(re.findall(r"textFormat:\s*(?:Text|TextEdit)\.PlainText\b", text))
                self.assertEqual(texts, plain)
                self.assertIsNone(re.search(r"RichText|StyledText|MarkdownText|AutoText|onLinkActivated", text))

    def test_no_motion_timer_or_press_and_hold(self):
        banned = re.compile(r"\b(?:Timer|onPressAndHold|pressAndHold|Behavior|Transition|transitions|states|\w*Animation)\b")
        for name in OWNED:
            with self.subTest(name):
                self.assertIsNone(banned.search(code_only(source(name))))

    def test_every_clickable_has_a_name(self):
        names = props = areas = 0
        for name in OWNED:
            text = no_comments(source(name))
            props += len(re.findall(r"property string accessibleName\b", text))
            names += len(re.findall(r"Accessible\.name:\s*accessibleName\b", text))
            areas += len(re.findall(r"\bMouseArea\s*\{", text))
        self.assertEqual(props, names)
        self.assertGreater(areas, 0)
        self.assertLessEqual(areas, names)

    def test_no_other_module_named(self):
        words = [w + "_" for w in ("talk", "telegram", "brain")]
        files = [QML / n for n in OWNED] + [Path(__file__), ROOT / "scripts" / "test_durations.d" / "FACEREAD1.json"]
        for path in files:
            text = path.read_text(encoding="utf-8")
            for word in words:
                self.assertNotIn(word, text, path.name)


def para(text, **span):
    return {"t": "p", "spans": [{"s": text, **span}]}


def salih(eid, text, **row):
    return {"entryId": eid, "kind": "turn", "who": "salih", "sourceLabel": "PC", "time": "09:41",
            "blocks": [{"t": "p", "spans": [{"s": text}]}], **row}


def jarvis(eid, blocks, **row):
    return {"entryId": eid, "kind": "turn", "who": "jarvis", "time": "09:42", "blocks": list(blocks), **row}


def chat(n):
    return [salih(f"s{i}", f"Soru {i}") if i % 2 == 0 else jarvis(f"j{i}", [para("Uzun bir cevap satırı. " * 12)])
            for i in range(n)]


_NOISE: list = []


def _qt_message(mode, context, message):          # a QML message reaching Qt's log fails the running test
    if mode != QtMsgType.QtInfoMsg and re.search(r"\.qml|QML|Binding loop|Polish loop|Layout", message):
        _NOISE.append(message)


C ={k: v.lower() for k, v in COLORS.items()}
TABLE = {"t": "table", "head": ["Ad", "Değer"], "rows": [["bir", "1"], ["iki", "2"]], "align": ["left", "right"]}
STYLED = {"t": "p", "spans": [{"s": "Kalın", "b": True}, {"s": " ve "}, {"s": "kod", "c": True}, {"s": " ile "},
                              {"s": "buraya", "href": "ornek.test/yol"}, {"s": " git."}]}
ALL_BLOCKS = [{"t": "h", "level": 2, "spans": [{"s": "Başlık iki"}]}, {"t": "h", "level": 3, "text": "Başlık üç"},
              para("Düz paragraf."), STYLED,
              {"t": "ul", "items": ["bir", {"spans": [{"s": "iki"}], "items": ["alt"]}]},
              {"t": "ol", "items": ["bir", {"text": "iki", "items": ["alt"]}]},
              TABLE, {"t": "code", "lang": "py", "text": "print('merhaba')"},
              {"t": "note", "spans": [{"s": "Bir not."}]}, {"t": "rule"}]
WIDE = {"t": "table", "head": [f"Sütun {i}" for i in range(30)], "rows": [[f"değer {i}" for i in range(30)]] * 2}
WIDE_CASES = {
    "salih word": [salih("s0", LONG)],
    "answer word": [jarvis("j0", [para(LONG)])],
    "styled word": [jarvis("j0", [para(LONG, b=True)])],
    "heading word": [jarvis("j0", [{"t": "h", "level": 2, "spans": [{"s": LONG}]}])],
    "list word": [jarvis("j0", [{"t": "ul", "items": [LONG, {"text": "a", "items": [LONG]}]}])],
    "note word": [jarvis("j0", [{"t": "note", "spans": [{"s": LONG}]}])],
    "cell word": [jarvis("j0", [{"t": "table", "head": ["a"], "rows": [[LONG]]}])],
    "wide table": [jarvis("j0", [WIDE])],
    "wide code": [jarvis("j0", [{"t": "code", "text": LONG}])],
}
BAD = [None, 7, "metin", [], {}, {"t": "video"}, {"t": "h", "level": "x", "spans": 5},
       {"t": "p", "spans": [None, 3, {"s": None}, {"s": "ok", "href": 9}]}, {"t": "ul", "items": [None, 4, {"items": "x"}]},
       {"t": "table", "head": "x", "rows": [None, "y", [1, None]], "align": 5}, {"t": "code", "text": 5},
       {"t": "note"}, {"t": "rule", "level": []}]


def spread(item):                                 # every visible item, a sideways-scrolling box counted as one
    if not item.isVisible():
        return
    yield item
    if item.objectName() in ("tableBox", "codeBox"):
        return
    for child in item.childItems():
        yield from spread(child)


class ReadingViewTests(unittest.TestCase):
    """The reading view against the fake face: layout, type, width, actions, scrolling and refusal."""

    def setUp(self):
        self.warnings, self.view = [], None
        _NOISE.clear()
        _SEEN.clear()
        _RECORD[0] = True
        self.addCleanup(qInstallMessageHandler, qInstallMessageHandler(_qt_message))   # restored after the test

    def tearDown(self):
        _RECORD[0] = False
        self._close()
        self.assertEqual(self.warnings + _NOISE, [])
        self.assertEqual(_SEEN, [])

    def load(self, rows=(), talk=False, face=Face, view=QQuickView):
        self.rows, self.view = Rows(rows), view()
        self.face = face(self.rows, talk)
        self.view.engine().warnings.connect(lambda found: self.warnings.extend(w.toString() for w in found))
        self.view.rootContext().setContextProperty("face", self.face)
        self.view.setResizeMode(QQuickView.ResizeMode.SizeRootObjectToView)
        self.view.resize(900, 700)
        self.view.setSource(QUrl.fromLocalFile(str(QML / "ReadingView.qml")))
        self.assertEqual(self.view.status(), QQuickView.Status.Ready, [e.toString() for e in self.view.errors()])
        self.view.show()
        pump(80)
        self.root = self.view.rootObject()
        self.flick = self.one("readingList")

    def _close(self):
        if self.view is not None:
            self.view.close()
            self.view.deleteLater()
            self.view = None
            pump(10)

    def at(self, item):                           # the item's rectangle in the window
        p = item.mapToScene(QPointF(0, 0))
        return p.x(), p.y(), item.width(), item.height()

    def items(self, name=None, kind=None, under=None):
        found = [i for i in walk(under or self.root) if i.isVisible()
                 and (name is None or i.objectName() == name) and (kind is None or i.inherits(kind))]
        return sorted(found, key=lambda i: (round(self.at(i)[1]), self.at(i)[0]))

    def one(self, name, under=None):
        found = self.items(name, under=under)
        self.assertEqual(len(found), 1, name)
        return found[0]

    def color(self, item):
        return item.property("color").name()

    def js(self, item, expr):       # enums and grouped values PySide cannot convert are read through QML itself
        result = QQmlExpression(self.view.rootContext(), item, expr).evaluate()
        return result[0] if isinstance(result, tuple) else result

    def font(self, item):
        return item.property("font")

    def shown(self, blocks):                      # the blocks a Blocks column draws
        return [c for c in blocks.childItems() if c.inherits("QQuickLoader") and c.isVisible()]

    def click(self, item):
        c = item.mapToScene(QPointF(item.width() / 2, item.height() / 2))
        QTest.mouseClick(self.view, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QPoint(int(c.x()), int(c.y())))
        pump()

    def hover(self, item):                        # MSGACTIONS1: the pointer rests on the item's centre
        c = item.mapToScene(QPointF(item.width() / 2, item.height() / 2))
        QTest.mouseMove(self.view, QPoint(1, 1))      # a move to the last test's point sends no event
        QTest.mouseMove(self.view, QPoint(int(c.x()), int(c.y())))
        pump()

    def press(self, item):                        # MSGACTIONS1: hover shows the action row, then click
        self.hover(item)
        self.click(item)

    def wheel(self, notches):                     # positive notches scroll up, towards older turns
        pos = QPointF(450, 350)
        event = QWheelEvent(pos, pos, QPoint(0, 0), QPoint(0, 120 * notches), Qt.MouseButton.NoButton,
                            Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False)
        QGuiApplication.sendEvent(self.view, event)
        pump()

    def test_layout_column_padding_and_gaps(self):
        self.load([salih("s0", "Merhaba"), jarvis("j0", [para("Cevap.")]), salih("s1", "İkinci soru")])
        boxes = [self.at(b) for b in self.items("turnBody")]
        self.assertEqual([(x, w) for x, _, w, _ in boxes], [(LEFT, COLUMN)] * 3)
        self.assertEqual(boxes[0][1], TOKENS["space_16"])
        self.assertEqual(boxes[1][1] - boxes[0][1] - boxes[0][3], 30)
        self.assertEqual(boxes[2][1] - boxes[1][1] - boxes[1][3], 30)

    def test_thin_scrollbars_only_on_overflow(self):
        from jarvis.face.tokens import as_qml_dict

        class AstraFace(Face):
            tokens = Property("QVariantMap", lambda self: as_qml_dict(), constant=True)

        self.load([jarvis("j0", [WIDE])], face=AstraFace)
        vertical = self.made("readingScroll")[0]
        self.assertFalse(vertical.isVisible())
        horizontal = self.one("sideScroll")
        self.view.resize(900, 100)
        QGuiApplication.processEvents()
        self.assertTrue(vertical.isVisible())
        for bar, dimension in ((vertical, "width"), (horizontal, "height")):
            self.assertEqual(self.js(bar, "Number(policy)"), 0)  # AsNeeded
            self.assertTrue(self.js(bar, "background === null"))
            self.assertEqual(self.js(bar, "contentItem." + dimension), 6)
            self.assertEqual(self.js(bar, "String(contentItem.color)"), as_qml_dict()["color_scroll"].lower())
            self.assertEqual(bar.property(dimension), HIT)

    def test_axis_width_and_top_gap(self):        # FACECILA1 F37: FaceWindow hands the composer's axis in
        self.load([salih("s0", "Merhaba")])
        self.assertEqual((self.root.property("axisWidth"), self.root.property("columnWidth")), (COLUMN, COLUMN))
        self.assertEqual((self.root.property("topGap"), self.flick.property("topMargin")),
                         (TOKENS["space_16"], TOKENS["space_16"]))
        for axis, column in ((600, 600), (2000, 900)):      # narrower follows; wider clamps to the 900 view
            self.root.setProperty("axisWidth", axis)
            pump(40)
            x, _, w, _ = self.at(self.one("turnBody"))
            self.assertEqual((x, w), ((900 - column) / 2, column))
        self.root.setProperty("topGap", TOKENS["space_24"])
        pump(40)
        self.assertEqual(self.flick.property("topMargin"), TOKENS["space_24"])

    def test_salih_turn_is_a_thin_panel(self):
        self.load([salih("s0", "Bugün ne var?", voiceSeconds=75)])
        panel, content = self.one("salihTurn"), self.one("salihContent")
        self.assertEqual((self.color(panel), self.js(panel, "String(border.color)"), self.js(panel, "border.width")),
                         (C["surface1"], C["line1"], 1))
        self.assertEqual(panel.property("radius"), TOKENS["radius_panel"])
        (px, py, pw, ph), (cx, cy, cw, ch) = self.at(panel), self.at(content)
        self.assertEqual((cy - py, cx - px, px + pw - cx - cw, py + ph - cy - ch), (14, 20, 20, 12))
        header = {"salihMeta", "salihWho", "sourcePill", "salihTime", "voiceMeta", "voiceText", "micGlyph"}
        self.assertEqual([i.objectName() for i in walk(self.root) if i.objectName() in header], [])   # USERMSG1: no header
        self.assertEqual(self.at(self.one("salihClamp"))[1], cy)       # the text is the content's first row
        body = self.one("runText", under=self.one("salihBlocks"))
        self.assertEqual((body.property("text"), self.color(body)), ("Bugün ne var?", C["text1"]))
        self.assertLess(abs(self.font(body).pixelSize() - TYPE["turn"][0]), 1)

    def test_jarvis_answer_is_open_text_with_text_buttons(self):
        self.load([jarvis("j0", [para("Cevap.")], readMinutes=3), jarvis("j1", [para("İkinci.")])])
        first = self.items("jarvisTurn")[0]
        self.assertEqual(self.items(kind="QQuickRectangle", under=first), [])      # no panel, no bubble
        who, time = self.one("jarvisWho", under=first), self.one("jarvisTime", under=first)
        self.assertEqual((who.property("text"), self.color(who), self.font(who).weight()),
                         ("JARVIS", C["accent"], QFont.Weight.DemiBold))
        self.assertEqual((time.property("text"), self.color(time)), ("09:42", C["text3"]))
        self.assertEqual([t.property("text") for t in self.items("readTime")], ["yaklaşık 3 dk okuma"])
        buttons = self.items("copyButton") + self.items("collapseButton")
        self.assertEqual(len(buttons), 2)                                           # a short answer has no Daralt
        self.hover(who)                                                             # MSGACTIONS1: the row shows on hover
        for button in self.items("copyButton", under=first):
            self.assertEqual((button.height(), self.color(button.childItems()[0])), (HIT, C["text2"]))
        self.assertEqual({b.childItems()[0].property("text") for b in buttons}, {"Kopyala"})
        self.assertEqual(self.items("readAloudButton"), [])

    def test_headings_paragraph_and_styled_spans(self):
        self.load([jarvis("j0", ALL_BLOCKS)])
        heads = [self.one("runText", under=h) for h in self.items("headingBlock")]
        self.assertEqual([h.property("text") for h in heads], ["Başlık iki", "Başlık üç"])
        for head, key in zip(heads, ("h2", "h3")):
            self.assertLess(abs(self.font(head).pixelSize() - TYPE[key][0]), 1)
            self.assertEqual((self.font(head).weight(), self.color(head)), (QFont.Weight.DemiBold, C["text1"]))
        plain, styled = self.items("paraBlock")
        body = self.one("runText", under=plain)
        self.assertEqual((body.property("text"), self.color(body)), ("Düz paragraf.", C["text1"]))
        self.assertLess(abs(self.font(body).pixelSize() - TYPE["body"][0]), 1)
        flow = self.one("runFlow", under=styled)
        pieces = {p.property("text").strip(): p for p in self.items(kind="QQuickTextEdit", under=flow)}
        self.assertEqual(self.font(pieces["Kalın"]).weight(), QFont.Weight.DemiBold)
        code = pieces["kod"]
        self.assertEqual(self.font(code).family(), TOKENS["type_family_mono"])
        self.assertLess(abs(self.font(code).pixelSize() - TYPE["code"][0]), 1)
        self.assertEqual([self.color(r) for r in self.items(kind="QQuickRectangle", under=code)], [C["surface3"]])
        link = pieces["buraya"]
        self.assertEqual((self.color(link), self.font(link).underline()), (C["link"], False))
        self.assertEqual(self.color(pieces["ve"]), C["text1"])

    def test_lists_hang_their_markers_two_levels_deep(self):
        self.load([jarvis("j0", ALL_BLOCKS)])
        lists = self.items("listBlock")
        self.assertEqual(len(lists), 2)
        for block, marks, indent in zip(lists, (["•", "•", "◦"], ["1.", "2.", "1."]), (24, 32)):
            with self.subTest(marks[0]):
                x0 = self.at(block)[0]
                markers, texts = self.items("listMarker", under=block), self.items("runText", under=block)
                self.assertEqual([m.property("text") for m in markers], marks)
                self.assertEqual([t.property("text") for t in texts], ["bir", "iki", "alt"])
                self.assertEqual([self.at(m)[0] - x0 for m in markers], [0, 0, indent])
                self.assertEqual([self.at(t)[0] - x0 for t in texts], [indent, indent, 2 * indent])
                self.assertEqual({self.color(m) for m in markers}, {C["text2"]})

    def test_table_head_cells_and_row_rules(self):
        self.load([jarvis("j0", [TABLE])])
        box = self.one("tableBox")
        head = self.items("runText", under=self.one("tableHead"))
        self.assertEqual([h.property("text") for h in head], ["Ad", "Değer"])
        for cell in head:
            f = self.font(cell)
            self.assertEqual((self.color(cell), f.capitalization(), f.weight()),
                             (C["text3"], QFont.Capitalization.AllUppercase, QFont.Weight.DemiBold))
            self.assertLess(abs(f.pixelSize() - TYPE["label"][0]), 1)
        top = self.at(head[0])[1]
        cells = [c for c in self.items("runText", under=box) if self.at(c)[1] > top]
        self.assertEqual([c.property("text") for c in cells], ["bir", "1", "iki", "2"])
        for cell in cells:
            self.assertLess(abs(self.font(cell).pixelSize() - TYPE["cell"][0]), 1)
        self.assertEqual(self.js(cells[1], "Number(horizontalAlignment)"), 2)          # Qt.AlignRight
        rules = self.items("tableRule", under=box)
        self.assertEqual([(r.height(), self.color(r)) for r in rules], [(1, C["line1"])] * 2)
        for rule, first in zip(rules, cells[::2]):
            self.assertLess(self.at(head[0])[1], self.at(rule)[1])
            self.assertLessEqual(self.at(rule)[1] + 1, self.at(first)[1])
        self.assertEqual({r.objectName() for r in self.items(kind="QQuickRectangle", under=box)}, {"tableRule"})

    def test_code_note_and_rule(self):
        self.load([jarvis("j0", ALL_BLOCKS[7:])])
        block, code = self.one("codeBlock"), self.one("codeText")
        self.assertEqual((self.color(block), block.property("radius")), (C["surface1"], TOKENS["radius_button"]))
        self.assertEqual((code.property("text"), self.font(code).family()), ("print('merhaba')", TOKENS["type_family_mono"]))
        self.assertLess(abs(self.font(code).pixelSize() - TYPE["code"][0]), 1)
        note = self.one("notePanel")
        self.assertEqual((self.color(note), note.property("radius")), (C["accent_surface"], TOKENS["radius_button"]))
        self.assertEqual(self.items(kind="QQuickRectangle", under=note), [note])        # no stripe
        self.assertEqual(self.color(self.one("runText", under=note)), C["text_soft"])
        rule = self.one("ruleLine")
        self.assertEqual((rule.height(), self.color(rule), rule.width()), (1, C["line1"], COLUMN))

    def test_nothing_is_wider_than_the_column(self):
        for name, rows in WIDE_CASES.items():
            with self.subTest(name):
                self.load(rows)
                boxes = []
                for body in self.items("turnBody"):
                    for item in spread(body):
                        x, _, w, _ = self.at(item)
                        if w > 0:
                            self.assertTrue(LEFT - 0.5 <= x and x + w <= LEFT + COLUMN + 0.5, (item.objectName(), x, w))
                        if item.objectName() in ("tableBox", "codeBox") and item.property("contentWidth") > item.width() + 0.5:
                            boxes.append(item)
                self.assertEqual(len(boxes), int(name.startswith("wide")))
                for box in boxes:
                    self.assertTrue(box.property("clip"))
                    self.assertEqual(len(self.items("sideScroll", under=box)), 1)
                self._close()

    def test_copy_collapse_and_read_aloud(self):
        self.load([jarvis("j0", [para(LONG_ANSWER), para("Son.")])], face=ClampFace)
        clamp, blocks, collapse = self.one("answerClamp"), self.one("answerBlocks"), self.one("collapseButton")
        self.assertEqual((clamp.clip(), clamp.height(), len(self.shown(blocks))), (False, blocks.height(), 2))  # starts open
        self.hover(collapse)
        self.click(collapse)
        self.assertEqual((clamp.clip(), len(self.shown(blocks)), collapse.childItems()[0].property("text")),
                         (True, 2, "Genişlet"))                                     # MSGACTIONS1: clipped, no block dropped
        self.assertAlmostEqual(clamp.height(), self.js(clamp, "limit"), delta=0.01)
        self.assertLess(clamp.height(), blocks.height())
        self.hover(collapse)
        self.click(collapse)
        self.assertEqual((clamp.clip(), clamp.height(), collapse.childItems()[0].property("text")),
                         (False, blocks.height(), "Daralt"))
        self.click(self.one("copyButton"))
        self.assertEqual(self.items("readAloudButton"), [])
        self.face.set_talk(True)                  # dictation on is not read-aloud (FACEVIEWDICT1FIX F4)
        pump()
        self.assertEqual(self.items("readAloudButton"), [])
        self.face.set_read_aloud(True)
        pump()
        self.click(self.one("readAloudButton"))
        self.assertEqual(self.face.calls, [("copyText", "j0"), ("speakEntry", "j0")])   # FACESPEAKBIND1B

    def answer(self, index):                      # bring row `index` to the top: its button, clipped, label
        self.js(self.flick, f"positionViewAtIndex({index}, 0)")
        pump()
        eid = self.rows._rows[index]["entryId"]
        turns = [t for t in self.items("jarvisTurn") if t.property("entryId") == eid]
        self.assertEqual(len(turns), 1, eid)
        button = self.one("collapseButton", under=turns[0])
        return button, self.one("answerClamp", under=turns[0]).clip(), button.childItems()[0].property("text")

    def test_collapse_survives_scrolling_far_away(self):
        self.load(chat(299) + [jarvis("jz", [para(LONG_ANSWER)])], face=ClampFace)
        self.press(self.answer(299)[0])
        self.assertEqual(self.answer(299)[1:], (True, "Genişlet"))
        self.js(self.flick, "positionViewAtBeginning()")
        pump(80)
        self.assertEqual([t for t in self.items("jarvisTurn") if t.property("entryId") == "jz"], [])
        self.js(self.root, "toEnd()")
        pump(80)
        self.assertEqual(self.answer(299)[1:], (True, "Genişlet"))
        self.press(self.answer(299)[0])
        self.assertEqual(self.answer(299)[1:], (False, "Daralt"))
        self.assertEqual(self.face.calls, [])

    def test_collapse_is_kept_per_entry_id(self):
        two = [para(LONG_ANSWER)]                 # MSGACTIONS1: only a long answer has Daralt
        rows = [jarvis(eid, two) for eid in ("__proto__", "constructor", "toString", "a", "A")]
        self.load(rows, face=ClampFace)

        def shown():
            return [self.answer(i)[1] for i in range(len(self.rows._rows))]
        for index in (0, 1, 3):
            self.press(self.answer(index)[0])
        self.assertEqual(shown(), [True, True, False, True, False])
        self.rows.append(jarvis("b", two))
        pump(60)
        self.press(self.answer(5)[0])
        self.rows.extend_last(two + [para("üç")])
        pump(60)
        self.assertEqual(shown(), [True, True, False, True, False, True])
        self.rows.reset(rows)
        pump(80)
        self.assertEqual(shown(), [True, True, False, True, False])
        self.assertEqual(self.face.calls, [])

    def test_collapse_without_an_entry_id_does_nothing(self):
        self.load([jarvis("", [para(LONG_ANSWER)])], face=ClampFace)
        button = self.one("collapseButton")
        self.press(button)
        self.assertEqual((self.one("answerClamp").clip(), button.childItems()[0].property("text")), (False, "Daralt"))
        self.assertEqual((self.js(self.root, "Object.keys(collapsedIds).length"), self.face.calls), (0, []))

    def test_a_queued_follow_yields_to_a_scroll_up(self):
        self.load(chat(40))
        self.js(self.root, "arrived(), scrollBy(-1000)")   # a wheel-up lands between the queued follow and its run
        pump(60)
        self.assertFalse(self.root.property("following"))
        self.assertFalse(self.flick.property("atYEnd"))

    def test_link_reports_its_address_only(self):
        self.load([jarvis("j0", [STYLED])])
        area = self.one("linkArea")
        piece = area.parentItem()
        self.assertEqual((piece.property("text").strip(), self.color(piece), self.font(piece).underline()),
                         ("buraya", C["link"], False))
        self.assertGreaterEqual(min(area.width(), area.height()), HIT)
        self.assertEqual(area.property("accessibleName"), "Bağlantı: ornek.test/yol")
        self.click(area)
        self.assertEqual(self.face.calls, [("linkActivated", "ornek.test/yol")])

    def test_salih_text_stays_literal(self):
        raw = "<b>kalın</b> **yıldız** [bağ](http://ornek.test) `kod` &amp; <img src=x>"
        styled = salih("s1", "", blocks=[{"t": "p", "spans": [{"s": "gizli", "b": True, "href": "ornek.test"}]}])
        self.load([salih("s0", raw), styled])
        texts = self.items("runText")
        self.assertEqual([t.property("text") for t in texts], [raw, "gizli"])
        self.assertEqual(self.items("runFlow") + self.items("linkArea"), [])
        self.assertEqual({self.font(t).weight() for t in texts}, {QFont.Weight.Normal})
        self.assertEqual({self.js(t, "Number(textFormat)") for t in texts}, {0})

    @contextmanager
    def button_down(self, at, release_at=None):
        """The left button is down inside the block; it is released also when an assert in the block fails."""
        left = (self.view, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        QTest.mousePress(*left, at)
        try:
            yield
        finally:
            QTest.mouseRelease(*left, release_at or at)

    def test_a_failed_assert_still_releases_the_mouse_button(self):
        self.load(chat(40), face=MotionFace, view=MotionView)
        bar = self.one("readingScroll")
        x, y, w, h = self.at(bar)
        with self.assertRaisesRegex(AssertionError, "in the block"), self.button_down(QPoint(int(x + w / 2), int(y + h / 2))):
            self.assertTrue(bar.property("pressed"))
            self.fail("in the block")
        self.assertFalse(bar.property("pressed"))

    def test_text_selects_by_mouse_and_a_drag_never_scrolls(self):
        self.load(chat(40))
        self.assertFalse(self.flick.property("interactive"))
        inside = [t for t in self.items("runText") if self.at(t)[1] >= 0 and self.at(t)[1] + self.at(t)[3] <= 680]
        x, y, w, h = self.at(inside[-1])
        before = self.flick.property("contentY")
        start, end = QPoint(int(x + 2), int(y + h - 4)), QPoint(int(x + w - 4), int(y + 4))
        with self.button_down(start, end):
            for step in range(1, 6):
                QTest.mouseMove(self.view, start + (end - start) * step / 5)
                pump(10)
        pump()
        self.assertNotEqual(inside[-1].property("selectedText"), "")
        self.assertEqual(self.flick.property("contentY"), before)
        self.assertTrue(all(t.property("selectByMouse") for t in self.items("runText")))

    def test_follows_the_bottom_while_there(self):
        self.load(chat(40))
        self.assertTrue(self.flick.property("atYEnd"))
        self.rows.append(jarvis("j40", [para("Yeni. " * 40)]))
        pump(60)
        self.assertTrue(self.flick.property("atYEnd"))
        self.rows.extend_last([para("Yeni. " * 120)])
        pump(60)
        self.assertTrue(self.flick.property("atYEnd"))
        self.assertEqual(self.items("newAnswerPill"), [])

    def test_scrolled_up_the_view_stays_and_a_pill_appears(self):
        self.load(chat(40))
        self.wheel(3)
        self.assertFalse(self.flick.property("atYEnd"))
        self.assertFalse(self.root.property("following"))
        anchor = next(r for r in self.items("readingRow") if 0 <= self.at(r)[1] <= 600)
        y = self.at(anchor)[1]
        self.rows.append(jarvis("j40", [para("Kısa.")]))
        pump(60)
        self.rows.extend_last([para("Uzayan cevap. " * 60)])
        pump(60)
        self.assertLess(abs(self.at(anchor)[1] - y), 0.5)
        self.assertFalse(self.flick.property("atYEnd"))
        pill = self.one("newAnswerPill")
        self.assertEqual((pill.height(), pill.property("accessibleName"), pill.childItems()[0].property("text")),
                         (HIT, "En sona git", "En sona git"))
        self.assertGreaterEqual(self.one("readingScroll").width(), HIT)
        self.click(pill)
        self.assertTrue(self.flick.property("atYEnd"))
        self.assertEqual(self.items("newAnswerPill"), [])

    # READTEST1: the arrival of a sent message and the glide to the end, in a window that allows motion.

    def motion(self, name, under=None):           # the one motion helper of that name: a QObject, not an item
        found = [(i, m) for i in walk(under or self.root)
                 for m in i.findChildren(QObject, name, Qt.FindChildOption.FindDirectChildrenOnly)]
        self.assertEqual(len(found), 1, name)
        self.held = found                         # PySide drops the helper's wrapper together with its parent's
        return found[0][1]

    def test_old_row_into_a_chat_emptied_in_the_same_turn_does_not_arrive(self):
        self.load(chat(4), face=MotionFace, view=MotionView)
        self.rows.clear()                         # another chat: its only row comes in before the event loop runs
        self.rows.append(salih("old", "eski"))
        self.assertTrue(self.root.property("following"))   # so only "it did not stand empty" can refuse the row
        pump()
        row = self.one("readingRow")
        self.assertEqual(row.property("entryId"), "old")
        slide = self.motion("salihSlide", row)
        self.assertEqual((slide.property("running"), slide.property("progress")), (False, 0.0))
        self.rows.clear()                         # the other way round: a chat that did stand empty
        pump()
        self.rows.append(salih("first", "ilk"))
        pump()
        row = self.one("readingRow")
        self.assertEqual(row.property("entryId"), "first")
        self.assertTrue(self.motion("salihSlide", row).property("running"))

    def test_scroll_bar_release_leaves_a_glide_running(self):
        self.load(chat(40), face=MotionFace, view=MotionView)
        bar, glide = self.one("readingScroll"), self.motion("endGlide")
        x, y, w, h = self.at(bar)
        middle = QPoint(int(x + w / 2), int(y + h / 2))
        with self.button_down(middle):
            self.assertTrue(bar.property("pressed"))
            self.js(glide, "play()")
            self.assertTrue(glide.property("running"))
        self.assertFalse(bar.property("pressed"))
        self.assertTrue(glide.property("running"))
        with self.button_down(middle):            # the next press does end it
            self.assertFalse(glide.property("running"))

    def test_earlier_row_is_one_centred_line(self):
        self.load([{"entryId": "e0", "kind": "earlier", "readMinutes": 6, "time": "09:10 – 09:40"}, salih("s0", "Soru")])
        line = self.one("earlierLine")
        x, _, w, _ = self.at(line)
        self.assertEqual((line.property("text"), x, w, self.color(line)),
                         ("Önceki 6 tur · 09:10 – 09:40 · Göster", LEFT, COLUMN, C["text3"]))
        self.assertEqual((self.js(line, "Number(horizontalAlignment)"), line.property("lineCount")), (4, 1))

    def test_empty_and_three_hundred_rows_load_quietly(self):
        self.load()
        self.assertEqual(self.items("readingRow") + self.items("newAnswerPill"), [])
        self._close()
        self.load(chat(300))
        pump(100)
        self.assertEqual(self.flick.property("count"), 300)
        self.assertTrue(self.flick.property("atYEnd"))

    def test_every_block_type_alone_loads_quietly(self):
        for block in ALL_BLOCKS:
            with self.subTest(block["t"]):
                self.load([jarvis("j0", [block])])
                self.assertEqual(len(self.shown(self.one("answerBlocks"))), 1)
                self.assertEqual(self.warnings + _NOISE, [])
                self._close()

    def test_malformed_blocks_and_rows_draw_nothing_and_throw_nothing(self):
        self.load([jarvis("j0", BAD), jarvis("j1", []), {**jarvis("j2", []), "blocks": {"t": "p"}},
                   {**jarvis("j3", []), "blocks": "metin"}, jarvis("j4", [para("x")], who="kimse"),
                   {**jarvis("j5", []), "blocks": {"length": 2}}])
        self.assertEqual([len(self.shown(b)) for b in self.items("answerBlocks")], [7, 0, 0, 0, 0])
        self.assertEqual([b.property("item") is None for b in self.items("turnBody")].count(True), 1)
        self.js(self.root, "['j0', 'j1', 'j2', 'j3', 'j5'].forEach(id => toggleCollapsed(id))")   # collapse throws nothing
        pump()
        self.assertEqual([len(self.shown(b)) for b in self.items("answerBlocks")], [7, 0, 0, 0, 0])   # clips, drops none

    def test_every_clickable_is_named_and_large_enough(self):
        self.load([salih("s0", "Soru"), jarvis("j0", ALL_BLOCKS), jarvis("j1", [WIDE])], talk=True)
        areas = self.items(kind="QQuickMouseArea")
        self.assertGreater(len(areas), 0)
        for area in areas:
            owner = area if area.objectName() else area.parentItem()
            with self.subTest(owner.objectName()):
                self.assertNotEqual(owner.objectName(), "")
                self.assertNotEqual(owner.property("accessibleName") or "", "")
                self.assertGreaterEqual(min(area.width(), area.height()), HIT)
        bars = self.items("readingScroll") + self.items("sideScroll")
        self.assertGreaterEqual(len(bars), 2)
        for bar in bars:
            self.assertNotEqual(bar.property("accessibleName") or "", "")
            self.assertGreaterEqual(min(bar.width(), bar.height()), HIT)
        for text in self.items(kind="QQuickText") + self.items(kind="QQuickTextEdit"):
            self.assertEqual(self.js(text, "Number(textFormat)"), 0)

    # FACETURNCARD1B: a row's approval card and notice, drawn by ApprovalCard and NoticeBar where the row is.

    def load_maps(self, rows, cards, notices):
        self.load(rows, face=CardFace)
        self.face.set_maps(cards, notices)
        pump(80)

    def made(self, name):                         # every instance, on screen or not
        return [i for i in walk(self.root) if i.objectName() == name]

    def drawn(self):
        return sorted(t for t in (i.property("text") for i in walk(self.root)) if isinstance(t, str))

    def test_card_and_notice_sit_in_the_row_at_column_width(self):
        self.load_maps([salih("s0", "Soru"), jarvis("j0", [para("Cevap.")], cardId="c1")],
                       {"c1": CARD}, {"s0": NOTICE, "j0": NOTICE})
        panel, blocks = self.one("salihTurn"), self.one("answerClamp")   # MSGACTIONS1: the card sits below the clamp
        card, actions = self.one("approvalCard"), self.one("answerActions")
        first, second = self.items("noticeBar")
        bottom = lambda item: self.at(item)[1] + self.at(item)[3]   # noqa: E731
        self.assertAlmostEqual(self.at(first)[1], bottom(panel) + TOKENS["space_12"], delta=0.01)
        self.assertAlmostEqual(self.at(card)[1], bottom(blocks) + TOKENS["space_16"], delta=0.01)
        self.assertAlmostEqual(self.at(second)[1], bottom(card) + TOKENS["space_12"], delta=0.01)
        self.assertAlmostEqual(self.at(actions)[1], bottom(second) + TOKENS["space_8"], delta=0.01)
        for item in (first, card, second):
            self.assertEqual((self.at(item)[0], self.at(item)[2]), (LEFT, COLUMN))
            for part in spread(item):
                x, _, w, _ = self.at(part)
                self.assertTrue(LEFT - 0.5 <= x and x + w <= LEFT + COLUMN + 0.5, part.objectName())

    def test_taps_reach_the_face_through_the_components_only(self):
        self.load_maps([jarvis("j0", [para("Cevap.")], cardId="c1")], {"c1": CARD}, {"j0": NOTICE})
        for name in ("cardApproveArea", "cardRejectArea", "cardBasisArea", "noticeActionArea"):
            self.click(self.one(name))
        self.assertEqual(self.face.calls, [("cardTap", "c1", "approve"), ("cardTap", "c1", "reject"),
                                           ("cardBasis", "c1"), ("noticeAction", "a1")])
        for name in ("JarvisTurn.qml", "SalihTurn.qml"):
            for slot in ("cardTap", "cardBasis", "noticeAction"):
                self.assertNotIn(slot, code_only(source(name)), name)

    def test_collapse_keeps_the_card_and_the_notice(self):
        self.load([jarvis("j0", [para(LONG_ANSWER), para("İki.")], cardId="c1")], face=ClampCardFace)
        self.face.set_maps({"c1": CARD}, {"j0": NOTICE})
        pump(80)
        self.press(self.one("collapseButton"))
        clamp = self.one("answerClamp")
        self.assertTrue(clamp.clip())
        self.assertAlmostEqual(self.at(self.one("approvalCard"))[1],
                               self.at(clamp)[1] + clamp.height() + TOKENS["space_16"], delta=0.01)
        self.one("noticeBar")

    # MSGACTIONS1: the action row shows on hover or focus; Daralt only on a long answer.

    def test_answer_actions_show_on_hover_or_focus(self):
        self.load([jarvis("j0", [para("Cevap.")])])
        actions, who, copy = self.one("answerActions"), self.one("jarvisWho"), self.one("copyButton")
        state = lambda: (actions.opacity(), actions.isEnabled())   # noqa: E731
        self.assertEqual(state(), (0, False))
        self.assertGreater(actions.height(), 0)                     # hidden, it keeps its height
        self.hover(who)
        self.assertEqual(state(), (1, True))
        self.hover(copy)
        self.assertEqual(state(), (1, True))
        QTest.mouseMove(self.view, QPoint(5, 5))                    # off the turn
        pump()
        self.assertEqual(state(), (0, False))
        self.hover(who)
        self.js(copy, "forceActiveFocus()")
        QTest.mouseMove(self.view, QPoint(5, 5))
        pump()
        self.assertTrue(copy.hasActiveFocus())
        self.assertEqual(state(), (1, True))                        # a focused button keeps the row
        self.assertEqual(self.face.calls, [])

    def test_daralt_only_on_a_long_answer(self):
        self.load([jarvis("j0", [para("Kısa.")]), jarvis("j1", [para(LONG_ANSWER)])], face=ClampFace)
        turns = {t.property("entryId"): t for t in self.items("jarvisTurn")}
        self.assertEqual(self.items("collapseButton", under=turns["j0"]), [])
        self.assertEqual(len(self.items("copyButton", under=turns["j0"])), 1)
        self.one("collapseButton", under=turns["j1"])

    def test_no_clamp_token_no_daralt(self):
        self.load([jarvis("j0", [para(LONG_ANSWER)])])              # the pre-K55 token set
        self.assertEqual(self.items("collapseButton"), [])
        clamp = self.one("answerClamp")
        self.assertEqual((clamp.clip(), clamp.height()), (False, self.one("answerBlocks").height()))

    def test_read_aloud_keeps_its_literal_gate(self):
        self.assertIn("visible: face.readAloudAvailable === true", source("JarvisTurn.qml"))

    def test_maps_that_are_not_objects_or_missing_keys_draw_nothing(self):
        rows = [salih("s0", "Soru"), jarvis("j0", [para("Cevap.")], cardId="c1"),
                jarvis("j1", [para("Yok.")], cardId="yok"), jarvis("j2", [para("Boş.")])]
        for value in (None, "metin", ["c1", "j0"], 7):
            with self.subTest(value=value):
                self.load_maps(rows, value, value)
                self.assertEqual(self.made("approvalCard") + self.made("noticeBar"), [])
                self._close()
        self.load(rows)                           # the plain face has no maps at all
        self.assertEqual(self.made("approvalCard") + self.made("noticeBar"), [])
        self._close()
        self.load_maps(rows, {"c1": CARD, "": CARD}, {"j1": NOTICE})
        self.assertEqual((len(self.made("approvalCard")), len(self.made("noticeBar"))), (1, 1))

    def test_fifty_cards_in_three_hundred_rows_and_an_empty_map_removes_them(self):
        rows = [jarvis(f"j{i}", [para("x")], cardId=f"c{i}") for i in range(300)]
        self.load_maps(rows, {f"c{i}": dict(CARD, cardId=f"c{i}") for i in range(0, 300, 6)}, {})
        def sweep():                              # the list makes only nearby delegates: scroll top to end, collect
            rows, cards, y = set(), set(), self.flick.property("originY") - self.flick.property("topMargin")
            for _ in range(2000):
                self.flick.setProperty("contentY", y)
                pump(1)
                rows.update(r.property("entryId") for r in self.made("readingRow"))
                for card in self.made("approvalCard"):
                    item = card
                    while item.objectName() != "readingRow":
                        item = item.parentItem()
                    cards.add(item.property("entryId"))
                if self.flick.property("atYEnd"):
                    return rows, cards
                y += self.flick.property("height") / 2
            self.fail("the list never reached its end")
        rows_seen, cards_seen = sweep()
        self.assertEqual((len(rows_seen), cards_seen), (300, {f"j{i}" for i in range(0, 300, 6)}))
        self.face.set_maps({}, {})
        pump(80)
        self.assertEqual(sweep()[1], set())

    def test_hostile_keys_are_only_looked_up_never_drawn(self):
        def texts(key):
            self.load_maps([salih(key, "Soru"), jarvis(key, [para("Cevap.")], cardId=key)],
                           {key: CARD}, {key: NOTICE})
            found = self.drawn()
            self._close()
            return found
        for key in HOSTILE_TEXT:
            with self.subTest(key=repr(key)):
                found = texts(key)
                self.assertTrue(key == "" or key not in found, found)   # no Text is the key; zero warnings: tearDown

    def test_turns_pass_the_qml_contract(self):
        for name in ("JarvisTurn.qml", "SalihTurn.qml"):
            self.assertEqual(qml_contract.check_file(QML / name), [], name)


if __name__ == "__main__":
    unittest.main()
