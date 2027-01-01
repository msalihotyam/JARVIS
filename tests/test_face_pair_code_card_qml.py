"""FACEPAIRCODE1B: the one-time pairing code card of the Predator window (QML CONTRACT 18).

* It only draws `face.pairCode` and calls face.pairCodeHide(); a missing key reads as empty / false.
* It runs against a fake `face` (no backend); one QML warning fails a test.
"""
from __future__ import annotations

import os
import re
import sys
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_CONTROLS_STYLE", "Basic")

from PySide6.QtCore import (QEvent, QObject, QPointF, Property, Qt, QtMsgType, QUrl, Signal, Slot,  # noqa: E402
                            qInstallMessageHandler)
from PySide6.QtGui import QColor, QGuiApplication, QKeyEvent  # noqa: E402
from PySide6.QtQml import QQmlProperty  # noqa: E402
from PySide6.QtQuick import QQuickView  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402

import jarvis.face.view  # noqa: E402,F401  registers the Theme singleton of Arrive.qml
from jarvis.face.tokens import as_qml_dict  # noqa: E402
from tests import qml_contract  # noqa: E402
from tests.adversarial import HOSTILE_TEXT, each  # noqa: E402
from tests.loose_wrappers import class_name  # noqa: E402

_APP = QGuiApplication.instance() or QGuiApplication([])

ROOT = Path(__file__).resolve().parents[1]
QML = ROOT / "jarvis" / "face" / "qml" / "PairCodeCard.qml"
TK = as_qml_dict()
SHOWN = {"visible": True, "codeText": "482 913", "leftLabel": "4:59",
         "note": "Kodu diğer bilgisayarda gir."}
KEYS = ("visible", "codeText", "leftLabel", "note")
LINES = ("pairCodeCaption", "pairCodeText", "pairCodeLeftRow", "pairCodeNote", "pairCodeClose")
BIG = "xxxxxxx " * (1 << 17)                     # 1 MiB of words (an unbroken 1 MiB run costs Qt ~60 s a Text)


def hexa(value):                                  # a token string or a QColor, as #AARRGGBB
    return QColor(value).name(QColor.NameFormat.HexArgb).upper()


def tk(key):
    return hexa(TK[key])


def _tokens(self):
    return TK


class Bare(QObject):
    """A `face` with the tokens only: face.pairCode reads as undefined."""

    tokens = Property("QVariantMap", _tokens, constant=True)


class Face(Bare):
    """The fake `face`: the tokens, a settable pairCode and the pairCodeHide slot, recorded."""

    pairCodeChanged = Signal()

    def __init__(self, pair=None) -> None:
        super().__init__()
        self.hides = 0
        self._pair = pair

    def _get(self):
        return self._pair

    def put(self, pair):
        self._pair = pair
        self.pairCodeChanged.emit()

    pairCode = Property("QVariant", _get, notify=pairCodeChanged)

    @Slot()
    def pairCodeHide(self):
        self.hides += 1


_SEEN: list = []                                  # network, process or live-database events seen while a view is up
_RECORD = [False]
_WATCH = ("socket.", "urllib.", "subprocess.", "os.system", "os.exec", "os.spawn", "os.startfile", "webbrowser.")


def _audit(event, args):
    if _RECORD[0] and (event.startswith(_WATCH) or (event == "open" and "jarvis.db" in str(args[0] if args else ""))):
        _SEEN.append(event)


sys.addaudithook(_audit)
_NOISE: list = []


def _qt_message(mode, context, message):          # a QML message reaching Qt's log fails the running test
    if mode != QtMsgType.QtInfoMsg and re.search(r"\.qml|QML|Binding loop|Polish loop|Layout", message):
        _NOISE.append(message)


def pump(ms=30):
    QTest.qWait(ms)


def num(value):                                   # a Qt enum or a plain int, as an int
    return int(getattr(value, "value", value))


def walk(item):
    yield item
    for child in item.childItems():
        yield from walk(child)


def no_comments(text):
    return re.sub(r"//[^\n]*", "", text)


def code_only(text):                              # comments and string literals removed
    return re.sub(r'"(?:[^"\\\n]|\\.)*"', '""', no_comments(text))


class StaticContractTests(unittest.TestCase):
    """The QML contract read from the source (negative 4)."""

    def setUp(self):
        self.text = QML.read_text(encoding="utf-8")

    def test_shared_contract_checker_is_clean(self):
        self.assertEqual(qml_contract.check(self.text, ("pairCodeClose",)), [])

    def test_imports_and_no_outside_world(self):
        imports = {line.strip() for line in self.text.splitlines() if line.strip().startswith("import ")}
        self.assertEqual(imports, {"import QtQuick"})
        banned = re.compile(r"openUrlExternally|XMLHttpRequest|LocalStorage|FileDialog|WebSocket|Clipboard|"
                            r"clipboard|\bQt\.(?:include|createComponent|createQmlObject|resolvedUrl)\b|"
                            r"\bsource\s*:|\bfetch\s*\(")
        self.assertIsNone(banned.search(code_only(self.text)))
        contexts = set(re.findall(r"\b([a-z]\w*)\.(?:tokens|pairCode|pairCodeHide)\b", code_only(self.text)))
        self.assertEqual(contexts, {"face"})

    def test_no_timer_hold_log_or_motion(self):
        code = code_only(self.text)
        for banned in (r"\bTimer\b", r"onPressAndHold", r"console\.", r"\bBehavior\b", r"Animation\b"):
            self.assertIsNone(re.search(banned, code), banned)

    def test_colours_and_sizes_come_from_tokens(self):
        text = no_comments(self.text)
        self.assertIsNone(re.search(r"#[0-9A-Fa-f]{3,8}\b", text))
        self.assertIsNone(re.search(r"\bQt\.(?:rgba|hsla|hsva|lighter|darker|tint|color)\b", text))
        widths = 0
        for number, line in enumerate(code_only(self.text).splitlines(), start=1):
            if re.fullmatch(r"\s*width: root\.t\.space_24 \* 15\s*", line):
                widths += 1                                           # 360 per ÖN specs-30c, the card only
                continue
            numbers = set(re.findall(r"(?<![\w.])\d+(?:\.\d+)?(?!\w)", line))     # literals, not space_14
            self.assertEqual(numbers - {"0", "1", "2"}, set(), f"line {number}: {line}")
        self.assertEqual(widths, 1)
        self.assertEqual(TK["space_24"] * 15, 360)

    def test_text_is_plain_and_never_selectable(self):
        code = code_only(self.text)
        self.assertEqual(len(re.findall(r"\bText\s*\{", code)), len(re.findall(r"textFormat:\s*Text\.PlainText\b", code)))
        self.assertIsNone(re.search(r"\b(?:TextEdit|TextArea|TextInput|RichText|StyledText|MarkdownText|selectByMouse|"
                                    r"persistentSelection|selectAll|copy)\b", code))


class PairCodeCardTests(unittest.TestCase):
    """The card drawn offscreen against the fake `face`; any QML warning fails (acceptance 1-4, negatives 1-3)."""

    def setUp(self):
        self.warnings, self.view, self.face = [], None, None
        _NOISE.clear()
        _SEEN.clear()
        _RECORD[0] = True
        self.addCleanup(qInstallMessageHandler, qInstallMessageHandler(_qt_message))
        self.load(Face(dict(SHOWN)))

    def tearDown(self):
        _RECORD[0] = False
        self._close()
        self.assertEqual(self.warnings + _NOISE, [])
        self.assertEqual(_SEEN, [])

    def _close(self):                             # the view goes first: a face freed under it logs a TypeError
        if self.view is not None:
            self.view.close()
            self.view.deleteLater()
            self.view = None
            pump(10)

    def load(self, face):
        self._close()
        self.face = face
        self.view = QQuickView()
        self.view.engine().warnings.connect(lambda found: self.warnings.extend(w.toString() for w in found))
        self.view.rootContext().setContextProperty("face", self.face)
        self.view.setSource(QUrl.fromLocalFile(str(QML)))
        self.assertEqual(self.view.status(), QQuickView.Status.Ready, [e.toString() for e in self.view.errors()])
        self.root = self.view.rootObject()
        self.view.show()
        self.view.requestActivate()
        pump(80)

    def put(self, pair):
        self.face.put(pair)
        pump()

    def items(self, name):
        return [i for i in walk(self.root) if i.objectName() == name]

    def one(self, name):
        found = self.items(name)
        self.assertEqual(len(found), 1, name)
        return found[0]

    def of_class(self, name):
        return [i for i in walk(self.root) if class_name(i) == name]

    def at(self, item):
        point = item.mapToScene(QPointF(0, 0))
        return point.x(), point.y(), item.width(), item.height()

    def colour(self, item, prop="color"):
        return hexa(QQmlProperty(item, prop).read())

    def acc(self, item):
        for child in item.children():
            if class_name(child).startswith("QQuickAccessibleAttached"):
                return child.property("name")
        return None

    def assertHidden(self):
        self.assertEqual((self.root.width(), self.root.height()), (0, 0))
        self.assertEqual(self.of_class("QQuickText"), [])

    def test_not_visible_means_zero_size_and_no_text(self):                     # acceptance 1, negative 2
        hidden = ({**SHOWN, "visible": False}, {**SHOWN, "visible": "true"}, {**SHOWN, "visible": 1},
                  {k: v for k, v in SHOWN.items() if k != "visible"}, {}, None, 0, 1, True, float("nan"),
                  "x", [], ["a"], {"a": 1})
        each(self, hidden, lambda pair: (self.put(pair), self.assertHidden()))
        self.put(dict(SHOWN))                                                    # back on: the card comes back
        self.assertEqual(self.root.width(), 360)
        self.assertEqual(len(self.of_class("QQuickText")), 5)                   # caption, code, left, note, Kapat

    def test_undefined_pair_code_loads_quietly(self):                            # negative 1
        self.load(Bare())
        self.assertHidden()

    def test_card_box(self):                                                     # acceptance 2
        card, column = self.one("pairCodeCard"), self.one("pairCodeColumn")
        self.assertEqual(card.width(), TK["space_24"] * 15)
        self.assertEqual(card.width(), 360)
        self.assertEqual((self.root.width(), self.root.height()), (card.width(), card.height()))
        self.assertEqual(self.colour(card), tk("color_surface1"))
        self.assertEqual(self.colour(card, "border.color"), tk("color_accent_line"))
        self.assertEqual(QQmlProperty(card, "border.width").read(), 1)
        self.assertEqual(card.property("radius"), TK["radius_panel"])
        self.assertEqual((column.x(), column.y()), (TK["space_20"], TK["space_20"]))
        self.assertEqual(column.width(), 360 - 2 * TK["space_20"])
        self.assertEqual(column.property("spacing"), TK["space_10"])
        self.assertAlmostEqual(card.height(), column.height() + 2 * TK["space_20"], delta=0.5)

    def test_lines_text_fonts_and_colours(self):                                 # acceptance 2
        mono = TK["type_family_mono"]
        cases = (("pairCodeCaption", "Eşleştirme kodu", "type_label", "color_text3", None),
                 ("pairCodeText", "482 913", "type_num", "color_text1", mono),
                 ("pairCodeLeft", "4:59 kaldı", "type_mono", "color_text2", mono),
                 ("pairCodeNote", SHOWN["note"], "type_meta", "color_text_soft", None))
        for name, text, kind, colour, family in cases:
            with self.subTest(name):
                item = self.one(name)
                font = item.property("font")
                self.assertEqual(item.property("text"), text)
                self.assertEqual(self.colour(item), tk(colour))
                self.assertIn(font.pixelSize(), (int(TK[kind + "_size"]), int(TK[kind + "_size"] + 0.5), -1))
                self.assertEqual(item.property("lineHeight"), TK[kind + "_line"])
                if kind + "_weight" in TK:
                    self.assertEqual(num(font.weight()), TK[kind + "_weight"])
                if family:
                    self.assertEqual(font.family(), family)
        ys = [self.at(self.one(name))[1] for name in LINES]
        self.assertEqual(ys, sorted(set(ys)))                                            # caption, code, left, note, Kapat

    def test_close_button(self):                                                 # acceptance 2-3, contract 4
        button, label = self.one("pairCodeClose"), self.one("pairCodeCloseLabel")
        x, y, w, h = self.at(button)
        self.assertEqual(h, TK["size_control_min"])
        self.assertGreaterEqual(w, 44)
        self.assertAlmostEqual(w, max(TK["size_control_min"], label.implicitWidth() + 2 * TK["space_14"]), delta=0.5)
        self.assertEqual(self.colour(button, "border.color"), tk("color_line2"))
        self.assertEqual(QQmlProperty(button, "border.width").read(), 1)
        self.assertEqual(QColor(QQmlProperty(button, "color").read()).alpha(), 0)       # no fill
        self.assertEqual((label.property("text"), self.acc(button)), ("Kapat", "Kapat"))
        self.assertEqual(len(self.of_class("QQuickMouseArea")), 1)                     # no copy button
        point = QPointF(x + w / 2, y + h / 2).toPoint()
        QTest.mouseMove(self.view, point)
        pump()
        self.assertEqual(self.colour(button), tk("color_surface2"))
        QTest.mouseClick(self.view, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, point)
        pump()
        self.assertEqual(self.face.hides, 1)
        button.forceActiveFocus()
        for kind in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease):
            QGuiApplication.sendEvent(self.view, QKeyEvent(kind, Qt.Key.Key_Space, Qt.KeyboardModifier.NoModifier, " "))
        pump()
        self.assertEqual(self.face.hides, 2)
        self.assertEqual(self.root.width(), 360)                                         # QML never hides it itself

    def test_accessible_names(self):                                             # acceptance 4
        self.assertEqual(self.acc(self.one("pairCodeCard")), "Eşleştirme kodu, 4:59 kaldı")
        self.assertEqual(self.acc(self.one("pairCodeText")), "482 913")
        others = [self.acc(i) or "" for i in walk(self.root) if i.objectName() != "pairCodeText"]
        self.assertFalse([n for n in others if "482" in n])

    def test_empty_or_missing_key_hides_its_line(self):                          # contract 18
        for key, name in (("codeText", "pairCodeText"), ("leftLabel", "pairCodeLeftRow"), ("note", "pairCodeNote")):
            missing = {k: v for k, v in SHOWN.items() if k != key}
            for pair in ({**SHOWN, key: ""}, missing, {**SHOWN, key: 7}, {**SHOWN, key: None}):
                with self.subTest(key=key, pair=repr(pair)[:60]):
                    self.put(pair)
                    shown = [n for n in LINES if self.one(n).isVisible()]
                    self.assertEqual(shown, [n for n in LINES if n != name])
        self.put({"visible": True})
        self.assertEqual([n for n in LINES if self.one(n).isVisible()], ["pairCodeCaption", "pairCodeClose"])

    def test_megabyte_note_wraps_inside_the_card(self):                          # negative 3
        self.put({**SHOWN, "note": BIG})
        pump(100)
        note, card = self.one("pairCodeNote"), self.one("pairCodeCard")
        self.assertGreater(note.property("lineCount"), 1)
        self.assertLessEqual(note.width(), card.width() - 2 * TK["space_20"] + 0.5)
        self.assertEqual((card.width(), self.root.width()), (360, 360))

    def test_hostile_text_is_drawn_as_is(self):
        texts = [t for t in HOSTILE_TEXT if not re.search("[\ud800-\udfff]", t)]

        def check(value):
            self.put({"visible": True, "codeText": value, "leftLabel": value, "note": value})
            for name, want in (("pairCodeText", value), ("pairCodeLeft", value + " kaldı"), ("pairCodeNote", value)):
                self.assertEqual(self.one(name).property("text").lstrip("﻿"), want.lstrip("﻿"))
            self.assertEqual(self.root.width(), 360)
        each(self, texts, check)


if __name__ == "__main__":
    unittest.main()
