"""FACECILA6: the 72 px desktop ring drawn as canvas frame 3 (Halka): disc, frame and shadow.

* Every state at 72 sits on the canvas disc (color_base, 1 px color_line2 frame) over a two-layer shadow.
* The disc and its shadow stay inside the 72 x 72 ring window; the hit area keeps the whole ring.
* An unknown state draws idle with zero QML warnings; StatusRing.qml passes tests/qml_contract.py.
"""
from __future__ import annotations

import os
import re
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_CONTROLS_STYLE", "Basic")

from PySide6.QtCore import QPointF, QtMsgType, QUrl, qInstallMessageHandler  # noqa: E402
from PySide6.QtQml import QQmlApplicationEngine, QQmlProperty  # noqa: E402
from PySide6.QtQuick import QQuickItem  # noqa: E402

from jarvis.face.geometry import RING as SIDE  # noqa: E402
from tests import qml_contract  # noqa: E402
from tests.test_face_ring_qml import COLORS, MOODS, QML_DIR, RING_QML, TOKENS, FakeFace, pump  # noqa: E402

HARNESS = f"""
import QtQuick
Window {{
    width: {SIDE}; height: {SIDE}; visible: true
    color: "transparent"
    StatusRing {{ objectName: "ring"; size: {SIDE} }}
}}
""".encode()
WARNINGS: list[str] = []


def _log(mode, _context, message) -> None:
    # same filter as test_face_ring_qml: QML warnings count, a missing system font directory does not
    if mode != QtMsgType.QtDebugMsg and re.search(r"\.qml|QML|Binding loop|Polish loop|Layout", message):
        WARNINGS.append(message)


def name(color) -> str:
    return color.name().lower()


class ContractTests(unittest.TestCase):
    def test_status_ring_passes_the_qml_contract(self) -> None:
        self.assertEqual([], qml_contract.check_file(RING_QML))

    def test_ring_window_keeps_its_hit_area_and_right_click_menu(self) -> None:
        text = (QML_DIR / "RingWindow.qml").read_text(encoding="utf-8")
        for needle in (
            'objectName: "ringArea"',
            "acceptedButtons: Qt.LeftButton | Qt.RightButton",
            'objectName: "ringMenu"',
            'objectName: "quitItem"',
        ):
            self.assertIn(needle, text)


class DeskRingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        WARNINGS.clear()
        cls.previous = qInstallMessageHandler(_log)
        cls.face = FakeFace()
        cls.engine = QQmlApplicationEngine()
        cls.engine.rootContext().setContextProperty("face", cls.face)
        cls.engine.loadData(HARNESS, QUrl.fromLocalFile(str(QML_DIR / "Cila6Harness.qml")))
        cls.win = cls.engine.rootObjects()[0]  # keep the window referenced or PySide frees it
        cls.ring = cls.win.findChild(QQuickItem, "ring")
        pump(60)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.win.close()
        cls.engine.deleteLater()
        pump(10)
        qInstallMessageHandler(cls.previous)

    def setUp(self) -> None:
        self.set(state="idle", count=0, level=0)

    def set(self, ms: int = 30, **values) -> None:
        for key, value in values.items():
            self.ring.setProperty(key, value)
        pump(ms)

    def parts(self, key: str) -> list:
        return self.ring.findChildren(QQuickItem, key)

    @staticmethod
    def scene_box(item) -> tuple:
        corner = item.mapToScene(QPointF(0, 0))
        return corner.x(), corner.y(), corner.x() + item.width(), corner.y() + item.height()

    def shown(self) -> set:
        return {item.objectName() for item in self.ring.findChildren(QQuickItem) if item.objectName() and item.isVisible()}

    def test_every_state_sits_on_the_canvas_disc_frame_and_shadow(self) -> None:
        self.assertIs(True, self.ring.property("desk"))
        base, line2 = COLORS["base"].lower(), COLORS["line2"].lower()
        for mood in MOODS:
            self.set(state=mood)
            (disc,) = self.parts("disc")
            self.assertTrue(disc.isVisible(), mood)
            self.assertEqual(
                (base, 1.0, line2),
                (
                    name(disc.property("color")),
                    QQmlProperty(disc, "border.width").read(),
                    name(QQmlProperty(disc, "border.color").read()),
                ),
                mood,
            )
            shadows = self.parts("discShadow")
            self.assertEqual([(True, base)] * 2, [(s.isVisible(), name(s.property("color"))) for s in shadows], mood)
            self.assertEqual(set(), {"dashRing", "glow"} & self.shown(), mood)

    def test_disc_and_shadow_stay_inside_the_ring_window(self) -> None:
        (disc,) = self.parts("disc")
        boxes = [self.scene_box(item) for item in [disc, *self.parts("discShadow")]]
        for left, top, right, bottom in boxes:
            self.assertTrue(0 <= left and 0 <= top and right <= SIDE and bottom <= SIDE, boxes)
        self.assertGreater(max(box[3] for box in boxes[1:]), boxes[0][3])  # the shadow shows below the disc

    def test_disc_is_size_ring_centred_in_the_ring_hit_square(self) -> None:
        # ASTRAFIX6: geometry.RING is the hit square (size_ring + 2 * space_4); the disc sits space_4 in from each edge
        self.assertEqual(TOKENS["size_ring"] + 2 * TOKENS["space_4"], SIDE)
        (disc,) = self.parts("disc")
        inset = TOKENS["space_4"]
        self.assertEqual((inset, inset, SIDE - inset, SIDE - inset), self.scene_box(disc))

    def test_hit_area_is_the_whole_ring(self) -> None:
        hit = self.ring.findChild(QQuickItem, "ringHit")
        self.assertEqual((SIDE, SIDE), (hit.width(), hit.height()))

    def test_badge_wears_the_canvas_surface_ring(self) -> None:
        self.set(state="needs_you", count=3)
        badge = self.ring.findChild(QQuickItem, "badge")
        self.assertTrue(badge.isVisible())
        self.assertEqual(
            (26.0, 3.0, COLORS["surface1"].lower(), COLORS["needs_you"].lower()),
            (
                badge.width(),
                QQmlProperty(badge, "border.width").read(),
                name(QQmlProperty(badge, "border.color").read()),
                name(badge.property("color")),
            ),
        )

    def test_unknown_state_draws_idle_without_a_warning(self) -> None:
        (main,) = self.parts("mainRing")
        idle = (self.shown(), main.opacity())
        self.set(state="bogus")
        self.assertEqual(idle, (self.shown(), main.opacity()))
        self.assertEqual("idle", self.ring.property("shown"))
        self.assertEqual([], WARNINGS)


if __name__ == "__main__":
    unittest.main()
