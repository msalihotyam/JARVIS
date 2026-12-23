"""PPQML1: the window's two file dialogs hand back the link the user picked, not the file behind it.

Offscreen, a fake service and a memory store: no dialog is opened, no file is read, no network."""
import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_CONTROLS_STYLE", "Basic")

from PySide6.QtCore import QObject  # noqa: E402
from PySide6.QtGui import QGuiApplication  # noqa: E402
from PySide6.QtQml import QQmlApplicationEngine, QQmlExpression, qmlContext  # noqa: E402

from jarvis.face import port, shell  # noqa: E402
from tests.test_face_view import row, vm  # noqa: E402

_APP = QGuiApplication.instance() or QGuiApplication([])
DONT_RESOLVE_SYMLINKS = 0x02  # QFileDialogOptions::DontResolveSymlinks, the value behind the QML name


class DialogLinkTests(unittest.TestCase):
    def setUp(self):
        self.engine = QQmlApplicationEngine()
        service = port.FakeService(views=(vm(row(1)),))
        self.win, self.face = shell.build(self.engine, service, lambda: 0.0, shell.MemoryStore(),
                                          [(0, 0, 1920, 1040)], 1.0, sample=True)

    def tearDown(self):
        self.win.setProperty("quitting", True)
        self.win.close()
        self.engine.deleteLater()

    def test_both_dialogs_do_not_resolve_symlinks(self):
        # the export and attach checks refuse a link by its own path: a resolved path would hide it from them
        for name in ("exportDialog", "attachFileDialog"):
            with self.subTest(dialog=name):
                dialog = self.win.findChild(QObject, name)
                # read in QML: PySide has no converter for this flags type
                expr = QQmlExpression(qmlContext(dialog), dialog, "Number(options)")
                value, _undefined = expr.evaluate()
                self.assertFalse(expr.hasError(), expr.error().toString())
                self.assertEqual(value, DONT_RESOLVE_SYMLINKS)


if __name__ == "__main__":
    unittest.main()
