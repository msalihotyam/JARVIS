"""FACEPAIRSCREEN1: the "Bu bilgisayarı eşleştir" screen - four fields and a button drawn from face.pair.

* Every edit goes to face.pairEdit and the model's value is what stays on screen.
* The button and Enter call face.pairSubmit only when face.pair.canSubmit is true.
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

from PySide6.QtCore import QEvent, QObject, QPointF, Property, Qt, QtMsgType, QUrl, Signal, Slot, qInstallMessageHandler  # noqa: E402
from PySide6.QtGui import QGuiApplication, QKeyEvent, QWindow  # noqa: E402
from PySide6.QtQuick import QQuickView  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402

import jarvis.face.view  # noqa: E402,F401  registers the Theme singleton of Arrive.qml
from jarvis.face.tokens import as_qml_dict  # noqa: E402
from tests import qml_contract  # noqa: E402
from tests.adversarial import HOSTILE_TEXT, each  # noqa: E402

_APP = QGuiApplication.instance() or QGuiApplication([])

ROOT = Path(__file__).resolve().parents[1]
QML = ROOT / "jarvis" / "face" / "qml" / "PairScreen.qml"
TK = as_qml_dict()
W, H = 900, 760
FIELDS = (("address", "pairAddress", "Predator adresi", "100.x.y.z"), ("port", "pairPort", "Port", ""),
          ("code", "pairCode", "Kod", "1234 5678"), ("name", "pairName", "Bu bilgisayarın adı", "Nitro"))
INPUTS = tuple(f[1] for f in FIELDS)
START = {"address": "", "port": "48117", "code": "", "name": "", "status": "idle", "message": "",
         "errors": {}, "canSubmit": False}
READY = dict(START, address="100.64.0.7", code="1234 5678", name="Nitro", canSubmit=True)
ERRORS = dict(START, status="failed", errors={"address": "Adres boş olamaz", "port": "Port 1-65535 olmalı",
                                               "code": "Kod 8 haneli", "name": "Ad boş olamaz"})
BIG = "xxxxxxx " * (1 << 17)                     # 1 MiB of words (an unbroken 1 MiB run costs Qt ~60 s a Text)


class Face(QObject):
    """The fake `face`: the locked tokens, a face.pair value and the three slots, recorded."""

    pairChanged = Signal()

    def __init__(self, pair, echo=True) -> None:
        super().__init__()
        self._pair, self.echo = pair, echo
        self.edits, self.submits, self.resets = [], [], []

    tokens = Property("QVariantMap", lambda self: TK, constant=True)
    pair = Property("QVariant", lambda self: self._pair, notify=pairChanged)

    def set(self, pair):
        self._pair = pair
        self.pairChanged.emit()

    @Slot(str, str)
    def pairEdit(self, field, text):
        self.edits.append((field, text))
        if self.echo:
            self.set(dict(self._pair, **{field: text}))

    @Slot()
    def pairSubmit(self):
        self.submits.append(True)

    @Slot()
    def pairReset(self):
        self.resets.append(True)


class Bare(QObject):
    """A `face` with no pair property at all: face.pair is undefined."""

    tokens = Property("QVariantMap", lambda self: TK, constant=True)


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
        self.assertEqual(qml_contract.check(self.text, INPUTS + ("pairSubmit",)), [])

    def test_imports_and_no_outside_world(self):
        imports = {line.strip() for line in self.text.splitlines() if line.strip().startswith("import ")}
        self.assertEqual(imports, {"import QtQuick"})
        banned = re.compile(r"openUrlExternally|XMLHttpRequest|LocalStorage|FileDialog|WebSocket|Clipboard|"
                            r"clipboard|\bcopy\s*\(|\bpaste\s*\(|\bcut\s*\(|"
                            r"\bQt\.(?:include|createComponent|createQmlObject|resolvedUrl)\b|\bsource\s*:|\bfetch\s*\(")
        self.assertIsNone(banned.search(code_only(self.text)))
        contexts = set(re.findall(r"\b([a-z]\w*)\.(?:tokens|pair|pairEdit|pairSubmit|pairReset)\b", code_only(self.text)))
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
        for number, line in enumerate(code_only(self.text).splitlines(), start=1):
            if "440 per ÖN specs-30b" in self.text.splitlines()[number - 1]:
                continue                                              # the one documented width: space_20 * 22
            numbers = set(re.findall(r"(?<![\w.])\d+(?:\.\d+)?(?!\w)", line))     # literals, not space_14
            self.assertEqual(numbers - {"0", "1", "2"}, set(), f"line {number}: {line}")

    def test_text_is_plain_and_inputs_are_text_inputs(self):
        code = code_only(self.text)
        self.assertEqual(len(re.findall(r"\bText\s*\{", code)), len(re.findall(r"textFormat:\s*Text\.PlainText\b", code)))
        self.assertIsNone(re.search(r"\b(?:TextEdit|TextArea|RichText|StyledText|MarkdownText)\b", code))
        self.assertEqual(len(re.findall(r"\bTextInput\s*\{", code)), 1)    # one Field component, four uses
        self.assertEqual(len(re.findall(r"^\s*Field\s*\{", code, re.M)), 4)

    def test_accessible_names_come_from_captions(self):          # acceptance 7, read from the source
        code = no_comments(self.text)
        self.assertIn("Accessible.name: field.caption\n", code)                     # each input: its caption
        self.assertIn('Accessible.name: field.caption + ": " + field.error', code)   # an error names its field
        self.assertIn('Accessible.name: "Eşleştir"', code)


class PairScreenTests(unittest.TestCase):
    """The screen against a fake `face`, offscreen; a QML warning or an outside call fails."""

    def setUp(self):
        self.warnings, self.view, self.face = [], None, None
        _NOISE.clear()
        _SEEN.clear()
        _RECORD[0] = True
        self.addCleanup(qInstallMessageHandler, qInstallMessageHandler(_qt_message))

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

    def load(self, pair=None, bare=False, echo=True):
        self._close()
        self.face = Bare() if bare else Face(dict(START) if pair is None else pair, echo)
        self.view = QQuickView()
        self.view.engine().warnings.connect(lambda found: self.warnings.extend(w.toString() for w in found))
        self.view.rootContext().setContextProperty("face", self.face)
        self.view.setResizeMode(QQuickView.ResizeMode.SizeRootObjectToView)
        self.view.resize(W, H)
        self.view.setSource(QUrl.fromLocalFile(str(QML)))
        self.assertEqual(self.view.status(), QQuickView.Status.Ready, [e.toString() for e in self.view.errors()])
        self.view.show()
        self.view.requestActivate()
        pump(80)
        self.root = self.view.rootObject()

    def set(self, pair):
        self.face.set(pair)
        pump()

    def items(self, name):
        return [i for i in walk(self.root) if i.objectName() == name]

    def one(self, name):
        found = self.items(name)
        self.assertEqual(len(found), 1, name)
        return found[0]

    def at(self, item):
        p = item.mapToScene(QPointF(0, 0))
        return p.x(), p.y(), item.width(), item.height()

    def color(self, item, prop="color"):
        return item.property(prop).name().upper()

    def font(self, item):
        return item.property("font")

    def assertNear(self, a, b):
        self.assertAlmostEqual(a, b, delta=0.5)

    def assertTypeOf(self, item, kind, colour):
        size, f = TK[f"type_{kind}_size"], self.font(item)
        self.assertIn(f.pixelSize(), (size, -1) if float(size).is_integer() else (int(size), int(size) + 1, -1))
        self.assertNear(item.property("lineHeight"), TK[f"type_{kind}_line"])
        self.assertEqual(self.color(item), colour)

    def focus(self, name):
        self.one(name).forceActiveFocus()
        pump()
        self.assertEqual(self.view.activeFocusItem().objectName(), name)

    def click(self, name):
        x, y, w, h = self.at(self.one(name))
        QTest.mouseClick(self.view, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                         QPointF(x + w / 2, y + h / 2).toPoint())
        pump()

    def type(self, text):                         # one key press per character, delivered to the focused item
        for ch in text:
            key = Qt.Key.Key_Space if ch == " " else Qt.Key(ord(ch.upper()))
            for kind in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease):
                QGuiApplication.sendEvent(self.view, QKeyEvent(kind, key, Qt.KeyboardModifier.NoModifier, ch))
            pump(5)
        pump()

    def edge(self, key):                          # the box's border colour (QQuickPen does not cross into Python)
        return self.one("pairBox_" + key).property("edge").name().upper()

    def visible(self, name):
        return self.one(name).isVisible()

    def test_column_title_and_intro(self):                         # acceptance 1
        self.load()
        col, title, intro = self.one("pairColumn"), self.one("pairTitle"), self.one("pairIntro")
        x, _, w, _ = self.at(col)
        self.assertEqual((w, x), (440, (W - 440) / 2))
        self.assertEqual(col.property("spacing"), TK["space_16"])
        self.assertEqual(title.property("text"), "Bu bilgisayarı eşleştir")
        self.assertTypeOf(title, "pane_title", TK["color_text1"])
        self.assertEqual(intro.property("text"), "Predator'da tepsi simgesine sağ tıkla, “Ayarlar”ı aç, "
                                                 "“Kod göster”e bas ve çıkan 8 haneli kodu buraya yaz.")
        self.assertTypeOf(intro, "cell", TK["color_text_soft"])
        self.assertGreater(intro.property("lineCount"), 1)          # it wraps inside 440
        self.assertLessEqual(intro.property("contentWidth"), 440)
        self.assertLess(self.at(title)[1], self.at(intro)[1])
        self.assertEqual(num(self.font(title).weight()), TK["type_pane_title_weight"])

    def test_four_fields_in_order(self):                            # acceptance 2
        self.load(dict(START, port=""))
        tops = []
        for key, name, caption, hint in FIELDS:
            cap, box, edit = self.one("pairCaption_" + key), self.one("pairBox_" + key), self.one(name)
            self.assertEqual(cap.property("text"), caption)
            self.assertTypeOf(cap, "label", TK["color_text3"])
            cx, cy, _, ch = self.at(cap)
            bx, by, bw, bh = self.at(box)
            self.assertNear(by - (cy + ch), TK["space_6"])
            self.assertEqual((bh, bw), (TK["size_control_min"], 440))
            self.assertEqual(self.color(box), TK["color_surface1"])
            self.assertEqual(box.property("radius"), TK["radius_control"])
            self.assertEqual(self.edge(key), TK["color_line2"])
            self.assertEqual(self.at(edit)[0] - bx, TK["space_14"])
            self.assertEqual(self.at(edit)[2], bw - 2 * TK["space_14"])
            self.assertEqual(self.font(edit).pixelSize(), TK["type_turn_size"])
            self.assertEqual(self.color(edit), TK["color_text1"])
            family = TK["type_family_mono"] if key == "code" else TK["type_family_sans"]
            self.assertEqual(self.font(edit).family(), family)
            hints = [t for t in box.childItems() if t is not edit]
            self.assertEqual(len(hints), 1)
            self.assertEqual((hints[0].property("text"), hints[0].isVisible()), (hint, hint != ""))
            self.assertEqual(self.color(hints[0]), TK["color_text3"])
            self.assertFalse(self.visible("pairError_" + key))
            tops.append(cy)
        self.assertEqual(tops, sorted(tops))
        self.assertRegex(QML.read_text(encoding="utf-8"), r"border\.width: 1\n\s*border\.color: edge\n")

    def test_border_follows_focus_and_error(self):                  # acceptance 2
        self.load()
        box = self.one("pairBox_address")
        border = lambda: self.edge("address")  # noqa: E731
        self.assertEqual(border(), TK["color_line2"])
        self.focus("pairAddress")
        self.assertEqual(border(), TK["color_accent_line"])
        self.set(dict(START, errors={"address": "Adres boş olamaz"}))
        self.assertEqual(border(), TK["color_danger_line"])
        error = self.one("pairError_address")
        self.assertTrue(error.isVisible())
        self.assertEqual(error.property("text"), "Adres boş olamaz")
        self.assertTypeOf(error, "meta", TK["color_danger_text"])
        self.assertNear(self.at(error)[1] - sum(self.at(box)[1::2]), TK["space_4"])

    def test_model_value_stays_on_screen(self):                     # acceptance 3
        self.load(READY, echo=False)
        self.assertEqual([self.one(n).property("text") for n in INPUTS], ["100.64.0.7", "48117", "1234 5678", "Nitro"])
        self.focus("pairName")
        self.type("x")
        self.assertEqual(self.face.edits, [("name", "Nitrox")])
        self.assertEqual(self.one("pairName").property("text"), "Nitro")      # the model did not take it
        self.set(dict(READY, code="", status="failed", message="Kod geçersiz"))
        self.assertEqual(self.one("pairCode").property("text"), "")

    def test_typing_code_sends_each_edit(self):                     # negative 3
        self.load()
        self.focus("pairCode")
        self.type("1234 5678")
        typed = "1234 5678"
        self.assertEqual(self.face.edits, [("code", typed[:i]) for i in range(1, len(typed) + 1)])
        self.assertEqual(self.one("pairCode").property("text"), typed)

    def test_button_enabled(self):                                  # acceptance 4
        self.load(READY)
        button, label, area = self.one("pairSubmit"), self.one("pairSubmitLabel"), self.one("pairSubmitArea")
        self.assertEqual(self.at(button)[2:], (440, TK["size_control_min"]))
        self.assertEqual(button.property("radius"), TK["radius_button"])
        self.assertEqual(self.color(button), TK["color_accent"])
        self.assertEqual((label.property("text"), self.color(label)), ("Eşleştir", TK["color_accent_ink"]))
        self.assertEqual(num(self.font(label).weight()), 600)
        self.assertEqual(num(area.property("cursorShape")), num(Qt.CursorShape.PointingHandCursor))
        self.click("pairSubmit")
        self.assertEqual(len(self.face.submits), 1)

    def test_button_disabled_click_and_enter_do_nothing(self):      # acceptance 4, negative 2
        self.load(dict(READY, canSubmit=False))
        label, area = self.one("pairSubmitLabel"), self.one("pairSubmitArea")
        self.assertEqual(self.color(self.one("pairSubmit")), TK["color_surface2"])
        self.assertEqual(self.color(label), TK["color_disabled_glyph"])
        self.assertNotEqual(num(area.property("cursorShape")), num(Qt.CursorShape.PointingHandCursor))
        self.click("pairSubmit")
        for name in INPUTS + ("pairSubmit",):
            self.focus(name)
            QTest.keyClick(self.view, Qt.Key.Key_Return)
            QTest.keyClick(self.view, Qt.Key.Key_Enter)
        pump()
        self.assertEqual(self.face.submits, [])

    def test_enter_submits_when_allowed(self):                       # acceptance 5
        self.load(READY)
        self.focus("pairCode")
        QTest.keyClick(self.view, Qt.Key.Key_Return)
        pump()
        self.assertEqual(len(self.face.submits), 1)

    def test_tab_order(self):                                        # acceptance 5
        self.load(READY)
        self.focus("pairAddress")
        seen = ["pairAddress"]
        for _ in range(4):
            QTest.keyClick(self.view, Qt.Key.Key_Tab)
            pump()
            seen.append(self.view.activeFocusItem().objectName())
        self.assertEqual(seen, list(INPUTS) + ["pairSubmit"])

    def test_sending_label_and_read_only_inputs(self):              # acceptance 4
        self.load(dict(READY, status="sending", canSubmit=False))
        self.assertEqual(self.one("pairSubmitLabel").property("text"), "Eşleştiriliyor…")
        self.assertEqual([self.one(n).property("readOnly") for n in INPUTS], [True] * 4)
        self.focus("pairName")
        self.type("y")
        self.assertEqual((self.face.edits, self.one("pairName").property("text")), ([], "Nitro"))
        self.set(dict(READY, status="failed"))
        self.assertEqual([self.one(n).property("readOnly") for n in INPUTS], [False] * 4)
        self.assertEqual(self.one("pairSubmitLabel").property("text"), "Eşleştir")

    def test_status_line(self):                                     # acceptance 6
        self.load()
        status = self.one("pairStatus")
        self.assertFalse(status.isVisible())
        cases = (("idle", "Bağlanıyor", TK["color_text_soft"]), ("sending", "Gönderiliyor", TK["color_text_soft"]),
                 ("failed", "Kod geçersiz", TK["color_danger_text"]), ("done", "Eşleşti", TK["color_ok"]))
        for state, message, colour in cases:
            self.set(dict(READY, status=state, message=message))
            self.assertTrue(status.isVisible())
            self.assertEqual(status.property("text"), message)
            self.assertTypeOf(status, "cell", colour)
            if state != "done":                                         # done hides the fields
                self.assertGreater(self.at(status)[1], self.at(self.one("pairBox_name"))[1])
        self.set(dict(READY, status="failed", message=""))
        self.assertFalse(status.isVisible())

    def test_done_leaves_only_title_and_message(self):              # acceptance 6
        self.load(dict(READY, status="done", message="Eşleşti: Nitro"))
        for name in ("pairTitle", "pairStatus"):
            self.assertTrue(self.visible(name), name)
        for name in INPUTS + ("pairIntro", "pairSubmit"):
            self.assertFalse(self.visible(name), name)
        self.assertLess(self.at(self.one("pairTitle"))[1], self.at(self.one("pairStatus"))[1])

    def test_hidden_form_is_never_sent(self):
        """PK5QML1: once paired the form is gone, and so is its hold on the keyboard and on the model."""
        for name in INPUTS + ("pairSubmit",):
            with self.subTest(focus=name):
                self.load(dict(READY))
                self.focus(name)
                self.set(dict(READY, status="done", message="Eşleşti"))
                self.assertFalse(self.visible(name))
                held = self.view.activeFocusItem()
                self.assertNotEqual(held.objectName() if held is not None else "", name)
                self.type("7")
                for key in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
                    QTest.keyClick(self.view, key)
                pump()
                self.assertEqual((self.face.submits, self.face.edits), ([], []))
                self.root.metaObject().invokeMethod(self.root, "submit")     # whoever asks: a hidden form sends nothing
                self.assertEqual(self.face.submits, [])
        self.load(dict(READY))
        before = self.view.activeFocusItem()                                 # not in the form: nothing is moved
        self.set(dict(READY, status="done"))
        self.assertEqual(self.view.activeFocusItem(), before)
        self.assertNotEqual(before, self.root)
        self.load(dict(READY))
        self.root.metaObject().invokeMethod(self.root, "submit")             # the shown form still does
        self.assertEqual(len(self.face.submits), 1)
        self.root.setVisible(False)
        self.root.metaObject().invokeMethod(self.root, "submit")
        self.assertEqual(len(self.face.submits), 1)

    def assertFormLetGo(self, name):
        held = self.view.activeFocusItem()
        self.assertNotEqual(held.objectName() if held is not None else "", name)
        self.assertFalse(self.one(name).property("focus"))
        self.type("7")
        for key in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            QTest.keyClick(self.view, key)
        pump()
        self.assertEqual((self.face.submits, self.face.edits), ([], []))

    def test_a_form_hidden_without_done_lets_go(self):
        """CDX-PK5QML1 F1: a late success leaves the status at "failed"; the window only hides the screen."""
        for name in INPUTS + ("pairSubmit",):
            with self.subTest(focus=name):
                self.load(dict(READY, status="failed", message="Zaman aşımı"))
                self.focus(name)
                self.root.setVisible(False)
                pump()
                self.assertFormLetGo(name)

    def test_a_form_that_goes_in_an_inactive_window_lets_go(self):
        """CDX-PK5QML1 F2: Qt names no focus item while another window is active, but the field gets the keyboard back."""
        def paired():
            self.set(dict(READY, status="done", message="Eşleşti"))

        def hidden():
            self.root.setVisible(False)
        for name in INPUTS + ("pairSubmit",):
            for go in (paired, hidden, None):
                with self.subTest(focus=name, go=go.__name__ if go else "stays"):
                    self.load(dict(READY))
                    self.focus(name)
                    other = QWindow()
                    self.addCleanup(other.deleteLater)
                    other.show()
                    other.requestActivate()
                    pump()
                    self.assertIsNone(self.view.activeFocusItem())
                    if go:
                        go()
                    self.view.requestActivate()
                    pump()
                    self.assertTrue(self.view.isActive())
                    if go:
                        self.assertFormLetGo(name)
                    else:                                                    # a form still shown keeps its place
                        self.assertEqual(self.view.activeFocusItem().objectName(), name)

    def test_errors_name_their_field(self):                         # acceptance 7 (runtime part)
        self.load(ERRORS)
        for key, name, caption, _ in FIELDS:
            error = self.one("pairError_" + key)
            self.assertTrue(error.isVisible(), key)
            self.assertEqual(error.property("text"), ERRORS["errors"][key])
            self.assertEqual(self.edge(key), TK["color_danger_line"])

    def test_no_warning_in_any_state(self):                         # negative 1
        states = (START, ERRORS, dict(READY, status="sending", message="Gönderiliyor"),
                  dict(READY, status="failed", code="", message="Kod geçersiz"),
                  dict(READY, status="done", message="Eşleşti"))
        for pair in states:
            self.load(pair)
            self.assertEqual(self.warnings + _NOISE, [], pair)
        self.load(bare=True)
        self.assertEqual([self.one(n).property("text") for n in INPUTS], [""] * 4)
        self.assertFalse(self.visible("pairStatus"))
        self.assertEqual(self.color(self.one("pairSubmit")), TK["color_surface2"])
        self.click("pairSubmit")
        self.focus("pairCode")
        QTest.keyClick(self.view, Qt.Key.Key_Return)
        pump()
        self.assertEqual(self.warnings + _NOISE, [])

    def test_missing_keys_count_as_empty(self):                     # QML CONTRACT 17
        self.load({})
        self.assertEqual([self.one(n).property("text") for n in INPUTS], [""] * 4)
        self.assertFalse(self.visible("pairStatus"))
        self.click("pairSubmit")
        self.assertEqual(self.face.submits, [])

    def test_megabyte_message_and_errors_wrap_inside_the_column(self):  # negative 4
        self.load(dict(ERRORS, message=BIG, errors={k: BIG for k, *_ in FIELDS}))
        x, _, w, _ = self.at(self.one("pairColumn"))
        self.assertEqual(w, 440)
        for name in ("pairStatus",) + tuple("pairError_" + k for k, *_ in FIELDS):
            text = self.one(name)
            tx, _, tw, _ = self.at(text)
            self.assertTrue(text.isVisible(), name)
            self.assertLessEqual(tx + tw, x + w + 0.5, name)
            self.assertLessEqual(text.property("contentWidth"), w + 0.5, name)
            self.assertGreater(text.property("lineCount"), 1, name)

    def test_hostile_values(self):
        self.load()
        texts = [t for t in HOSTILE_TEXT if not re.search("[\ud800-\udfff]", t)]   # lone surrogates cannot cross into Qt

        def check(value):
            self.set(dict(START, address=value, code=value, message=value, errors={"code": value}))
            shown = self.one("pairCode").property("text")             # TextInput drops a BOM, caps at 32767
            self.assertIsInstance(shown, str)
            self.assertLessEqual(len(shown), 32767)
            if len(value) <= 32767 and not value.startswith("﻿"):
                self.assertEqual(shown, value)
            self.assertIn(self.one("pairStatus").property("text"), (value, value.lstrip("﻿")))  # Qt drops a BOM
            self.assertEqual(self.face.submits, [])

        each(self, texts, check)
        odd = (None, 0, 1, True, -0.0, float("nan"), float("inf"), [], ["a"], {"a": 1}, "sending ")
        each(self, odd, lambda v: self.set({"address": v, "status": v, "message": v, "errors": v, "canSubmit": v}))
        self.set({"canSubmit": "true", "errors": ["x"]})
        self.click("pairSubmit")
        self.assertEqual(self.face.submits, [])
        self.assertEqual(self.warnings + _NOISE, [])
