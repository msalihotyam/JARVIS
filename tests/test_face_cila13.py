"""FACECILA13: the reader is a floating card sized from the logical work area (K43)."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_CONTROLS_STYLE", "Basic")

import shiboken6  # noqa: E402
from PySide6.QtCore import QCoreApplication, QEvent, QRect  # noqa: E402
from PySide6.QtGui import QImage  # noqa: E402
from PySide6.QtQml import QQmlApplicationEngine  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from dev.face_qa import run_shots  # noqa: E402
from jarvis.face import geometry as g, shell  # noqa: E402
from jarvis.face.shot_samples import samples  # noqa: E402
from tests.helpers import CHECK_FLOOR_MS, wait_until  # noqa: E402

_APP = QApplication.instance() or QApplication([])
FACE = Path(__file__).resolve().parents[1] / "jarvis" / "face"
SAFE = (0, 0, 736, 626)
TABLE = (  # logical work area -> card (x, y, w, h); ASTRAFIX5 caps 768x848 (W/H >= 1.7) / 736x880
    ((0, 0, 2560, 1552), (1731, 336, 736, 880)),    # 2560x1600: right 93
    ((0, 0, 1920, 1152), (1115, 136, 736, 880)),    # 1920x1200: m 69
    ((0, 0, 1920, 1032), (1090, 92, 768, 848)),     # 1920x1080: m 62
    ((0, 0, 2560, 1392), (1708, 272, 768, 848)),    # 2560x1440: right 84
    ((0, 0, 1366, 728), (554, 51, 768, 626)),       # m 44, h = round(0.86 * 728)
    ((0, 0, 1280, 680), (504, 8, 768, 664)),        # H - 2m < 640: h = H - 16, m 8
    ((0, 0, 2560, 1504), (1702, 328, 768, 848)),    # a 2560x1552 screen
    ((0, 0, 3840, 2112), (2945, 632, 768, 848)),
    ((-3840, 0, 3840, 2120), (-895, 636, 768, 848)),     # left of the primary
    ((1920, 40, 1920, 1032), (3010, 132, 768, 848)),     # right of the primary, taskbar on top
)


class KTableTests(unittest.TestCase):
    def test_k43_table(self) -> None:                                                       # acc 1
        for area, want in TABLE:
            with self.subTest(area=area):
                self.assertEqual(want, g.reading_geometry(area))

    def test_rect_reader_is_the_card_ring_and_full_unchanged(self) -> None:                 # acc 1, 4
        for area, want in TABLE[:4]:
            with self.subTest(area=area):
                self.assertEqual(want, tuple(g.rect("reader", [area], 1)))
                self.assertEqual(area, tuple(g.rect("full", [area], 1)))
                x, y, w, h = area
                self.assertEqual((x + w - 92, y + h - 92, 76, 76), tuple(g.rect("ring", [area], 1)))
        self.assertEqual((1090, 92, 768, 848), tuple(g.rect("reader", [(0, 0, 3840, 2064)], 2)))  # logical px


class NegativeTests(unittest.TestCase):
    def test_unusable_input_gives_the_safe_card(self) -> None:                              # negative 1
        nan, inf = float("nan"), float("inf")
        for bad in ((0, 0, 0, 0), (0, 0, -1920, -1080), (0, 0, 1920, -5), (nan, 0, 1920, 1080),
                    (0, 0, nan, 1080), (0, 0, 1920, inf), None, "1920x1080", (1, 2, 3), (1, 2, 3, 4, 5),
                    ("0", 0, 1920, 1080), (True, 0, 1920, 1080), (0, 0, 1920, 16), (0, 0, 2**40, 1080)):
            with self.subTest(bad=bad):
                self.assertEqual(SAFE, g.reading_geometry(bad))

    def test_narrow_work_area_keeps_760_inside_its_left_edge(self) -> None:                 # negative 2
        for left, width in ((0, 700), (100, 800), (0, 883), (-500, 600)):
            with self.subTest(left=left, width=width):
                x, y, w, h = g.reading_geometry((left, 0, width, 1032))
                self.assertEqual((min(736, width), 867, 82), (w, h, y))   # 16:10 class: 0.84 * 1032
                self.assertGreaterEqual(x, left)
                self.assertEqual(max(left, left + width - 62 - w), x)


class ShellRecomputeTests(unittest.TestCase):
    def open(self, **kw):
        engine = QQmlApplicationEngine()
        win, _face = shell.build(engine, shell.sample_service(), lambda: 0.0, shell.MemoryStore(), **kw)
        hits = []
        win.rectsChanged.connect(lambda: hits.append(1))                                    # the signal spy

        def close():
            win.setProperty("quitting", True)
            win.close()
            engine.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)                 # the deleteLater, now
            self.assertFalse(shiboken6.isValid(engine), "engine not deleted")
        self.addCleanup(close)                                                              # before any wait
        # card() reads QWindow geometry, not rendered pixels: the opening animation's end is the state relied on
        self.assertTrue(wait_until(lambda: not win.property("animating"), CHECK_FLOOR_MS), "still animating")
        return win, hits

    def card(self, win):
        return (win.x(), win.y(), win.width(), win.height())

    def drained(self, win, hits) -> None:
        """No loop: shell's recompute path has no timer, so a second write could only come through posted
        events; turn them until ``hits`` holds still 3 rounds (at most 50) instead of a fixed 100 ms."""
        self.assertFalse(win.property("animating"))
        seen = []
        for _ in range(50):
            QCoreApplication.processEvents()
            QCoreApplication.sendPostedEvents()
            seen.append(len(hits))
            if len(seen) >= 3 and seen[-1] == seen[-2] == seen[-3]:
                return
        self.fail(f"rectsChanged still firing: {seen}")

    def test_16_9_to_16_10_recomputes_once_no_loop(self) -> None:                          # acc 2, negative 3
        win, hits = self.open(work_areas=[(0, 0, 1920, 1032)], scale=1.0)
        self.assertEqual((576, 92, 768, 848), self.card(win))
        self.assertTrue(win._replace([(0, 0, 1920, 1152)], 1.0))
        self.assertEqual((1, (592, 136, 736, 880)), (len(hits), self.card(win)))
        self.assertFalse(win._replace([(0, 0, 1920, 1152)], 1.0))                          # same area: no write
        self.assertTrue(win._replace([(0, 0, 1920, 1032)], 1.0))
        self.assertFalse(win._replace([(0, 0, 10, 10)], 1.0))                              # refused: rects kept
        self.drained(win, hits)
        self.assertEqual((2, (576, 92, 768, 848)), (len(hits), self.card(win)))

    def test_live_screen_and_work_area_signals_recompute(self) -> None:                     # acc 2
        areas = [([(0, 0, 1920, 1032)], 1.0)]
        with mock.patch.object(shell, "screens", side_effect=lambda: areas[-1]):
            win, hits = self.open()
            screen = win.screen()
            screen.availableGeometryChanged.emit(QRect(0, 0, 1920, 1032))
            self.assertEqual(0, len(hits))                                                   # unchanged: no write
            areas.append(([(0, 0, 1920, 1152)], 1.0))
            screen.availableGeometryChanged.emit(QRect(0, 0, 1920, 1152))
            self.assertEqual((1, (592, 136, 736, 880)), (len(hits), self.card(win)))
            areas.append(([(0, 0, 1920, 1032)], 1.0))
            win.screenChanged.emit(screen)
            self.drained(win, hits)
            self.assertEqual((2, (576, 92, 768, 848)), (len(hits), self.card(win)))


class ShotTests(unittest.TestCase):
    def test_reading_samples_are_drawn_at_1920x1080_and_1920x1200(self) -> None:            # acc 5
        reading = ["f1_header_reader"] + sorted(n for n, s in run_shots.SURFACES.items() if s[0] == "ReadingView.qml")
        self.assertEqual(7, len(reading))
        table = samples()
        with tempfile.TemporaryDirectory() as out:
            for name in reading:
                for size in ((1920, 1080), (1920, 1200)):
                    with self.subTest(name=name, size=size):
                        shot = run_shots.shoot(name, table[name], out, size=size)
                        self.assertEqual(("drawn", ()), (shot.state, shot.problems))
                        image = QImage(str(shot.path))
                        self.assertEqual(size, (image.width(), image.height()))
        self.assertEqual("f1_turn_blocks_1920x1200", run_shots._stem("f1_turn_blocks", (1920, 1200)))
        for (width, height), card in (((1920, 1080), (768, 848)), ((1920, 1200), (736, 880))):
            self.assertEqual(card, g.reading_geometry((0, 0, width, height - 48))[2:])   # 48 px taskbar


class StaticTests(unittest.TestCase):
    def test_no_fixed_880_full_height_reader_path(self) -> None:                           # negative 4
        geo = (FACE / "geometry.py").read_text(encoding="utf-8")
        for gone in ("READER_WIDTH", "READER_MIN", "MARGIN, width"):
            self.assertNotIn(gone, geo)
        self.assertNotIn("880", (FACE / "shell.py").read_text(encoding="utf-8"))
        self.assertNotIn("880", (FACE / "qml" / "FaceWindow.qml").read_text(encoding="utf-8"))
        for area in ((0, 0, 1920, 1032), (0, 0, 1920, 1152), (0, 0, 2560, 1552), (0, 0, 2560, 1392)):
            with self.subTest(area=area):
                full, reader = g.rect("full", [area], 1), g.rect("reader", [area], 1)
                self.assertNotIn(reader.height, (full.height, full.height - 48))
                self.assertLess(reader.height, full.height)


if __name__ == "__main__":
    unittest.main()
