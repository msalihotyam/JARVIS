"""WINCLOSE1: the ring's right-click menu opens with a readable quit row; the header gets a close button."""
from __future__ import annotations

import unittest

from tests import test_face_ring_dock_qml as dock  # offscreen app and Theme registration
from tests import test_face_shell2 as shell2        # module alias: its TestCase is not collected twice

from PySide6.QtCore import SIGNAL, QCoreApplication, QEvent, QObject, QPointF, Qt, QUrl
from PySide6.QtQml import QQmlComponent, QQmlEngine
from PySide6.QtTest import QSignalSpy, QTest

from tests.helpers import CHECK_FLOOR_MS, wait_until

HOST = b"""import QtQuick
Window {
    id: host
    visible: true
    width: face.tokens.size_ring + view.growLeft
    height: face.tokens.size_ring + view.growUp
    property int quits: 0
    RingWindow {
        id: view
        anchors.fill: parent
        onCloseAsked: host.quits += 1
    }
}
"""


def center(item):
    return item.mapToScene(QPointF(item.width() / 2, item.height() / 2)).toPoint()


class RingMenuTests(unittest.TestCase):
    def setUp(self) -> None:
        face = dock.FakeFace(True)
        engine = QQmlEngine()
        warnings: list[str] = []
        engine.warnings.connect(lambda errors: warnings.extend(e.toString() for e in errors))
        engine.rootContext().setContextProperty("face", face)
        component = QQmlComponent(engine, engine)
        component.setData(HOST, QUrl.fromLocalFile(str(dock.QML / "WincloseHost.qml")))
        self.win = component.create()
        self.assertIsNotNone(self.win, component.errorString())

        def close(keep_face_alive=face):
            menu = self.win.findChild(QObject, "ringMenu")
            if menu is not None:
                menu.setProperty("visible", False)
            self.win.close()
            self.win.deleteLater()
            engine.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
            self.assertEqual([], warnings)

        self.addCleanup(close)
        self.assertTrue(QTest.qWaitForWindowExposed(self.win))
        self.menu = self.win.findChild(QObject, "ringMenu")
        self.item = self.win.findChild(QObject, "quitItem")

    def open_menu(self) -> None:
        self.assertFalse(self.menu.property("opened"))
        QTest.mouseClick(self.win, Qt.RightButton, Qt.NoModifier, center(dock.find(self.win, "ringArea")))
        wait_until(lambda: self.menu.property("opened"), CHECK_FLOOR_MS)
        self.assertTrue(self.menu.property("opened"))

    def test_ring_right_click_menu_has_visible_item(self) -> None:
        self.open_menu()
        self.assertTrue(self.item.isVisible())
        self.assertGreater(self.item.width(), 0)
        self.assertGreater(self.menu.property("width"), self.item.property("implicitWidth"))   # was 8: padding only
        self.assertGreater(self.menu.property("height"), self.item.property("implicitHeight"))
        self.assertEqual(self.item.property("implicitWidth"), self.item.width())   # the whole label fits
        self.assertEqual(0, self.win.property("quits"))                          # opening asks for nothing

    def test_ring_menu_quit_item_triggers_quit_asked(self) -> None:
        self.open_menu()
        target = self.item.window()                       # the popup's own window, or the host when inline
        QTest.mouseClick(target, Qt.LeftButton, Qt.NoModifier, center(self.item))
        wait_until(lambda: self.win.property("quits") == 1 and not self.menu.property("opened"), CHECK_FLOOR_MS)
        self.assertEqual(1, self.win.property("quits"))
        self.assertFalse(self.menu.property("opened"))


class ShellCloseTests(unittest.TestCase):
    """The real shell: the header button and the ring menu share FaceWindow's one quit path."""

    # the shell2 harness, borrowed (not inherited: its tests are not collected twice)
    _message, _close, tearDown = shell2.ShellTests._message, shell2.ShellTests._close, shell2.ShellTests.tearDown
    item, go, at, click = shell2.ShellTests.item, shell2.ShellTests.go, shell2.ShellTests.at, shell2.ShellTests.click

    def setUp(self) -> None:
        shell2.ShellTests.setUp(self)
        self.quits = QSignalSpy(self.engine, SIGNAL("quit()"))   # Qt.quit(); main() wires it to app.quit

    def test_header_close_button_quits_through_the_same_path(self) -> None:
        ring = self.item("ringView")
        asked = QSignalSpy(ring, SIGNAL("quitAsked()"))
        for state in ("reader", "full"):
            with self.subTest(state=state):
                self.go(state)
                self.assertFalse(self.win.property("quitting"))
                self.click("closeButton")
                self.assertTrue(self.win.property("quitting"))
                self.assertEqual(1, self.quits.count())
                self.assertEqual(1, asked.count())                    # through the ring's quit signal
                self.win.setProperty("quitting", False)
                self.quits = QSignalSpy(self.engine, SIGNAL("quit()"))
                asked = QSignalSpy(ring, SIGNAL("quitAsked()"))

    def test_window_close_still_returns_to_ring(self) -> None:
        for state in ("reader", "full"):
            with self.subTest(state=state):
                self.go(state)
                self.win.close()                                      # Alt+F4 / the title bar close
                wait_until(lambda: self.win.property("shellState") == "ring", CHECK_FLOOR_MS)
                self.assertEqual("ring", self.win.property("shellState"))
                self.assertTrue(self.win.isVisible())
                self.assertFalse(self.win.property("quitting"))
                self.assertEqual(0, self.quits.count())


if __name__ == "__main__":
    unittest.main()
