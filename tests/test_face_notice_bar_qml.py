"""FACENOTICE1: the one-line notice bar of canvas frame 2 - info, error (with "Yeniden dene") and secret.

* It only draws `notice` and calls face.noticeAction(actionId); a missing key reads as empty.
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

from PySide6.QtCore import QEvent, QObject, QPointF, Property, Qt, QtMsgType, QUrl, Slot, qInstallMessageHandler  # noqa: E402
from PySide6.QtGui import QAccessible, QColor, QGuiApplication, QKeyEvent  # noqa: E402
from PySide6.QtQml import QQmlProperty  # noqa: E402
from PySide6.QtQuick import QQuickView  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402

import jarvis.face.view  # noqa: E402, F401  registers the Theme singleton
from jarvis.face.tokens import as_qml_dict  # noqa: E402
from tests import qml_contract  # noqa: E402
from tests.adversarial import HOSTILE_TEXT, each  # noqa: E402
from tests.loose_wrappers import class_name  # noqa: E402

_APP = QGuiApplication.instance() or QGuiApplication([])

ROOT = Path(__file__).resolve().parents[1]
QML = ROOT / "jarvis" / "face" / "qml" / "NoticeBar.qml"
TK = as_qml_dict()
W = 720
INFO = {"kind": "info", "strong": "Bağlantı yok.", "text": "Yeniden bağlanıyor."}  # one line in offscreen metrics
ERROR = {"kind": "error", "strong": "Yanıt alınamadı.", "text": "Zaman aşımı.",
         "actionLabel": "Yeniden dene", "actionId": "retry:42"}
SECRET = {"kind": "secret", "strong": "Gizli.", "text": "Telefondaki kopya", "mono": "•••• 4821",
          "tail": "gizlendi."}
SAMPLES = (INFO, ERROR, SECRET)
DANGER = ("color_danger_surface", "color_danger_line", "color_danger_text", "color_danger_strong", "color_error")
BIG = "xxxxxxx " * (1 << 17)                     # 1 MiB of words (an unbroken 1 MiB run costs Qt ~60 s a Text)
PATHS = ("M9 2.5l7 12.5H2z", "M9 7.5v3.5M9 13.2v.1",
         "M2 9s2.6-4.5 7-4.5S16 9 16 9s-2.6 4.5-7 4.5S2 9 2 9z", "M3 15L15 3")


def hexa(value):                                  # a token string or a QColor, as #AARRGGBB
    return QColor(value).name(QColor.NameFormat.HexArgb).upper()


def tk(key):
    return hexa(TK[key])


class Face(QObject):
    """The fake `face`: the locked tokens and the noticeAction slot, recorded."""

    def __init__(self) -> None:
        super().__init__()
        self.actions = []

    tokens = Property("QVariantMap", lambda self: TK, constant=True)

    @Slot(str)
    def noticeAction(self, action_id):
        self.actions.append(action_id)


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
    """The QML contract read from the source (negative 5)."""

    def setUp(self):
        self.text = QML.read_text(encoding="utf-8")

    def test_shared_contract_checker_is_clean(self):
        self.assertEqual(qml_contract.check(self.text, ("noticeAction",)), [])

    def test_imports_and_no_outside_world(self):
        imports = {line.strip() for line in self.text.splitlines() if line.strip().startswith("import ")}
        self.assertEqual(imports, {"import QtQuick", "import QtQuick.Shapes"})
        banned = re.compile(r"openUrlExternally|XMLHttpRequest|LocalStorage|FileDialog|WebSocket|Clipboard|"
                            r"clipboard|\bQt\.(?:include|createComponent|createQmlObject|resolvedUrl)\b|"
                            r"\bsource\s*:|\bfetch\s*\(")
        self.assertIsNone(banned.search(code_only(self.text)))
        contexts = set(re.findall(r"\b([a-z]\w*)\.(?:tokens|noticeAction)\b", code_only(self.text)))
        self.assertEqual(contexts, {"face"})

    def test_no_timer_hold_log_or_motion(self):
        code = code_only(self.text)
        for banned in (r"\bTimer\b", r"onPressAndHold", r"console\.", r"\bBehavior\b", r"Animation\b"):
            self.assertIsNone(re.search(banned, code), banned)

    def test_colours_and_sizes_come_from_tokens(self):
        text = no_comments(self.text)
        self.assertIsNone(re.search(r"#[0-9A-Fa-f]{3,8}\b", text))
        self.assertIsNone(re.search(r"\bQt\.(?:rgba|hsla|hsva|lighter|darker|tint|color)\b", text))
        self.assertIsNone(re.search(r'\bcolor\s*:\s*"', text))
        strokes = 0
        for number, line in enumerate(code_only(self.text).splitlines(), start=1):
            if re.fullmatch(r"\s*strokeWidth: 1\.5\s*", line):
                strokes += 1                                          # the spec's glyph stroke, glyph shapes only
                continue
            numbers = set(re.findall(r"(?<![\w.])\d+(?:\.\d+)?(?!\w)", line))     # literals, not space_14
            self.assertEqual(numbers - {"0", "1", "2"}, set(), f"line {number}: {line}")
        self.assertEqual(strokes, 2)                                  # the info ring and the error/secret glyph

    def test_text_is_plain(self):
        code = code_only(self.text)
        self.assertEqual(len(re.findall(r"\bText\s*\{", code)), len(re.findall(r"textFormat:\s*Text\.PlainText\b", code)))
        self.assertIsNone(re.search(r"\b(?:TextEdit|TextArea|TextInput|RichText|StyledText|MarkdownText)\b", code))

    def test_glyph_paths_are_the_specs(self):                    # acceptance 3 and 4
        for path in PATHS:
            self.assertEqual(self.text.count(f'"{path}"'), 1, path)


class NoticeBarTests(unittest.TestCase):
    """The bar against a fake `face`, offscreen; a QML warning or an outside call fails."""

    def setUp(self):
        self.warnings, self.view, self.face = [], None, None
        _NOISE.clear()
        _SEEN.clear()
        _RECORD[0] = True
        self.addCleanup(qInstallMessageHandler, qInstallMessageHandler(_qt_message))
        self.load()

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

    def load(self):
        self.face = Face()
        self.view = QQuickView()
        self.view.engine().warnings.connect(lambda found: self.warnings.extend(w.toString() for w in found))
        self.view.rootContext().setContextProperty("face", self.face)
        self.view.setSource(QUrl.fromLocalFile(str(QML)))
        self.assertEqual(self.view.status(), QQuickView.Status.Ready, [e.toString() for e in self.view.errors()])
        self.root = self.view.rootObject()
        self.root.setProperty("width", W)             # the height follows implicitHeight
        self.view.show()
        self.view.requestActivate()
        pump(80)

    def set(self, notice):
        self.root.setProperty("notice", notice)
        pump()

    def items(self, name):
        return [i for i in walk(self.root) if i.objectName() == name]

    def one(self, name):
        found = self.items(name)
        self.assertEqual(len(found), 1, name)
        return found[0]

    def path(self, name):
        found = self.root.findChild(QObject, name)
        self.assertIsNotNone(found, name)
        return found

    def at(self, item):
        p = item.mapToScene(QPointF(0, 0))
        return p.x(), p.y(), item.width(), item.height()

    def colour(self, item, prop="color"):
        return hexa(QQmlProperty(item, prop).read())

    def acc(self, item):                          # the item's Accessible attached object
        for child in item.children():
            if class_name(child).startswith("QQuickAccessibleAttached"):
                return child
        self.fail(f"no Accessible on {item.objectName()}")

    def assertNear(self, a, b):
        self.assertAlmostEqual(a, b, delta=0.5)

    def assertWords(self, name, kind, colour):
        item = self.one(name)
        self.assertTrue(item.isVisible(), name)
        self.assertEqual(self.one("noticeWords"), item.parentItem(), name)              # one wrapping Flow
        size = item.property("font").pixelSize()
        self.assertIn(size, (TK[f"type_{kind}_size"], -1), name)
        self.assertNear(item.property("lineHeight"), TK[f"type_{kind}_line"])
        self.assertEqual(self.colour(item), tk(colour), name)
        return item

    def assertBox(self, height, pad_left, pad_right, fill, line):
        self.assertNear(self.root.height(), height)
        self.assertNear(self.root.property("radius"), TK["radius_button"])
        self.assertNear(QQmlProperty(self.root, "border.width").read(), 1)
        self.assertEqual(self.colour(self.root), tk(fill))
        self.assertEqual(self.colour(self.root, "border.color"), tk(line))
        row = self.one("noticeRow")
        self.assertNear(row.property("spacing"), TK["space_10"])
        self.assertNear(row.x(), pad_left)
        self.assertNear(row.width(), W - pad_left - pad_right)

    def strong_is_bold(self):
        self.assertEqual(num(self.one("noticeStrong").property("font").weight()), 600)

    # acceptance 1, 2

    def test_info_look(self):
        self.set(INFO)
        self.assertBox(TK["size_control_min"] + TK["space_4"], TK["space_14"], TK["space_14"],
                       "color_surface1", "color_line2")
        self.assertNear(TK["size_control_min"] + TK["space_4"], 48)
        self.assertEqual(self.root.property("padTop"), TK["space_10"])
        self.assertWords("noticeStrong", "table", "color_text1")
        self.assertWords("noticeText", "table", "color_text_soft")
        self.strong_is_bold()
        lead = self.one("noticeLead")
        self.assertNear(lead.width(), TK["space_8"])
        self.assertNear(lead.height(), TK["space_8"])
        self.assertTrue(self.one("noticeMark").isVisible())
        self.assertFalse(self.one("noticeGlyph").isVisible())
        ring = self.path("noticeMarkPath")
        self.assertEqual(hexa(ring.property("strokeColor")), tk("color_text3"))
        self.assertNear(ring.property("strokeWidth"), 1.5)
        self.assertEqual(hexa(ring.property("fillColor")), self.colour(self.root))     # no fill of its own
        self.assertEqual(self.items("noticeAction"), [])

    # acceptance 3

    def test_error_look_and_button(self):
        self.set(ERROR)
        self.assertBox(TK["size_control_min"] + TK["space_12"], TK["space_14"], TK["space_6"],
                       "color_danger_surface", "color_danger_line")
        self.assertNear(TK["size_control_min"] + TK["space_12"], 56)
        self.assertEqual(self.root.property("padTop"), TK["space_6"])
        self.assertWords("noticeStrong", "table", "color_danger_strong")
        self.assertWords("noticeText", "table", "color_danger_text")
        self.strong_is_bold()
        self.assertTrue(self.one("noticeGlyph").isVisible())
        self.assertFalse(self.one("noticeMark").isVisible())
        self.assertNear(self.one("noticeLead").width(), TK["size_glyph"])
        glyph = self.path("noticeGlyphPath")
        self.assertEqual(hexa(glyph.property("strokeColor")), tk("color_error"))
        self.assertNear(glyph.property("strokeWidth"), 1.5)
        button, label = self.one("noticeAction"), self.one("noticeActionLabel")
        x, y, w, h = self.at(button)
        self.assertNear(h, TK["size_control_min"])
        self.assertGreaterEqual(w, max(TK["size_control_min"], label.implicitWidth() + 2 * TK["space_14"]) - 0.5)
        self.assertNear(x + w, W - TK["space_6"])                                       # at the right
        self.assertNear(y, TK["space_6"])
        self.assertNear(button.property("radius"), TK["radius_button"])
        self.assertNear(QQmlProperty(button, "border.width").read(), 1)
        self.assertEqual(self.colour(button, "border.color"), tk("color_danger_line"))
        self.assertEqual(self.colour(label), tk("color_danger_strong"))
        self.assertEqual(num(label.property("font").weight()), 500)                    # FACECILA10 canvas .gb: 500
        self.assertEqual(QQmlProperty(button, "color").read().alpha(), 0)              # ghost: no fill at rest
        self.assertEqual(label.property("text"), "Yeniden dene")
        self.assertIn(label.property("font").pixelSize(), (TK["type_control_size"], -1))
        self.assertEqual(self.acc(button).property("name"), "Yeniden dene")
        QTest.mouseClick(self.view, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                         QPointF(x + w / 2, y + h / 2).toPoint())
        pump()
        self.assertEqual(self.face.actions, ["retry:42"])
        button.forceActiveFocus()
        for kind in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease):
            QGuiApplication.sendEvent(self.view, QKeyEvent(kind, Qt.Key.Key_Space, Qt.KeyboardModifier.NoModifier, " "))
        pump()
        self.assertEqual(self.face.actions, ["retry:42", "retry:42"])
        QTest.mouseMove(self.view, QPointF(x + w / 2, y + h / 2).toPoint())             # hover after the cold click and Space
        pump()
        self.assertEqual(self.colour(button), tk("color_surface2"))                     # hover surface2

    # acceptance 4

    def test_secret_look(self):
        self.set(SECRET)
        self.assertBox(TK["size_control_min"] + TK["space_4"], TK["space_14"], TK["space_14"],
                       "color_surface1", "color_line2")
        self.assertWords("noticeStrong", "table", "color_text1")
        self.assertWords("noticeText", "table", "color_text_soft")
        mono = self.assertWords("noticeMono", "mono", "color_text1")
        tail = self.assertWords("noticeTail", "table", "color_text_soft")
        self.assertEqual(mono.property("font").family(), TK["type_family_mono"])
        text = self.one("noticeText")
        self.assertGreater(mono.x(), text.x())                                           # text, mono, tail in order
        self.assertGreater(tail.x(), mono.x())
        self.assertTrue(self.one("noticeGlyph").isVisible())
        self.assertFalse(self.one("noticeMark").isVisible())
        glyph = self.path("noticeGlyphPath")
        self.assertEqual(hexa(glyph.property("strokeColor")), tk("color_text2"))
        self.assertNear(glyph.property("strokeWidth"), 1.5)

    # acceptance 5

    def test_info_and_secret_never_show_a_button(self):
        for notice in (INFO, SECRET, {"kind": "x"}):
            self.set(dict(notice, actionLabel="Yeniden dene", actionId="retry:1"))
            self.assertEqual(self.items("noticeAction"), [], notice)

    # acceptance 6

    def test_accessible_name_and_role(self):
        alert, static = num(QAccessible.Role.AlertMessage), num(QAccessible.Role.StaticText)
        for notice, name, role in ((INFO, "Bağlantı yok. Yeniden bağlanıyor.", static),
                                   (ERROR, "Yanıt alınamadı. Zaman aşımı.", alert),
                                   (SECRET, "Gizli. Telefondaki kopya •••• 4821 gizlendi.", static)):
            self.set(notice)
            self.assertEqual(self.acc(self.root).property("name"), name)
            self.assertEqual(num(self.acc(self.root).property("role")), role)

    # acceptance 1 (unknown kind), negative 1

    def test_unknown_kind_draws_as_info(self):
        self.set({"kind": "x", "strong": "A", "text": "b", "mono": "c", "tail": "d"})
        self.assertBox(TK["size_control_min"] + TK["space_4"], TK["space_14"], TK["space_14"],
                       "color_surface1", "color_line2")
        self.assertTrue(self.one("noticeMark").isVisible())
        self.assertFalse(self.one("noticeMono").isVisible())                           # mono/tail are secret only

    def test_undefined_and_missing_keys_are_empty(self):
        self.assertNear(self.root.height(), 48)                                         # notice undefined at load
        for notice in ({}, None, "x", 5, [], {"kind": "error"}, {"kind": "secret"}):
            self.set(notice)
            for name in ("noticeStrong", "noticeText", "noticeMono", "noticeTail"):
                self.assertFalse(self.one(name).isVisible(), (notice, name))
            self.assertEqual(self.acc(self.root).property("name"), "")
            self.assertEqual(self.items("noticeAction"), [])
        odd = (None, 0, 1, True, float("nan"), [], ["a"], {"a": 1})
        each(self, odd, lambda v: self.set({k: v for k in ("kind", "strong", "text", "mono", "tail", "actionLabel",
                                                           "actionId")}))

    def test_samples_load_without_warnings(self):
        for notice in SAMPLES:
            self.set(notice)
        texts = [t for t in HOSTILE_TEXT if not re.search("[\ud800-\udfff]", t)]   # lone surrogates cannot cross into Qt

        def check(value):
            self.set(dict(SECRET, strong=value, text=value, mono=value, tail=value))
            self.assertEqual(self.one("noticeText").property("text"), value.lstrip("﻿"))   # Qt drops a leading BOM

        each(self, texts, check)

    # negative 2

    def test_error_without_label_has_no_button(self):
        for label in ("", None, 5):
            self.set(dict(ERROR, actionLabel=label))
            self.assertEqual(self.items("noticeAction"), [], label)
        self.set({k: v for k, v in ERROR.items() if k != "actionLabel"})
        self.assertEqual(self.items("noticeAction"), [])

    # negative 3

    def test_megabyte_text_wraps_and_the_button_stays(self):
        self.set(dict(ERROR, text=BIG))
        pump(100)
        words, text = self.one("noticeWords"), self.one("noticeText")
        self.assertGreater(text.property("lineCount"), 1)
        self.assertLessEqual(text.width(), words.width() + 0.5)
        self.assertNear(self.root.height(), self.one("noticeRow").height() + 2 * TK["space_6"])
        x, _, w, h = self.at(self.one("noticeAction"))
        self.assertGreaterEqual(w, TK["size_control_min"])
        self.assertNear(h, TK["size_control_min"])
        self.assertNear(x + w, W - TK["space_6"])
        for item in walk(self.root):
            if item.isVisible():
                ix, _, iw, _ = self.at(item)
                self.assertGreaterEqual(ix, -0.5, item.objectName())
                self.assertLessEqual(ix + iw, W + 0.5, item.objectName())

    def test_megabyte_label_keeps_the_button_inside(self):
        self.set(dict(ERROR, actionLabel=BIG))
        x, _, w, _ = self.at(self.one("noticeAction"))
        self.assertGreaterEqual(w, TK["size_control_min"])
        self.assertLessEqual(x + w, W - TK["space_6"] + 0.5)
        self.assertGreater(self.one("noticeWords").width(), 0)

    # negative 4

    def test_danger_colours_only_for_error(self):
        danger = {tk(k) for k in DANGER}
        for notice in SAMPLES + ({"kind": "x"}, {}):
            self.set(dict(notice, actionLabel="Yeniden dene"))
            seen = set()
            for item in walk(self.root):
                if not item.isVisible():
                    continue
                for prop in ("color", "border.color"):
                    value = QQmlProperty(item, prop).read()
                    if isinstance(value, QColor):
                        seen.add(hexa(value))
            for name in ("noticeMarkPath", "noticeGlyphPath"):
                shape = self.path(name)
                if shape.parent().isVisible():
                    seen |= {hexa(shape.property("strokeColor")), hexa(shape.property("fillColor"))}
            if notice.get("kind") == "error":
                self.assertTrue(danger <= seen, danger - seen)
            else:
                self.assertEqual(seen & danger, set(), notice)


if __name__ == "__main__":
    unittest.main()
