"""ASTRA1G2 reader placement and panel memory on an offscreen window."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_CONTROLS_STYLE", "Basic")

from PySide6.QtCore import QCoreApplication, QEvent, QMetaObject, QObject, QPoint, QPointF, Qt  # noqa: E402
from PySide6.QtQml import QQmlApplicationEngine  # noqa: E402
from PySide6.QtTest import QSignalSpy, QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from jarvis.face import geometry, shell  # noqa: E402
from tests import adversarial  # noqa: E402

_APP = QApplication.instance() or QApplication([])
AREA = (0, 0, 1920, 1032)
CENTER = (576, 92, 768, 848)
RIGHT = (1090, 92, 768, 848)
DEFAULT = {"slot": "center", "panel": "reader"}
DOCKED = {"slot": "right", "panel": "reader"}
FULL = {"slot": "right", "panel": "full"}
LEFT, NONE = Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier


def rect(win):
    return win.x(), win.y(), win.width(), win.height()


def item(win, name):
    return win.findChild(QObject, name)


def point(win, name):
    obj = item(win, name)
    return obj.mapToScene(QPointF(obj.width() / 2, obj.height() / 2)).toPoint()


def fake_stat(mode, size=0, attributes=0):
    return Mock(st_mode=mode, st_size=size, st_file_attributes=attributes)


class CardTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ring = Path(tmp.name) / "state" / "ring.json"
        self.path = self.ring.with_name("card.json")
        self.store = shell.MemoryStore()

    def open(self, store=None, start=None, areas=(AREA,), scale=1.0):
        engine = QQmlApplicationEngine()
        warnings = []
        engine.warnings.connect(lambda errors: warnings.extend(e.toString() for e in errors))
        win, _ = shell.build(engine, shell.sample_service(), lambda: 0.0, store or self.store,
                             areas, scale, start=start)

        def close():
            nonlocal engine
            if engine is None:
                return
            win.setProperty("quitting", True)
            win.close()
            engine.deleteLater()
            QCoreApplication.sendPostedEvents(engine, QEvent.Type.DeferredDelete)
            engine = None
            self.assertEqual([], warnings)

        self.close_window = close
        self.addCleanup(close)
        win.show()
        self.assertTrue(QTest.qWaitForWindowExposed(win))
        self.settle(win)
        win.setProperty("reducedMotion", True)
        return win

    def settle(self, win):
        for _ in range(500):
            if not win.property("animating"):
                return
            QTest.qWait(10)
        self.fail("Window animation did not finish")

    def hold(self, win):
        """Every slide of the window stands still at its start, however slow the machine, until resume()."""
        slide, = (o for o in win.findChildren(QObject)
                  if o.inherits("QQuickNumberAnimation") and o.property("property") == "p")
        slide.runningChanged.connect(lambda: slide.property("running") and QMetaObject.invokeMethod(slide, "pause"))
        return slide

    def resume(self, slide):
        self.assertTrue(slide.property("paused"))
        self.assertTrue(QMetaObject.invokeMethod(slide, "resume"))

    def move(self, win, dx, dy=0):
        p = point(win, "cardDrag")
        QTest.mousePress(win, LEFT, NONE, p)
        QTest.mouseMove(win, p + QPoint(dx, dy))
        _APP.processEvents()
        return p

    def drag(self, win, dx, dy=0):
        x, y, w, h = rect(win)
        p = self.move(win, dx, dy)
        self.assertEqual((x + dx, y + dy, w, h), rect(win))
        QTest.mouseRelease(win, LEFT, NONE, p)

    def test_default_and_geometry(self):
        self.assertEqual(("center", "right"), geometry.SLOTS)
        win = self.open()
        self.assertEqual(("reader", CENTER, DEFAULT), (win.property("shellState"), rect(win), self.store.load_card()))
        self.assertEqual(RIGHT, geometry.reading_geometry(AREA))
        self.assertEqual(RIGHT, geometry.rect("reader", AREA, 1))
        self.assertEqual(CENTER, geometry.rect("reader", AREA, 1, slot="center"))
        for state in ("ring", "full"):
            self.assertEqual(geometry.rect(state, AREA, 1), geometry.rect(state, AREA, 1, slot="center"))
        for bad in (None, "x", [], {}, True, "RIGHT"):
            self.assertEqual(CENTER, geometry.card_slot(AREA, bad))
        for bad in (None, (), "x", (0, 0, 10, 16), *((0, 0, v, 1000) for v in adversarial.HOSTILE_NUMBERS)):
            for slot in geometry.SLOTS:
                self.assertEqual(geometry.CARD_SAFE, geometry.card_slot(bad, slot))
        self.assertEqual((-500, 82, 600, 867), geometry.card_slot((-500, 0, 600, 1032), "center"))
        self.assertEqual((-624, 92, 768, 848), geometry.card_slot((-1200, 0, 1921, 1032), "center"))
        header, drag = item(win, "header"), item(win, "cardDrag")
        self.assertEqual((0, 0, header.width(), header.height()), (drag.x(), drag.y(), drag.width(), drag.height()))

    def test_animated_drop_both_ways(self):
        win = self.open()
        win.setProperty("reducedMotion", False)
        slide = self.hold(win)
        drops = QSignalSpy(win.cardDropped)
        with patch.object(self.store, "save_card", wraps=self.store.save_card) as save:
            for dx, goal, card in ((300, RIGHT, DOCKED), (-300, CENTER, DEFAULT)):
                x = win.x() + dx
                p = self.move(win, dx, 15)
                self.assertEqual((x, 107, 768, 848), rect(win))
                save.assert_not_called()
                QTest.mouseRelease(win, LEFT, NONE, p)
                self.assertTrue(win.property("animating"))
                self.assertEqual([x], drops.at(drops.count() - 1))
                self.assertEqual((x, 107, 768, 848), rect(win))
                self.resume(slide)
                self.settle(win)
                self.assertEqual((goal, card), (rect(win), self.store.load_card()))
                save.assert_called_once_with(card)
                save.reset_mock()
        self.assertEqual(2, drops.count())
        self.assertIsNone(self.store.load())

    def test_slop_and_drag_during_animation(self):
        win = self.open()
        drops = QSignalSpy(win.cardDropped)
        with patch.object(self.store, "save_card", wraps=self.store.save_card) as save:
            slop = item(win, "ringView").property("slop")
            p = self.move(win, slop - 2, 1)
            QTest.mouseRelease(win, LEFT, NONE, p)
            self.assertEqual(CENTER, rect(win))
            save.assert_not_called()
            self.assertEqual(0, drops.count())
            self.drag(win, slop)
            save.assert_called_once_with(DEFAULT)
            self.assertEqual(CENTER, rect(win))
            win.setProperty("reducedMotion", False)
            slide = self.hold(win)
            self.drag(win, 300, 24)
            before = rect(win)
            self.assertNotEqual(RIGHT, before)
            save.reset_mock()
            p = self.move(win, -300, 10)
            QTest.mouseRelease(win, LEFT, NONE, p)
            self.assertEqual(before, rect(win))
            self.assertEqual(2, drops.count())
            self.resume(slide)
            self.settle(win)
            self.assertEqual(RIGHT, rect(win))
            save.assert_not_called()

    def test_jump_tie_and_secondary_screen(self):
        self.store = shell.MemoryStore((2000, 100))
        win = self.open(areas=[(0, 0, 3840, 2064), (3840, 80, 3840, 2064)], scale=2)
        for dx, x, card in ((258, 3010, DOCKED), (-257, 2496, DEFAULT)):   # midpoint 2753: one past it, then the tie
            self.drag(win, dx, -20)
            self.assertFalse(win.property("animating"))
            self.assertEqual((x, 132, 768, 848), rect(win))
            self.assertEqual(card, self.store.load_card())
        win.cardDropped.emit(999999)
        self.assertEqual((3010, 132, 768, 848), rect(win))
        self.assertTrue(win._replace([AREA], 1.0))
        self.assertEqual(RIGHT, rect(win))
        win.cardDropped.emit(-999999)
        self.assertEqual(CENTER, rect(win))
        self.assertEqual((2000, 100), self.store.load())

    def test_drop_inputs(self):
        area = shell.rects(AREA, 1, None)["full"]
        for value in (*adversarial.HOSTILE_NUMBERS, {}, [], 833.5, -10**400):
            expected = "right" if type(value) in (int, float) and 833 < value < float("inf") else "center"
            self.assertEqual(expected, shell._nearest_slot(area, value, CENTER[0]))
        self.assertEqual("right", shell._nearest_slot(area, None, RIGHT[0]))
        self.assertEqual("center", shell._nearest_slot(area, 833, RIGHT[0]))  # ASTRAFIX5 midpoint (576+1090)/2

    def test_file_reopens_full_then_reader_at_last_slot(self):
        store = shell.FileStore(self.ring)
        store.save((10, 20))
        win = self.open(store)
        self.drag(win, 300)
        self.assertEqual(DOCKED, json.loads(self.path.read_bytes()))
        win.setProperty("reducedMotion", False)
        self.assertTrue(win.go("full"))
        self.assertTrue(win.property("animating"))
        self.assertEqual(FULL, store.load_card())              # MOTIONWIN1: saved at the start of the change
        self.settle(win)
        self.assertEqual(FULL, json.loads(self.path.read_bytes()))
        self.close_window()
        other = self.open(shell.FileStore(self.ring), start=None)
        self.assertEqual(("full", AREA), (other.property("shellState"), rect(other)))
        self.assertTrue(other.go("reader"))
        self.assertEqual((RIGHT, DOCKED), (rect(other), store.load_card()))
        self.assertEqual(b"[10, 20]", self.ring.read_bytes())

    def test_separate_fields_and_explicit_start(self):
        store = shell.MemoryStore((100, 200), FULL)
        win = self.open(store, start="reader")
        self.assertEqual(("reader", RIGHT, DOCKED), (win.property("shellState"), rect(win), store.load_card()))
        save = Mock(wraps=store.save_card)
        store.save_card = save
        win.setProperty("reducedMotion", False)
        win.go("full")
        win.go("ring")
        self.settle(win)
        save.assert_called_once_with(FULL)
        self.assertEqual(("ring", FULL), (win.property("shellState"), store.load_card()))
        win.go("reader")
        self.settle(win)
        self.assertEqual([call(FULL), call(DOCKED)], save.call_args_list)
        self.assertEqual(RIGHT, rect(win))

    def test_restore_keeps_each_panel_and_slot(self):
        win = self.open()
        self.drag(win, 300)
        for panel, goal, card in (("reader", RIGHT, DOCKED), ("full", AREA, FULL), ("reader", RIGHT, DOCKED)):
            self.assertTrue(win.go(panel))
            win.showMinimized()
            _APP.processEvents()
            self.assertEqual(Qt.WindowState.WindowMinimized, win.windowState())
            win.setPosition(40, 50)
            win.showNormal()
            self.assertTrue(QTest.qWaitForWindowExposed(win))
            self.assertEqual((panel, goal, card), (win.property("shellState"), rect(win), self.store.load_card()))

    def test_button_clicks_never_drag(self):
        win = self.open()
        header = item(win, "header")
        toggled, shrunk = QSignalSpy(header.fullToggled), QSignalSpy(header.shrink)
        pressed = QSignalSpy(item(win, "cardDrag").pressedChanged)
        for button, state in (("fullButton", "full"), ("fullButton", "reader"), ("shrinkButton", "ring")):
            QTest.mouseClick(win, LEFT, NONE, point(win, button))
            self.assertEqual(state, win.property("shellState"))
        self.assertEqual((2, 1, 0), (toggled.count(), shrunk.count(), pressed.count()))

    def test_invalid_bytes_and_records_open_default(self):
        store = shell.FileStore(self.ring)
        self.path.parent.mkdir()
        for raw in (None, b"", b"junk", b"\xff\xfe", json.dumps(FULL).encode("utf-16"), b"[1,2]",
                    b'{"slot":"left"}', b'{"slot":1}', b'{"panel":"ring"}', b'{"slot":"right"}',
                    b'{"panel":"full"}', b'{"slot":"left","panel":"full"}', b'{"slot":1,"panel":"full"}',
                    b'{"slot":"right","panel":"ring"}', b'{"slot":"right","panel":false}',
                    b'{"slot":"right","panel":"full","x":42}', b'{"slot":"left","slot":"right","panel":"full"}',
                    b'[["panel","full"],["slot","right"]]'):
            with self.subTest(raw=raw):
                if raw is not None:
                    self.path.write_bytes(raw)
                self.assertEqual(DEFAULT, store.load_card())
                win = self.open(store)
                self.assertEqual(("reader", CENTER), (win.property("shellState"), rect(win)))
                self.close_window()
        for raw in (*adversarial.HOSTILE_JSON, adversarial.deep_json()):
            self.path.write_bytes(raw.encode())
            self.assertEqual(DEFAULT, store.load_card())

    def test_unreadable_and_unwritable(self):
        store = shell.FileStore(self.ring)
        store.save_card(FULL)
        self.assertEqual(FULL, store.load_card())
        self.assertFalse(self.ring.exists())
        with patch("jarvis.face.checked_open._open", side_effect=OSError) as opened:
            self.assertEqual(DEFAULT, store.load_card())
        opened.assert_called_once()
        with patch.object(Path, "open", side_effect=OSError):
            store.save_card(DEFAULT)
        self.assertEqual(FULL, store.load_card())
        for value in (None, [], {}, {"slot": True, "panel": "full"}, {**FULL, "x": 5}):
            self.assertEqual(DEFAULT, shell.MemoryStore(card=value).load_card())
            store.save_card(value)
            self.assertEqual(DEFAULT, store.load_card())
            self.store.save_card(value)
            self.assertEqual(DEFAULT, self.store.load_card())

    def test_card_read_is_capped(self):
        store = shell.FileStore(self.ring)
        self.path.parent.mkdir()
        record = json.dumps(FULL).encode()
        self.path.write_bytes(record + b" " * (shell.CARD_MAX_BYTES - len(record)))
        self.assertEqual(FULL, store.load_card())   # exactly the cap still reads
        os.truncate(self.path, shell.CARD_MAX_BYTES + 1)   # sparse, the record stays at the front
        self.assertEqual(DEFAULT, store.load_card())
        os.truncate(self.path, 1024 * 1024)
        with patch.object(Path, "open", side_effect=AssertionError("opened")):
            self.assertEqual(DEFAULT, store.load_card())   # refused from lstat alone
        self.path.unlink()
        self.path.write_bytes(record + b" " * shell.CARD_MAX_BYTES)
        with patch.object(Path, "lstat", return_value=fake_stat(0o100644, len(record))):   # it grew after lstat
            self.assertEqual(DEFAULT, store.load_card())   # the read itself stops at cap + 1
        self.path.unlink()
        self.path.mkdir()
        self.assertEqual(DEFAULT, store.load_card())
        store.save_card(FULL)   # a directory at card.json: no write, nothing raises
        self.assertTrue(self.path.is_dir())

    def test_card_link_is_never_read_or_written(self):
        store = shell.FileStore(self.ring)
        self.ring.parent.mkdir()
        self.ring.write_bytes(json.dumps(FULL).encode())   # a valid card record inside ring.json
        before = self.ring.read_bytes()
        try:
            os.symlink(self.ring, self.path)
        except OSError:   # the OS refuses links: a copy whose lstat reports a link (a skip would fail the runner)
            self.path.write_bytes(before)
            fake = patch.object(Path, "lstat", return_value=fake_stat(0o120777))
            fake.start()
            self.addCleanup(fake.stop)
        self.assertEqual(DEFAULT, store.load_card())
        store.save_card(DOCKED)
        self.assertEqual(before, self.ring.read_bytes())
        self.assertEqual(before, self.path.read_bytes())   # the link itself was not replaced either
        self.assertFalse(self.path.with_name("card.json.tmp").exists())
        with patch.object(Path, "lstat", return_value=fake_stat(0o100644, 10, 0x400)):
            self.assertEqual(DEFAULT, store.load_card())   # a junction or other reparse point
            store.save_card(DOCKED)
        self.assertEqual(before, self.ring.read_bytes())

    def test_card_save_round_trips_over_a_leftover_temp(self):
        store = shell.FileStore(self.ring)
        tmp = self.path.with_name("card.json.tmp")
        store.save_card(FULL)
        self.assertEqual(FULL, store.load_card())
        tmp.write_bytes(b"junk")
        self.assertEqual(FULL, store.load_card())
        store.save_card(DOCKED)
        self.assertEqual((DOCKED, False), (store.load_card(), tmp.exists()))
        self.ring.write_bytes(b"[1, 2]")
        try:
            os.symlink(self.ring, tmp)   # a leftover temp link is removed, never written through
        except OSError:
            tmp.write_bytes(b"junk")
        store.save_card(FULL)
        self.assertEqual((FULL, b"[1, 2]", (1, 2)), (store.load_card(), self.ring.read_bytes(), store.load()))

    def test_local_and_remote_windows_race_independently(self):
        local, remote = self.open(self.store), self.open(shell.MemoryStore())
        local._face.setConnection("local", "")
        remote._face.setConnection("remote", "192.0.2.1")
        local.setProperty("reducedMotion", False)
        slide = self.hold(local)
        self.drag(local, 300)
        self.assertTrue(local.property("animating"))
        remote.go("full")
        self.resume(slide)
        self.settle(local)
        self.assertEqual((RIGHT, DOCKED), (rect(local), local._store.load_card()))
        self.assertEqual((AREA, {"slot": "center", "panel": "full"}), (rect(remote), remote._store.load_card()))

    def test_qml_limits(self):
        for name in ("Header.qml", "FaceWindow.qml"):
            source = shell.QML.with_name(name).read_text(encoding="utf-8")
            self.assertNotRegex(source, r"Timer|startSystemMove|startSystemResize|onPressAndHold|console\.|clipboard")
            if name == "Header.qml":
                self.assertNotRegex(source, r"\bwin\b")
