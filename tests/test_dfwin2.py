"""DFWIN2 (Salih 2026-10-12: "kucelip buyurken efekt yaptik ama kapanisina ve simgelerden
geri acilisina yapmadik, yapalim"): the DFWIN power-down also plays on the window's close
and on a confirmed quit; the power-up on every return (WindowPowerFx).

* X (any close that hides JARVIS to the tray): the power-down, then the hide exactly as
  before - once; a second close while it runs adds nothing; a close outranks a pending
  minimize.
* Without a tray the close is the quit: the power-down, then the window closes.
* A confirmed quit (the tray's Quit with work active): the power-down after the
  confirmation, then the orderly quit - once, within the effect + 60 ms.
* A stalled timeline still hides (the safety Timer).
* Ambient off: close, hide and quit at once, no frame.
* Tray Open after the hide plays the power-up and ends clean.
"""
from __future__ import annotations

from tests.test_ui import _APP, UiTestCase, find, pump, reflow_still, tap  # noqa: F401 - the offscreen platform and the application
from tests.helpers import CHECK_FLOOR_MS, wait_until
from tests.test_v21win import (assert_limit_kept, assert_safety_limit, record_call, record_end,
                             settle_past_the_deadline)

from PySide6.QtCore import SIGNAL, QObject  # noqa: E402


class WindowPowerCloseTests(UiTestCase):
    ambient = True      # THIZ: its subject is motion

    def window(self, ambient: bool = True, tray: bool = True):
        bridge = self.bridge()
        root = self.load(bridge)
        root.showNormal()
        root.resize(1920, 1080)
        pump(350)
        reflow_still(self, root, 350)   # UIRED5: slow offscreen frames under load outlast the fixed wait; settle before timing
        if not ambient:
            bridge.setAmbientEffects(False)
            pump(50)
        bridge.setTrayAvailable(tray)
        fx = find(root.contentItem(), "windowPowerFx")
        self.assertIsNotNone(fx)
        self.hidden, self.quits, self.minimized = [], [], []
        bridge.hiddenToTray.connect(lambda: self.hidden.append((fx.property("phase"), fx.property("t"), fx.property("shrink"))))
        bridge.quitRequested.connect(lambda: self.quits.append((fx.property("phase"), fx.property("t"), fx.property("shrink"))))
        QObject.connect(fx, SIGNAL("minimizeNow()"), lambda: self.minimized.append(True))
        return bridge, root, fx

    def assert_clean(self, root, fx) -> None:
        self.assertTrue(wait_until(lambda: fx.property("phase") == "", 1500))
        self.assertEqual((1.0, False, False), (fx.property("contentOpacity"), fx.isVisible(), fx.isEnabled()))
        self.assertFalse(fx.findChild(QObject, "windowPowerStage").property("active"))
        self.assertIsNone(find(root.contentItem(), "windowPowerSnapshot"))
        self.assertEqual("", fx.property("finish"))
        self.assertFalse(fx.property("pending"))

    def test_x_powers_down_then_hides_to_the_tray_once_and_tray_open_powers_up_clean(self) -> None:
        from jarvis.ui.tray import TrayController
        _bridge, root, fx = self.window()
        at_call = record_call(fx, _bridge, "hiddenToTray()")
        at_end, limit = record_end(fx, at_call)
        root.close()                                                    # the X (and Alt+F4)
        self.assertEqual(("down", 1, True), (fx.property("phase"), fx.property("plays"), root.isVisible()))
        self.assertEqual([], self.hidden)                               # not before the effect
        assert_safety_limit(self, fx, limit)
        root.close()                                                    # a second close while it runs
        self.assertTrue(wait_until(lambda: not root.isVisible(), CHECK_FLOOR_MS))
        self.assertEqual([("down", 1.0, 0.0, 1.0, False)], at_call)      # the effect ended first, the room fully dark
        self.assertEqual([at_call], at_end)                              # in the emit that ended the run, not later
        assert_limit_kept(self, limit)
        self.assertEqual([("down", 1.0, 1.0)], self.hidden)             # the band shrunk into the core, then the hide
        pump(700)
        self.assertEqual((1, 1, []), (len(self.hidden), fx.property("plays"), self.quits))
        self.assertEqual("down", fx.property("phase"))                  # held while hidden
        TrayController(_bridge, root).open()
        self.assertTrue(root.isVisible())
        self.assertEqual(("up", 2), (fx.property("phase"), fx.property("plays")))
        self.assert_clean(root, fx)
        self.assertEqual([], self.minimized)

    def test_a_close_outranks_a_pending_minimize(self) -> None:
        _bridge, root, fx = self.window()
        fx.powerDown()                                                  # the minimize control
        root.close()
        self.assertEqual(1, fx.property("plays"))
        self.assertTrue(wait_until(lambda: not root.isVisible(), 1000))
        self.assertEqual(([], 1), (self.minimized, len(self.hidden)))
        self.assertNotEqual("Minimized", root.visibility().name)

    def test_without_a_tray_the_close_powers_down_then_closes(self) -> None:
        _bridge, root, fx = self.window(tray=False)
        root.close()
        self.assertTrue(root.isVisible())
        self.assertEqual("down", fx.property("phase"))
        self.assertTrue(wait_until(lambda: not root.isVisible(), 1000))
        self.assertEqual(([], 1), (self.hidden, fx.property("plays")))  # closed, not hidden to a tray

    def test_a_confirmed_quit_powers_down_after_the_confirmation_then_quits_once(self) -> None:
        from jarvis.ui.tray import TrayController
        bridge, root, fx = self.window()
        bridge._busy = True                                             # work active: Quit asks first
        TrayController(bridge, root).quit()
        pump(200)
        self.assertEqual(("", 0, []), (fx.property("phase"), fx.property("plays"), self.quits))  # the dialog is never delayed
        confirm = find(root.contentItem(), "confirmAccept")
        self.assertIsNotNone(confirm)
        at_call = record_call(fx, signal="quitNow()")
        at_end, limit = record_end(fx, at_call)
        tap(root, confirm)                                              # the confirmation
        self.assertEqual(("down", []), (fx.property("phase"), self.quits))
        assert_safety_limit(self, fx, limit)
        self.assertTrue(wait_until(lambda: bool(self.quits), CHECK_FLOOR_MS))
        self.assertEqual([("down", 1.0, 0.0, 1.0, False)], at_call)      # the effect ended first, the room fully dark
        self.assertEqual([at_call], at_end)                              # in the emit that ended the run, not later
        assert_limit_kept(self, limit)
        self.assertEqual([("down", 1.0, 1.0)], self.quits)
        pump(700)
        self.assertEqual((1, True, "down"), (len(self.quits), bridge.quitting, fx.property("phase")))  # dark to the end
        bridge._busy = False

    def test_a_stalled_timeline_still_hides_to_the_tray(self) -> None:
        _bridge, root, fx = self.window()
        at_call = record_call(fx, _bridge, "hiddenToTray()")
        at_end, limit = record_end(fx, at_call)
        root.close()
        fx.findChild(QObject, "windowPowerRun").setProperty("running", False)   # the window not drawn
        assert_safety_limit(self, fx, limit)
        self.assertTrue(wait_until(lambda: not root.isVisible(), CHECK_FLOOR_MS))
        self.assertEqual([("down", 1.0, 0.0, 1.0, False)], at_call)      # the safety ends it whole
        self.assertEqual([at_call], at_end)                              # in the safety's own trigger, not later
        assert_limit_kept(self, limit)
        self.assertEqual(1, len(self.hidden))

    def test_a_passed_deadline_hides_or_quits_before_settle_returns(self) -> None:
        for what, signal in (("close", "hiddenToTray()"), ("quit", "quitNow()")):
            with self.subTest(what=what):
                bridge, _root, fx = self.window()
                at_call = record_call(fx, bridge if what == "close" else fx, signal)
                fx.powerOff(what)
                self.assertEqual([], at_call)
                settle_past_the_deadline(fx)
                self.assertEqual([("down", 1.0, 0.0, 1.0, False)], at_call)

    def test_a_frame_after_a_passed_deadline_completes_the_minimize_and_the_tray_hide(self) -> None:
        for what, signal in (("minimize", "minimizeNow()"), ("close", "hiddenToTray()")):
            with self.subTest(what=what):
                bridge, root, fx = self.window()
                at_call = record_call(fx, bridge if what == "close" else fx, signal)
                fx.powerOff(what)
                # The timeline and the safety are stopped: only the deadline, seen by a frame, is left to end the run.
                for name in ("windowPowerRun", "windowPowerSafety"):
                    fx.findChild(QObject, name).setProperty("running", False)
                fx.setProperty("due", 1.0)                              # armed, long past
                root.afterAnimating.emit()                              # what each frame of the window emits
                self.assertEqual([], at_call)                           # queued, never inside the frame
                for _turn in range(10):
                    _APP.processEvents()
                self.assertEqual([("down", 1.0, 0.0, 1.0, False)], at_call)
                self.assertEqual("Minimized" if what == "minimize" else "Hidden", root.visibility().name)
                self.assertEqual((0.0, False), (fx.property("due"), fx.property("pending")))

    def test_ambient_off_closes_hides_and_quits_at_once(self) -> None:
        bridge, root, fx = self.window(ambient=False)
        root.close()
        self.assertFalse(root.isVisible())                              # at once, no frame
        self.assertEqual((1, "", 0), (len(self.hidden), fx.property("phase"), fx.property("plays")))
        root.show()
        fx.powerOff("quit")
        self.assertEqual((1, "", 0), (len(self.quits), fx.property("phase"), fx.property("plays")))
        bridge.setTrayAvailable(False)
        root.close()
        self.assertFalse(root.isVisible())
        self.assertEqual((1, 0), (len(self.hidden), fx.property("plays")))


class MainRoutingTests(UiTestCase):
    def test_main_routes_the_close_and_the_confirmed_quit_through_the_effect(self) -> None:
        from tests.test_motion_6g import QML_DIR
        main = (QML_DIR / "Main.qml").read_text(encoding="utf-8")
        self.assertIn("if (powerFx.holdClose()) { close.accepted = false; return }", main)
        self.assertIn('function() { powerFx.powerOff("quit") }', main)
        self.assertIn("onQuitNow: bridge.confirmQuit()", main)
        self.assertEqual(1, main.count("bridge.confirmQuit()"))
