"""FACECILA10: approval cards and notices as the canvas (frame 2, FACEDESIGNQA1 F28-F30).

Acceptance 1: the chips are 500 12.5/16, Reddet is 500, Dayanağı göster is a ghost button (500, pad 0 14, hover
    surface2) and the notice button is a ghost button at 500 with hover:
    tests.test_face_cila10_qml.Cila10ViewTests.test_cila10_chips_are_label_type,
    tests.test_face_cila10_qml.Cila10ViewTests.test_cila10_button_weights_and_ghost_basis,
    tests.test_face_cila10_qml.Cila10ViewTests.test_cila10_notice_action_is_ghost and
    tests.test_face_notice_bar_qml.NoticeBarTests.test_error_look_and_button (its own module).
Acceptance 2: tests/test_talk_card.py is unchanged (git diff 41fc74c 28e093b -- tests/test_talk_card.py is empty) and
    passes in the focused set. The talk_card.name guard is
    tests.test_talk_card.SafetyTests.test_nothing_in_the_app_references_the_module; the text-binding tests are
    tests.test_talk_card.CreateTests.test_bad_content_refused, CreateTests.test_hostile_text_refused_or_bound_exactly,
    VerifyTests.test_any_change_fails_verify and VerifyTests.test_nfc_equivalent_text_verifies.
Negative 1: a 1 MiB card wraps and its buttons stay reachable:
    tests.test_face_cila10_qml.Cila10ViewTests.test_cila10_huge_card_buttons_reachable.
Negative 2: one click emits exactly one existing cardTap:
    tests.test_face_cila10_qml.Cila10ViewTests.test_cila10_one_click_one_tap.
"Yeniden dene" has no retry command on main (K8), so production never draws it (K41); only its look is set here.
"""

import unittest

from PySide6.QtCore import QPointF, Qt, QUrl, qInstallMessageHandler
from PySide6.QtGui import QColor, QFont
from PySide6.QtQuick import QQuickView
from PySide6.QtTest import QTest

import tests.test_face_approval_card_qml as card_mod
import tests.test_face_notice_bar_qml as notice_mod
from tests import qml_contract
from tests.loose_wrappers import class_name

TK = card_mod.TK
MEDIUM, DEMIBOLD = QFont.Weight.Medium.value, QFont.Weight.DemiBold.value


def find(root, name):
    return next(item for item in card_mod.walk(root) if item.objectName() == name)


def texts(item):
    return [kid for kid in card_mod.walk(item) if class_name(kid).startswith("QQuickText")]


def at(item):
    point = item.mapToScene(QPointF(0, 0))
    return point.x(), point.y(), item.width(), item.height()


class Cila10StaticTests(unittest.TestCase):
    def test_cila10_contract_holds(self):
        self.assertEqual(qml_contract.check(card_mod.QML.read_text(encoding="utf-8"), card_mod.CLICKABLE), [])
        self.assertEqual(qml_contract.check(notice_mod.QML.read_text(encoding="utf-8"), ("noticeAction",)), [])


class Cila10ViewTests(unittest.TestCase):
    def setUp(self):
        self.warnings = []
        for mod in (card_mod, notice_mod):
            mod._NOISE.clear()
            mod._SEEN.clear()
            mod._RECORD[0] = True
        self.addCleanup(qInstallMessageHandler, qInstallMessageHandler(card_mod._qt_message))

    def tearDown(self):
        for mod in (card_mod, notice_mod):
            mod._RECORD[0] = False
        self.view.close()
        self.view.deleteLater()
        card_mod.pump(10)
        self.assertEqual(self.warnings + card_mod._NOISE + notice_mod._NOISE, [])
        self.assertEqual(card_mod._SEEN + notice_mod._SEEN, [])

    def show(self, qml, face, value, prop):
        self.face, view = face, QQuickView()
        view.setResizeMode(QQuickView.ResizeMode.SizeRootObjectToView)
        view.resize(card_mod.W, card_mod.H)
        view.engine().warnings.connect(lambda found: self.warnings.extend(w.toString() for w in found))
        view.rootContext().setContextProperty("face", face)
        view.setSource(QUrl.fromLocalFile(str(qml)))
        self.assertEqual(view.status(), QQuickView.Status.Ready)
        view.show()
        view.requestActivate()
        card_mod.pump(80)
        self.view, self.root = view, view.rootObject()
        self.root.setProperty(prop, value)
        card_mod.pump()

    def card(self, card):
        self.show(card_mod.QML, card_mod.Face(), card, "card")

    def hover(self, item):
        x, y, w, h = at(item)
        QTest.mouseMove(self.view, QPointF(x + w / 2, y + h / 2).toPoint())
        card_mod.pump()

    def click(self, item):
        x, y, w, h = at(item)
        QTest.mouseClick(self.view, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                         QPointF(x + w / 2, y + h / 2).toPoint())
        card_mod.pump()

    def test_cila10_chips_are_label_type(self):           # canvas .chip: 500 12.5px/16px
        self.card(card_mod.PLAN)
        for name in ("cardWaiting", "cardClass"):
            label, = texts(find(self.root, name))
            font = label.property("font")
            self.assertEqual(font.pixelSize(), int(TK["type_label_size"] + 0.5), name)  # pixelSize is an int
            self.assertEqual(label.property("lineHeight"), TK["type_label_line"], name)
            self.assertEqual(card_mod.weight(font), MEDIUM, name)

    def test_cila10_button_weights_and_ghost_basis(self):  # .pb 600, .gb 500; basis pad 0 14, ghost with hover
        self.card(card_mod.PLAN)
        approve, reject, basis = (find(self.root, name) for name in card_mod.CLICKABLE)
        for button, want in ((approve, DEMIBOLD), (reject, MEDIUM), (basis, MEDIUM)):
            caption, = texts(button)
            self.assertEqual(card_mod.weight(caption.property("font")), want, button.objectName())
        caption, = texts(basis)
        self.assertAlmostEqual(basis.width() - caption.property("implicitWidth"), 2 * TK["space_8"], places=3)
        self.assertEqual(QColor(basis.property("color")).alpha(), 0)
        self.hover(basis)
        self.assertEqual(QColor(basis.property("color")).name().upper(), card_mod.tk("color_surface2"))
        self.assertEqual(QColor(basis.property("color")).alpha(), 255)

    def test_cila10_notice_action_is_ghost(self):         # error .gb: 500, transparent, hover surface2
        self.show(notice_mod.QML, notice_mod.Face(), notice_mod.ERROR, "notice")
        action = find(self.root, "noticeAction")
        label = find(self.root, "noticeActionLabel")
        self.assertEqual(card_mod.weight(label.property("font")), MEDIUM)
        self.assertEqual(QColor(action.property("color")).alpha(), 0)
        self.hover(action)
        self.assertEqual(notice_mod.hexa(action.property("color")), notice_mod.tk("color_surface2"))
        self.click(action)
        self.assertEqual(self.face.actions, [notice_mod.ERROR["actionId"]])

    def test_cila10_one_click_one_tap(self):              # negative 2
        self.card(card_mod.PLAN)
        self.click(find(self.root, "cardApprove"))
        self.assertEqual((self.face.taps, self.face.bases), ([("c1", "approve")], []))
        self.click(find(self.root, "cardBasis"))
        self.assertEqual((self.face.taps, self.face.bases), ([("c1", "approve")], ["c1"]))

    def test_cila10_huge_card_buttons_reachable(self):    # negative 1: 1 MiB body wraps, buttons stay in the card
        self.card(dict(card_mod.PLAN, body=card_mod.BIG))
        body = find(self.root, "cardBody")
        self.assertLessEqual(body.property("contentWidth"), body.width() + 1)
        body_bottom = body.mapToItem(self.root, QPointF(0, 0)).y() + body.height()
        for name in card_mod.CLICKABLE:
            button = find(self.root, name)
            self.assertTrue(button.isVisible(), name)
            self.assertGreaterEqual(min(button.width(), button.height()), TK["size_control_min"], name)
            corner = button.mapToItem(self.root, QPointF(0, 0))
            self.assertGreaterEqual(corner.x(), 0, name)
            self.assertLessEqual(corner.x() + button.width(), self.root.width(), name)
            self.assertGreaterEqual(corner.y(), body_bottom, name)
            self.assertLessEqual(corner.y() + button.height(), self.root.property("implicitHeight"), name)
        approve = find(self.root, "cardApprove")
        approve.forceActiveFocus()
        QTest.keyClick(self.view, Qt.Key.Key_Space)
        card_mod.pump()
        self.assertEqual((self.face.taps, self.face.bases), ([("c1", "approve")], []))


if __name__ == "__main__":
    unittest.main()
