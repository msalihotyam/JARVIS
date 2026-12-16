"""Astra composer geometry, live and reduced level history, and send boundary."""
import re

from PySide6.QtCore import QObject, QPointF, Qt
from PySide6.QtTest import QTest

from tests import adversarial, test_face_composer_qml as base


class AstraComposer(base.Rig):
    def test_inline_and_wrapped_controls(self):
        self.open_bar()
        for width in (640, 505, 504, 460, 660):
            with self.subTest(width=width):
                self.item("composer").setWidth(width)
                self.set(composer=base.VIEW["empty"])
                rows = self.check_frame(width, base.VIEW["empty"])
                mic, field, attach, mode, send = (self.row(n, rows) for n in (
                    "talkButton", "composerScroll", "attachButton", "modeSwitch", "sendButton"))
                self.assertEqual(self.item("composer").height(), 64 if width > 504 else 116)
                self.assertEqual((mic["x"], mic["y"], mic["h"]), (10, 10, 44))
                self.assertEqual(self.item("talkFace").height(), 40)
                self.assertLess(mic["x"], field["x"])
                self.assertEqual(field["x"] - mic["x"] - mic["w"], 6)
                self.assertEqual((field["y"], field["h"]), (10, 44))
                self.assertEqual(send["x"] + send["w"], width - 10)
                self.assertEqual(attach["y"], send["y"])
                self.assertEqual(mode["h"], 36)
                self.assertEqual(mode["y"] + 18, send["y"] + 22)
                for name in ("modeYazili", "modeSesli"):
                    self.assertEqual(self.row(name, rows)["y"], send["y"])
                    self.assertGreaterEqual(self.row(name, rows)["h"], 44)
                if width > 504:
                    self.assertEqual(field["y"], send["y"])
                    self.assertEqual(attach["x"] - field["x"] - field["w"], 10)
                else:
                    self.assertEqual(field["x"] + field["w"], width - 10)
                    self.assertEqual(send["y"] - field["y"] - field["h"], 8)
        self.assertEqual(self.face.calls, [])

    def test_mode_hit_extends_beyond_paint(self):
        self.open_bar()
        for name, y in (("modeYazili", 1), ("modeSesli", 43)):
            segment = self.item(name)
            point = segment.mapToScene(QPointF(segment.width() / 2, y)).toPoint()
            QTest.mouseClick(self.win, Qt.LeftButton, Qt.NoModifier, point)
        self.assertEqual(self.face.calls, [("modeSet", "yazili"), ("modeSet", "sesli")])

    def test_recent_history_and_silence(self):
        self.open_bar(composer=base.VIEW["listening"], levels=[])
        self.assertEqual([r["h"] for r in base.bars(self.rows())], [3] * 24)
        self.set(levels=[1.0] + [0.0] * 20 + [0.002, 0.05, 0.1, 1.0])
        rows = self.rows()
        mic, wave = self.row("talkButton", rows), self.row("waveform", rows)
        self.assertEqual(wave["x"] - mic["x"] - mic["w"], 6)
        self.assertEqual((wave["w"], wave["h"]), (106, 30))
        bars = sorted(base.bars(rows), key=lambda b: b["x"])
        self.assertEqual(len(bars), 24)
        for i, bar in enumerate(bars):
            self.assertEqual((bar["x"] - wave["x"], bar["w"]), (i * 4.5, 2.5))
            self.assertAlmostEqual(bar["y"] + bar["h"] / 2, wave["y"] + 15, delta=0.5)
        self.assertEqual([r["h"] for r in bars[:21]], [3] * 21)
        for bar, rms in zip(bars[-3:], (0.05, 0.1, 1.0)):
            self.assertAlmostEqual(bar["h"], 30 * min(1, (6 * (rms - 0.002)) ** 0.66), places=4)

    def test_reduced_motion_is_static(self):
        self.open_bar(reduced=True, composer=base.VIEW["listening"])
        for levels in ([], base.LEVELS, [1.0] * 24, list(adversarial.HOSTILE_NUMBERS[2:6])):
            self.set(levels=levels)
            self.assertEqual([r["h"] for r in base.bars(self.rows())], [12] * 24)
            self.assert_stopped()
        self.set(composer=base.VIEW["transcribing"])
        self.assert_stopped()
        self.assertEqual(self.face.calls, [])

    def assert_stopped(self):
        animations = [obj for obj in self.win.findChildren(QObject) if obj.inherits("QQuickAbstractAnimation")]
        self.assertIn("transcribingRun", [obj.objectName() for obj in animations])
        self.assertEqual([obj.objectName() for obj in animations if obj.property("running")], [])
        for name in ("composer", "modeSwitch", "attachButton", "sendButton", "cancelTalk"):
            self.assertEqual(self.item(name).property("motionMs"), 0, name)

    def test_send_sites_unchanged(self):
        expected = {"Composer.qml": 1, "TalkButton.qml": 0, "ModeSwitch.qml": 0, "Waveform.qml": 0}
        self.assertEqual({name: len(re.findall(r"\bface\s*\.\s*send\s*\(", base._view(name)))
                          for name in expected}, expected)
