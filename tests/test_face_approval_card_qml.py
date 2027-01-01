"""FACECARD1: the approval card of canvas frame 2 - it draws one `card` record and emits taps.

* Onayla / Reddet call face.cardTap(cardId, "approve" | "reject"), Dayanağı göster calls face.cardBasis(cardId).
* The buttons exist only when waiting && canDecide && lockNote is empty; the card decides nothing.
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

from PySide6.QtCore import QObject, QPointF, Property, Qt, QtMsgType, QUrl, Slot, qInstallMessageHandler  # noqa: E402
from PySide6.QtGui import QColor, QFont, QGuiApplication, QImage  # noqa: E402
from PySide6.QtQuick import QQuickView  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402

import jarvis.face.view  # noqa: E402, F401  registers the Theme singleton
from jarvis.face.tokens import as_qml_dict  # noqa: E402
from tests import qml_contract  # noqa: E402
from tests.adversarial import HOSTILE_TEXT, each  # noqa: E402
from tests.loose_wrappers import class_name  # noqa: E402

_APP = QGuiApplication.instance() or QGuiApplication([])

ROOT = Path(__file__).resolve().parents[1]
QML = ROOT / "jarvis" / "face" / "qml" / "ApprovalCard.qml"
TK = as_qml_dict()
W, H = 720, 560
CLICKABLE = ("cardApprove", "cardReject", "cardBasis")
PLAN = {"cardId": "c1", "title": "Klasörü temizle", "body": "Eski yedekler silinecek.", "classLabel": "Plan",
        "waiting": True, "leftLabel": "04:59", "canDecide": True, "lockNote": "", "basisAvailable": True,
        "resultLabel": ""}
SECURITY = dict(PLAN, cardId="c2", classLabel="Güvenlik", canDecide=False,
                lockNote="Bu onay yalnız Predator'dan verilebilir.", basisAvailable=False)
DECIDED = dict(PLAN, cardId="c3", waiting=False, canDecide=False, leftLabel="", resultLabel="Onaylandı · 12:04")
BIG = "xxxxxxx " * (1 << 17)                     # 1 MiB of words, in memory only


class Face(QObject):
    """The fake `face`: the locked tokens and the two slots, recorded."""

    def __init__(self) -> None:
        super().__init__()
        self.taps, self.bases = [], []

    tokens = Property("QVariantMap", lambda self: TK, constant=True)

    @Slot(str, str)
    def cardTap(self, card_id, choice):
        self.taps.append((card_id, choice))

    @Slot(str)
    def cardBasis(self, card_id):
        self.bases.append(card_id)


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


def walk(item):
    yield item
    for child in item.childItems():
        yield from walk(child)


def no_comments(text):
    return re.sub(r"//[^\n]*", "", text)


def code_only(text):                              # comments and string literals removed
    return re.sub(r'"(?:[^"\\\n]|\\.)*"', '""', no_comments(text))


class StaticContractTests(unittest.TestCase):
    """The QML contract read from the source (negative 6, the QML contract, acceptance 7 and 8)."""

    def setUp(self):
        self.text = QML.read_text(encoding="utf-8")

    def test_shared_contract_checker_is_clean(self):
        self.assertEqual(qml_contract.check(self.text, CLICKABLE), [])

    def test_imports_and_the_only_context_object(self):
        imports = {line.strip() for line in self.text.splitlines() if line.startswith("import")}
        self.assertEqual(imports, {"import QtQuick", "import QtQuick.Shapes"})
        self.assertEqual(set(re.findall(r"\b(\w+)\.(?:tokens|cardTap|cardBasis)\b", code_only(self.text))), {"face"})

    def test_no_network_file_or_escape_api(self):
        banned = (r"openUrlExternally|XMLHttpRequest|LocalStorage|FileDialog|WebSocket|Clipboard|clipboard|"
                  r"copy\(|paste\(|cut\(|Qt\.(?:include|createComponent|createQmlObject|resolvedUrl)|"
                  r"\bsource\s*:|\bfetch\s*\(|\bpython\b|\bimport\s+\w+\s+\d")
        self.assertIsNone(re.search(banned, no_comments(self.text)))

    def test_no_timer_hold_or_console(self):                          # negative 6
        code = no_comments(self.text)
        for pattern in (r"\bTimer\b", r"onPressAndHold", r"pressAndHold", r"console\."):
            self.assertIsNone(re.search(pattern, code), pattern)

    def test_tokens_only(self):
        self.assertIsNone(re.search(r"#[0-9A-Fa-f]{3,8}\b", no_comments(self.text)))
        for number, line in enumerate(code_only(self.text).splitlines(), start=1):
            bare = [n for n in re.findall(r"(?<![\w.])\d+(?:\.\d+)?(?!\w)", line) if float(n) not in (0, 1, 2)]
            self.assertEqual(bare, [], f"line {number}: {line.strip()}")

    def test_every_text_is_plain(self):
        code = code_only(self.text)
        texts = len(re.findall(r"\bText\s*\{", code))
        self.assertGreater(texts, 0)
        self.assertEqual(texts, len(re.findall(r"textFormat:\s*Text\.PlainText\b", code)))

    def test_accessible_names(self):                                  # acceptance 7
        code = no_comments(self.text)
        self.assertIn("Accessible.role: Accessible.Grouping", code)
        self.assertIn('Accessible.name: "Onay: " + title', code)
        self.assertIn('Accessible.name: "Onayla: " + root.title', code)
        self.assertIn('Accessible.name: "Reddet: " + root.title', code)
        self.assertIn('Accessible.name: "Dayanağı göster: " + root.title', code)
        self.assertEqual(code.count("Accessible.role: Accessible.Button"), 1)   # the one CardButton type

    def test_choices_and_stateless(self):                             # negative 3, acceptance 8
        code = no_comments(self.text)
        self.assertEqual(re.findall(r"face\.cardTap\(root\.cardId, \"(\w+)\"\)", code), ["approve", "reject"])
        self.assertEqual(re.findall(r"face\.cardBasis\(([^)]*)\)", code), ["root.cardId"])
        self.assertEqual(re.findall(r"^    property\s.*$", code, re.M), ["    property var card"])
        self.assertIsNone(re.search(r"(?<![=!<>])=(?![=>])", re.sub(r"[^\n]*:[^\n]*", "", code_only(self.text))))
        self.assertRegex(code, r"border\.width: 1\n\s*border\.color: edge\n")


def tk(key):
    return QColor(TK[key]).name().upper()


def weight(font):
    value = font.weight()
    return getattr(value, "value", value)


class ApprovalCardTests(unittest.TestCase):
    """The card against the fake `face`, offscreen; any QML warning or audited call fails the test."""

    def setUp(self):
        self.view = None
        _NOISE.clear()
        _SEEN.clear()
        _RECORD[0] = True
        self.addCleanup(qInstallMessageHandler, qInstallMessageHandler(_qt_message))

    def tearDown(self):
        _RECORD[0] = False
        self._close()
        self.assertEqual(_NOISE, [])
        self.assertEqual(_SEEN, [])

    def _close(self):
        if self.view is not None:
            self.view.close()
            self.view.deleteLater()
            self.view = None
            pump(10)

    def load(self, card=None, unset=False):
        self._close()
        self.face = Face()
        view = QQuickView()
        view.setResizeMode(QQuickView.ResizeMode.SizeRootObjectToView)
        view.resize(W, H)
        view.rootContext().setContextProperty("face", self.face)
        view.setSource(QUrl.fromLocalFile(str(QML)))
        self.assertEqual(view.status(), QQuickView.Status.Ready, [e.toString() for e in view.errors()])
        view.show()
        view.requestActivate()
        pump(80)
        self.view, self.root = view, view.rootObject()
        if not unset:
            self.show(card)

    def show(self, card):
        self.root.setProperty("card", card)
        pump()

    def items(self, name):
        return [item for item in walk(self.root) if item.objectName() == name]

    def one(self, name):
        found = self.items(name)
        self.assertEqual(len(found), 1, name)
        return found[0]

    def kids(self, item, kind):
        return [i for i in walk(item) if i is not item and class_name(i) == kind]

    def at(self, item):
        p = item.mapToScene(QPointF(0, 0))
        return p.x(), p.y(), item.width(), item.height()

    def color(self, item, prop="color"):
        return QColor(item.property(prop)).name().upper()

    def assertNear(self, a, b):
        self.assertAlmostEqual(a, b, delta=0.5)

    def assertTypeOf(self, item, kind, colour):
        self.assertEqual(item.property("font").pixelSize(), TK[f"type_{kind}_size"])
        self.assertEqual(item.property("lineHeight"), TK[f"type_{kind}_line"])
        self.assertEqual(self.color(item), tk(colour))

    def gap(self, upper, lower):                    # vertical space between two items
        return self.at(lower)[1] - (self.at(upper)[1] + upper.height())

    def click(self, item):
        x, y, w, h = self.at(item)
        QTest.mouseClick(self.view, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                         QPointF(x + w / 2, y + h / 2).toPoint())
        pump()

    def needs_you_pixels(self):
        img = self.view.grabWindow().convertToFormat(QImage.Format.Format_RGB32)
        raw, want = bytes(img.constBits())[:img.sizeInBytes()], QColor(TK["color_needs_you"])
        r, g, b = want.red(), want.green(), want.blue()
        return sum(1 for i in range(0, len(raw), 4)
                   if abs(raw[i + 2] - r) <= 8 and abs(raw[i + 1] - g) <= 8 and abs(raw[i] - b) <= 8)

    def assertNoDecision(self):
        for name in ("cardApprove", "cardReject", "cardBasis"):
            self.assertEqual(self.items(name), [], name)

    def test_frame(self):                                             # acceptance 1
        self.load(PLAN)
        col = self.one("cardColumn")
        self.assertEqual(self.root.property("radius"), TK["radius_16"])
        self.assertEqual((col.x(), col.y(), col.width()), (18, 16, W - 36))
        self.assertNear(self.root.property("implicitHeight"), col.height() + 16 + 12)   # 16 under the 36 px face
        for card in (PLAN, SECURITY, DECIDED, dict(PLAN, canDecide=False), dict(PLAN, waiting=False)):
            self.show(card)                                           # Astra .decision: dark in every state
            self.assertEqual(self.color(self.root), tk("color_panel"), card)
            self.assertEqual(self.color(self.root, "edge"), tk("color_border"), card)

    def test_shield_box_is_the_only_amber(self):                      # Astra .statusIcon
        self.load(PLAN)
        shield, title = self.one("cardShield"), self.one("cardTitle")
        self.assertTrue(shield.isVisible())
        self.assertEqual((shield.width(), shield.height()), (TK["size_tab"], TK["size_tab"]))
        self.assertEqual((shield.width(), shield.property("radius")), (36, TK["radius_11"]))
        self.assertEqual(self.color(shield), tk("color_warn_bg"))
        path, = (o for o in shield.findChildren(QObject) if "ShapePath" in class_name(o))
        self.assertEqual(self.color(path, "strokeColor"), tk("color_warning"))
        dot, = self.kids(shield, "QQuickRectangle")
        self.assertEqual((dot.width(), dot.height(), dot.property("radius")), (4, 4, 2))
        self.assertNear(self.at(title)[0] - self.at(shield)[0] - shield.width(), 12)
        self.assertNear(self.at(title)[1], self.at(shield)[1])
        self.show(DECIDED)
        self.assertFalse(self.one("cardShield").isVisible())

    def test_top_row(self):                                           # acceptance 2
        self.load(PLAN)
        wait, cls, left, title = (self.one(n) for n in ("cardWaiting", "cardClass", "cardLeft", "cardTitle"))
        self.assertEqual((wait.height(), wait.property("radius")), (TK["size_chip"], TK["radius_pill"]))
        self.assertEqual(self.color(wait), tk("color_needs_you_surface"))
        self.assertEqual(self.kids(wait, "QQuickRectangle"), [])      # the shield moved to cardShield
        text, = self.kids(wait, "QQuickText")
        self.assertEqual(text.property("text"), "Senden onay bekliyor")
        self.assertEqual(text.property("font").pixelSize(), int(TK["type_label_size"] + 0.5))  # int: 12.5 -> 13
        self.assertEqual((text.property("lineHeight"), self.color(text)), (TK["type_label_line"], tk("color_needs_you")))
        self.assertEqual(weight(text.property("font")), QFont.Weight.Medium.value)
        self.assertNear(self.at(text)[0] - self.at(wait)[0], 10)
        self.assertNear(self.at(wait)[0] + wait.width() - self.at(text)[0] - text.width(), 10)
        self.assertNear(self.at(cls)[0] - self.at(wait)[0] - wait.width(), 8)
        self.assertEqual(self.color(cls), tk("color_surface2"))
        self.assertEqual(self.color(self.kids(cls, "QQuickText")[0]), tk("color_text2"))
        self.assertEqual(left.property("text"), "04:59")              # the time stays, on the title row
        self.assertNotEqual(left.property("font").family(), TK["type_family_mono"])
        self.assertEqual(left.property("font").pixelSize(), TK["type_meta_size"])
        self.assertEqual(self.color(left), tk("color_secondary"))
        row = left.parentItem()
        self.assertNear(self.at(left)[1], self.at(title)[1])
        self.assertNear(self.at(left)[0] + left.width(), self.at(row)[0] + row.width())
        self.assertNear(self.at(row)[0] + row.width(), self.at(self.root)[0] + W - 18)

    def test_title_and_body(self):                                    # acceptance 3
        self.load(PLAN)
        top, title, body = (self.one(n) for n in ("cardTop", "cardTitle", "cardBody"))
        self.assertEqual((title.property("text"), body.property("text")), (PLAN["title"], PLAN["body"]))
        self.assertNear(self.gap(top, title), 12)
        self.assertNear(self.gap(title, body), 4)
        self.assertTypeOf(title, "topic_name", "color_text1")
        self.assertTypeOf(body, "command", "color_secondary")
        self.assertNotEqual(body.property("font").family(), TK["type_family_mono"])   # body font, not mono
        self.assertEqual(self.items("cardLockNote"), [])

    def test_lock_row_and_no_buttons(self):                           # acceptance 4, negative 2
        self.load(SECURITY)
        self.assertNoDecision()
        body, lock, glyph, note = (self.one(n) for n in ("cardBody", "cardLock", "cardLockGlyph", "cardLockNote"))
        self.assertNear(self.gap(body, lock), 10)
        self.assertEqual((glyph.width(), glyph.height()), (TK["size_glyph"], TK["size_glyph"]))
        path, = (o for o in glyph.findChildren(QObject) if "ShapePath" in class_name(o))
        self.assertEqual(self.color(path, "strokeColor"), tk("color_needs_you"))
        self.assertEqual(path.property("strokeWidth"), 1.5)
        self.assertEqual(QColor(path.property("fillColor")).alpha(), 0)
        self.assertNear(self.at(note)[0] - self.at(glyph)[0], TK["size_glyph"] + 8)
        self.assertEqual(note.property("text"), SECURITY["lockNote"])
        self.assertTypeOf(note, "cell", "color_needs_you")
        for card in (dict(PLAN, canDecide=False), dict(PLAN, lockNote="Kilitli."), dict(PLAN, waiting=False)):
            self.show(card)
            self.assertNoDecision()

    def test_buttons(self):                                           # acceptance 5
        self.load(PLAN)
        body, row = self.one("cardBody"), self.one("cardButtons")
        ok, no, basis = (self.one(n) for n in CLICKABLE)
        self.assertNear(self.gap(body, row), 12)                      # + 4 of the 44 px hit = 16 above the face
        for button, side in ((ok, 14), (no, 14), (basis, 8)):
            caption, = self.kids(button, "QQuickText")
            self.assertEqual(button.height(), 44)                     # the hit stays 44
            face, = (r for r in self.kids(button, "QQuickRectangle") if r.isVisible())
            self.assertEqual(face.height(), TK["size_tab"])           # the 36 px face inside it
            self.assertNear(self.at(face)[1] - self.at(button)[1], 4)
            self.assertNear(button.width() - caption.property("implicitWidth"), 2 * side)
        self.assertGreaterEqual(min(ok.width(), no.width(), basis.width(), basis.height()), 44)
        self.assertNear(self.at(no)[0] - self.at(ok)[0] - ok.width(), 8)
        self.assertNear(self.at(no)[0] + no.width(), self.at(row)[0] + row.width())
        self.assertNear(self.at(basis)[0], self.at(row)[0])           # details on the left
        self.assertNear(self.at(basis)[1], self.at(ok)[1])
        cap = {b.objectName(): self.kids(b, "QQuickText")[0] for b in (ok, no, basis)}
        self.assertEqual([cap[n].property("text") for n in CLICKABLE], ["Onayla", "Reddet", "Dayanağı göster"])
        self.assertEqual((self.color(ok), ok.property("radius")), (tk("color_action"), TK["radius_9"]))
        self.assertEqual(self.color(cap["cardApprove"]), tk("color_on_action"))
        self.assertEqual(weight(cap["cardApprove"].property("font")), QFont.Weight.DemiBold.value)
        self.assertEqual(self.color(cap["cardReject"]), tk("color_secondary"))
        self.assertEqual(self.color(cap["cardBasis"]), tk("color_secondary"))
        self.assertEqual(cap["cardBasis"].property("font").pixelSize(), TK["type_caption_size"])
        self.assertEqual(QColor(no.property("color")).alpha(), 0)
        x, y, w, h = self.at(no)
        QTest.mouseMove(self.view, QPointF(x + w / 2, y + h / 2).toPoint())
        pump()
        self.assertEqual(self.color(no), tk("color_hover"))
        self.show(dict(PLAN, basisAvailable=False))
        self.assertFalse(self.one("cardBasis").isVisible())

    def test_each_tap_emits_once_and_nothing_is_kept(self):           # acceptance 8, negative 3
        self.load(PLAN)
        self.click(self.one("cardApprove"))
        self.click(self.one("cardReject"))
        self.click(self.one("cardBasis"))
        self.assertEqual((self.face.taps, self.face.bases), ([("c1", "approve"), ("c1", "reject")], ["c1"]))
        self.one("cardReject").forceActiveFocus()
        QTest.keyClick(self.view, Qt.Key.Key_Return)
        pump()
        self.assertEqual(self.face.taps[2:], [("c1", "reject")])
        self.show(DECIDED)
        self.assertNoDecision()
        self.show(PLAN)                                               # the card keeps nothing
        self.click(self.one("cardApprove"))
        self.assertEqual(self.face.taps[3:], [("c1", "approve")])

    def test_decided(self):                                           # acceptance 6
        self.load(DECIDED)
        self.assertNoDecision()
        self.assertFalse(self.one("cardWaiting").isVisible())
        self.assertTrue(self.one("cardClass").isVisible())
        result = self.one("cardResult")
        self.assertTrue(result.isVisible())
        self.assertEqual(result.property("text"), DECIDED["resultLabel"])
        self.assertTypeOf(result, "meta", "color_text3")

    def test_odd_records_are_silent_and_decide_nothing(self):         # negative 1
        self.load(unset=True)
        self.assertNoDecision()
        for card in (PLAN, SECURITY, DECIDED, {}, None, 5, "x", [], {"cardId": 7, "waiting": "true", "canDecide": 1}):
            self.show(card)
            if card is not PLAN:
                self.assertNoDecision()
        for odd in (None, 0, 1, "true", [], {}):
            self.show({key: odd for key in PLAN})
            self.assertNoDecision()

    def test_hostile_text_is_plain(self):
        self.load(PLAN)
        keys = [k for k, v in PLAN.items() if isinstance(v, str)]

        def check(value):
            try:
                value.encode("utf-8")
            except UnicodeEncodeError:                                # a lone surrogate cannot reach QML
                return
            self.show({**PLAN, **{k: value for k in keys}})
            # the Python->QVariant string conversion drops a leading BOM before QML sees it
            self.assertEqual(self.one("cardTitle").property("text") if value else "", value.removeprefix("﻿"))
            if value:
                self.assertNoDecision()                               # a non-empty lockNote locks
        each(self, HOSTILE_TEXT, check)

    def test_huge_title_and_body_wrap_inside(self):                   # negative 4
        self.load(dict(PLAN, title=BIG, body=BIG))
        room = W - 36 - 36 - 12                                       # padding, shield box, gap
        for name, width in (("cardTitle", room - self.one("cardLeft").width() - 8), ("cardBody", room)):
            text = self.one(name)
            self.assertNear(text.width(), width)
            self.assertLessEqual(text.property("contentWidth"), text.width() + 0.5)
            self.assertGreater(text.property("lineCount"), 1)
        self.assertEqual(self.view.grabWindow().width(), W)

    def test_needs_you_colour_only_when_waiting_or_locked(self):      # negative 5
        self.load(PLAN)
        cases = ((PLAN, True), (SECURITY, True), (dict(DECIDED, lockNote="Kilitli."), True), (DECIDED, False),
                 (dict(PLAN, waiting=False, canDecide=False), False))
        for card, seen in cases:
            self.show(card)
            self.assertEqual(self.needs_you_pixels() > 0, seen, card)
