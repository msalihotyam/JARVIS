"""FACEATTCHIP1: the attachment chip (draft and row variants) and the composer's attach menu.

Offscreen; every case asserts zero QML warnings. The composer cases reuse the FACEBAR1 rig
(tests.test_face_composer_qml); the row cases host AttachChip alone against the same FakeFace.
"""
from __future__ import annotations

import json
import re
import unittest

import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, QPointF, Qt, QUrl
from PySide6.QtQml import QQmlComponent, QQmlEngine, QQmlProperty
from PySide6.QtTest import QTest

from tests import qml_contract
from tests import test_face_composer_qml as base
from tests.helpers import CHECK_FLOOR_MS, wait_until

QML = base.QML
CHIPS = [{"attachmentId": f"a{i}", "name": f"ek{i}.png", "size": "12 KB", "kind": "image",
          "origin": "pc", "phone": ""} for i in range(4)]
LONG = "x" * 300


def walk(root):
    yield root
    for child in root.childItems():
        yield from walk(child)


def named(root, name: str) -> list:
    return [it for it in walk(root) if it.objectName() == name]


def press(win, it) -> None:
    pt = it.mapToScene(QPointF(it.width() / 2, it.height() / 2))
    QTest.mouseClick(win, Qt.LeftButton, Qt.NoModifier, pt.toPoint())   # delivered synchronously
    QCoreApplication.processEvents()                                     # anything the handler posted


def right_edge(it, chip) -> float:
    return it.mapToItem(chip, QPointF(it.width(), 0)).x()


class ComposerAttach(base.Rig):
    """Acceptance 2 and 4 (EK F20): the draft chips above the input and the attach menu."""

    def test_attach_disabled_when_not_available_or_busy(self) -> None:
        for values in ({"attachAvailable": False}, {"attachAvailable": True, "shotBusy": True}):
            with self.subTest(values=values):
                self.open_bar("full", **values)
                btn = self.item("attachButton")
                self.assertEqual((btn.isVisible(), btn.isEnabled()), (True, False))
                self.click("attachButton")
                self.assertFalse(self.item("attachMenu").isVisible())
                self.assertEqual(self.face.calls, [])
                self.close_all()

    def test_menu_has_two_items_and_picks_a_screenshot_once(self) -> None:
        self.open_bar("full")
        self.click("attachButton")
        menu = self.item("attachMenu")
        self.assertTrue(menu.isVisible())
        self.assertEqual(menu.width(), 252)
        self.assertEqual(QQmlProperty.read(menu, "border.color").name(), base.colour("line_menu"))
        shot = self.item("attachShot")
        self.assertGreaterEqual(shot.height(), 44)
        self.assertEqual(named(menu, "attachShot"), [shot])
        self.click("attachShot")
        self.assertEqual(self.face.calls, [("attachScreenshot",)])
        self.assertFalse(menu.isVisible())
        self.assertEqual(named(menu, "attachFile"), [self.item("attachFile")])   # FILEATT1: hidden without a reader
        self.assertFalse(self.item("attachFile").isVisible())

    def test_open_menu_shows_dosya_ekle_only_with_a_reader(self) -> None:
        # FILEATT1FIX (CDX F4): checked while the menu is open, not after it closes
        pad = 2 * base.make_tokens()["space_6"]
        for available in (True, False):
            with self.subTest(available=available):
                self.open_bar("full", fileAttachAvailable=available)
                self.click("attachButton")
                menu, shot, file = self.item("attachMenu"), self.item("attachShot"), self.item("attachFile")
                self.assertTrue(menu.isVisible())
                self.assertEqual(file.isVisible(), available)
                self.assertEqual(menu.height(), shot.height() + (file.height() if available else 0) + pad)
                self.close_all()

    def test_dosya_ekle_asks_the_window_once_and_closes_the_menu(self) -> None:
        self.open_bar("full", fileAttachAvailable=True)
        asked = []
        self.item("composer").attachRequested.connect(lambda: asked.append(1))
        self.click("attachButton")
        self.assertGreaterEqual(self.item("attachFile").height(), 44)
        self.click("attachFile")
        self.assertEqual(asked, [1])
        self.assertFalse(self.item("attachMenu").isVisible())
        self.assertEqual(self.face.calls, [])

    def test_mini_variant_has_no_attach(self) -> None:
        self.open_bar("mini")
        self.assertFalse(self.item("attachButton").isVisible())

    def test_draft_chips_only_in_full(self) -> None:
        for key in ("window", "mini"):
            with self.subTest(key=key):
                self.open_bar(key, draftChips=CHIPS)
                self.assertFalse(self.item("draftChips").isVisible())
                self.close_all()
        self.open_bar("full", draftChips=CHIPS)
        flow = self.item("draftChips")
        self.assertTrue(flow.isVisible())
        self.assertEqual(len(named(flow, "attachChip")), 4)

    def test_remove_detaches_that_id_only(self) -> None:
        self.open_bar("full", draftChips=CHIPS)
        chip = [c for c in named(self.item("draftChips"), "attachChip") if c.property("itemId") == "a2"]
        self.assertEqual(len(chip), 1)
        remove = named(chip[0], "chipRemove")[0]
        self.assertGreaterEqual(min(remove.width(), remove.height()), 44)
        press(self.win, remove)
        self.assertEqual(self.face.calls, [("detach", "a2")])

    def test_no_or_undefined_draft_chips(self) -> None:
        for chips in ([], None):
            with self.subTest(chips=chips):
                self.open_bar("full", draftChips=chips)
                self.assertFalse(self.item("draftChips").isVisible())
                self.close_all()

    def test_long_draft_name_keeps_the_cross_inside(self) -> None:
        self.open_bar("full", draftChips=[dict(CHIPS[0], name=LONG)])
        chip = named(self.item("draftChips"), "attachChip")[0]
        self.assertLessEqual(named(chip, "chipName")[0].width(), 240)
        self.assertLessEqual(right_edge(named(chip, "chipRemoveGlyph")[0], chip), chip.width() + 0.5)


HOST = """import QtQuick
Window {
    width: 800; height: 120; visible: true
    AttachChip { x: 2; y: 2; item: (%(item)s); draft: %(draft)s }
}
"""


class ChipRow(unittest.TestCase):
    """Acceptance 3: the row variant and its phone button, one chip per host."""

    def setUp(self) -> None:
        base._MESSAGES.clear()
        self.opened: list = []

    def tearDown(self) -> None:
        for win, engine, _face in self.opened:
            win.close()
            for obj in (win, engine):                                    # window first, then its engine
                obj.deleteLater()
                QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)   # the deleteLater, now
                self.assertFalse(shiboken6.isValid(obj), "not deleted")
        self.assertEqual(base._MESSAGES, [], "QML warnings")

    def open(self, item: dict, draft: bool = False, face: bool = True, **values):
        engine = QQmlEngine()
        engine.warnings.connect(lambda ws: base._MESSAGES.extend(w.toString() for w in ws))
        self.face = base.FakeFace(**values) if face else None
        if face:
            engine.rootContext().setContextProperty("face", self.face)
        comp = QQmlComponent(engine, engine)
        comp.setData((HOST % {"item": json.dumps(item), "draft": "true" if draft else "false"}).encode(),
                     QUrl.fromLocalFile(str(QML / "AttachChipHost.qml")))
        win = comp.create()
        self.assertIsNotNone(win, comp.errorString())
        self.opened.append((win, engine, self.face))                     # tearDown cleans up before any wait
        self.assertTrue(QTest.qWaitForWindowExposed(win), "host window not exposed")
        frames: list = []
        win.frameSwapped.connect(lambda: frames.append(1))
        win.update()                                                     # the first frame may be gone already
        self.assertTrue(wait_until(lambda: frames, CHECK_FLOOR_MS), "no frame rendered")   # polished + laid out
        self.win = win
        return named(win.contentItem(), "attachChip")[0]

    def phone_button(self, chip):
        return named(chip, "chipPhone")[0], named(chip, "chipPhoneText")[0]

    def test_each_phone_state(self) -> None:
        plan = {"": ("Telefona gönder", "accent", [("sendToPhone", "a1")]),
                "sending": ("Gönderiliyor…", "text3", []),
                "sent": ("Telefonda", "ok", []),
                "failed": ("Tekrar gönder", "danger_text", [("sendToPhone", "a1")])}
        for phone, (label, colour, calls) in plan.items():
            with self.subTest(phone=phone):
                chip = self.open(dict(CHIPS[1], phone=phone), phoneReady=True)
                btn, text = self.phone_button(chip)
                self.assertTrue(btn.isVisible())
                self.assertEqual(text.property("text"), label)
                self.assertEqual(text.property("color").name(), base.colour(colour))
                self.assertGreaterEqual(min(btn.width(), btn.height()), 44)
                press(self.win, btn)
                self.assertEqual(self.face.calls, calls)

    def test_no_phone_button(self) -> None:
        cases = [({}, {"phoneReady": False}, False), ({"origin": "phone"}, {"phoneReady": True}, False),
                 ({"phone": "queued"}, {"phoneReady": True}, False), ({}, {"phoneReady": True}, True)]
        for extra, values, draft in cases:
            with self.subTest(extra=extra, values=values, draft=draft):
                chip = self.open(dict(CHIPS[1], **extra), draft=draft, **values)
                btn, _ = self.phone_button(chip)
                self.assertFalse(btn.isVisible())
                press(self.win, chip)
                self.assertEqual(self.face.calls, [])

    def test_long_name_keeps_the_button_inside(self) -> None:
        chip = self.open(dict(CHIPS[1], name=LONG), phoneReady=True)
        self.assertLessEqual(named(chip, "chipName")[0].width(), 240)
        _, text = self.phone_button(chip)
        self.assertLessEqual(right_edge(text, chip), chip.width() + 0.5)

    def test_face_undefined(self) -> None:
        chip = self.open(CHIPS[1], face=False)
        self.assertFalse(self.phone_button(chip)[0].isVisible())


class Static(unittest.TestCase):
    """QML contract 1-6 and the static negatives for the new and changed files."""

    def test_contract(self) -> None:
        text = (QML / "AttachChip.qml").read_text(encoding="utf-8")
        self.assertEqual(qml_contract.check_file(QML / "AttachChip.qml"), [])
        self.assertEqual(qml_contract.check(text, ("chipRemove", "chipPhone")), [])

    def test_bans(self) -> None:
        for name in ("AttachChip.qml", "Composer.qml", "SalihTurn.qml"):
            with self.subTest(name=name):
                view = base._view(name)
                self.assertIsNone(re.search(r"\bTimer\b|onPressAndHold|console\.log|[Cc]lipboard|FileDialog", view))
                (self.assertIn if name == "Composer.qml" else self.assertNotIn)(   # FILEATT1
                    "Dosya ekle", base._view(name, keep_strings=True))

    def test_names_and_wiring(self) -> None:
        chip = base._view("AttachChip.qml", keep_strings=True)
        for s in ('"Eki kaldır"', "face.detach(", "face.sendToPhone(", "Text.ElideMiddle", "size_attach_name_max"):
            self.assertIn(s, chip)
        composer = base._view("Composer.qml", keep_strings=True)
        for s in ('"Ekran görüntüsü"', "face.attachScreenshot()", "face.attachAvailable", "face.shotBusy",
                  "size_attach_menu_w", "color_line_menu", 'objectName: "attachButton"',
                  "bar.attachRequested()", "attachFile", "face.fileAttachAvailable"):
            self.assertIn(s, composer)
        self.assertNotRegex(composer, r"draftChips\.length\s*[<>]=?\s*\d")
        self.assertIn("AttachChip", base._view("SalihTurn.qml"))
        self.assertIn("color_disabled_glyph", base._view("IconButton.qml", keep_strings=True))


if __name__ == "__main__":
    unittest.main()
