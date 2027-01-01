"""Astra 09 status marks rendered by the desktop and header ring harness."""
from __future__ import annotations

from tests import adversarial
from tests.loose_wrappers import class_name
from tests.test_face_ring_qml import MOODS, RingCase, anims

from PySide6.QtCore import QObject
from PySide6.QtGui import QColor
from PySide6.QtQml import QQmlProperty

from jarvis.face.tokens import ASTRA


def visible_children(parent, name):
    # Repeater delegates are visual children of the containing item.
    return [item for item in parent.childItems() if item.objectName() == name and item.isVisible()]


def path(shape, kind):
    (part,) = [obj for obj in shape.findChildren(QObject) if kind in class_name(obj)]
    return part


class AstraRingTests(RingCase):
    def test_stroke_and_visible_status_arcs_by_mood(self):
        layouts = {
            "idle": ("success", [0], 360),
            "listening": ("ice", [], 0),
            "understanding": ("accent", [-100, 20, 140], 100),
            "thinking": ("accent", [-80, 40, 160], 100),
            "speaking": ("accent", [-60, 60, 180], 100),
            "needs_you": ("warning", [-77, 103], 154),
        }

        def check(mood):
            color, angles, sweep = layouts[mood]
            for size in (72, 28):
                ring = self.ring(size)
                ring.setProperty("state", mood)
                stroke = QColor(ASTRA[color])
                self.assertEqual(stroke, ring.property("stroke"))
                arcs = visible_children(self.part(ring, "mainRing"), "statusArc")
                self.assertEqual(len(angles), len(arcs))
                for arc, start in zip(arcs, angles):
                    line = path(arc, "ShapePath")
                    self.assertEqual((stroke, 2.5), (line.property("strokeColor"), line.property("strokeWidth")))
                    curve = path(arc, "PathAngleArc")
                    self.assertEqual((26, 26, start, sweep), tuple(curve.property(k) for k in
                                     ("radiusX", "radiusY", "startAngle", "sweepAngle")))
                if color == "accent":
                    dots = visible_children(self.part(ring, "dots"), "busyDot")
                    self.assertEqual([stroke] * 3, [dot.property("color") for dot in dots])

        adversarial.each(self, MOODS, check)

    def test_orbits_and_radial_bars_stay_inside_the_disc(self):
        ring = self.ring(72)
        for name, radius, width in (("outerRing", 29.5, 0.9), ("innerOrbit", 21.5, 1), ("innerRing", 15.5, 1.5)):
            shape = self.part(ring, name)
            self.assertEqual(radius, path(shape, "PathAngleArc").property("radiusX"))
            self.assertAlmostEqual(width, path(shape, "ShapePath").property("strokeWidth"))
        ring.setProperty("state", "listening")
        inner = self.part(ring, "innerRing")
        self.assertEqual(17, path(inner, "PathAngleArc").property("radiusX"))
        self.assertEqual(1.5, path(inner, "ShapePath").property("strokeWidth"))
        self.assertEqual(QColor(ASTRA["ice"]), path(inner, "ShapePath").property("strokeColor"))
        spokes = visible_children(self.part(ring, "bars"), "spoke")
        self.assertEqual(list(range(0, 360, 10)), [s.rotation() for s in spokes])
        ring.setProperty("level", 1)
        self.part(ring, "swellAnim").complete()
        for spoke in spokes:
            (bar,) = visible_children(spoke, "bar")
            self.assertEqual((2, 1), (bar.width(), bar.property("radius")))
            self.assertEqual(34, bar.x() + bar.width() / 2)
            self.assertEqual(20, 34 - (bar.y() + bar.height() - 1))
            self.assertEqual(10, bar.height() - bar.width())
            self.assertGreaterEqual(bar.y(), 0)
            self.assertEqual(QColor(ASTRA["ice"]), bar.property("color"))

    def test_pending_shield_requires_listening_and_a_count(self):
        ring = self.ring(72)
        shield = self.part(ring, "pendingShield")
        ring.setProperty("state", "listening")
        self.assertFalse(shield.isVisible())
        ring.setProperty("count", 1)
        self.assertTrue(shield.isVisible())
        self.assertEqual((22, 22, 1.5), (shield.width(), shield.height(), QQmlProperty(shield, "border.width").read()))
        self.assertEqual(QColor(ASTRA["warning"]), QQmlProperty(shield, "border.color").read())
        self.assertGreater(shield.x(), ring.width() / 2)
        self.assertGreater(shield.y(), ring.height() / 2)
        ring.setProperty("state", "needs_you")
        self.assertFalse(shield.isVisible())
        self.assertTrue(self.part(ring, "shield").isVisible())

    def test_only_listening_can_move_and_reduced_motion_stops_every_mood(self):
        for size in (72, 28):
            ring = self.ring(size)
            self.assertEqual(["swellAnim"], [a.objectName() for a in anims(ring)])
            for mood in MOODS:
                ring.setProperty("reducedMotion", False)
                ring.setProperty("state", "listening")
                ring.setProperty("level", 1)
                self.assertEqual(1, self.running(ring))
                ring.setProperty("state", mood)
                self.assertEqual(int(mood == "listening"), self.running(ring), mood)
                ring.setProperty("reducedMotion", True)
                ring.setProperty("level", 0)
                self.assertEqual(0, self.running(ring), mood)
                self.assertEqual(2, self.part(ring, "bars").property("length"))
