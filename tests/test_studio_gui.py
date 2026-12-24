"""studio_gui: one Qt GUI application with fonts, on the main thread, without a window.

Qt allows one application per process and the test process may hold one already, so every
test that needs a real one runs a short script in its own Python process.
"""

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

from jarvis import studio_gui
from jarvis.studio_gui import Refused

ROOT = Path(__file__).resolve().parents[1]
TURKISH = "Işık çağrı ÖĞÜŞİ deneme"

HEAD = """
import gc, json, sys
from jarvis import studio_gui
from jarvis.studio_gui import ensure_app
def out(value):
    sys.stdout.write(json.dumps(value))
"""


def child(body, platform=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("QT_")}
    env["PYTHONPATH"] = str(ROOT)
    env["PYTHONUTF8"] = "1"
    if platform:
        env["QT_QPA_PLATFORM"] = platform
    done = subprocess.run(
        [sys.executable, "-c", HEAD + body], cwd=ROOT, env=env, capture_output=True,
        encoding="utf-8", timeout=120, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if done.returncode:
        raise AssertionError(f"child ended with {done.returncode}: {done.stderr[-2000:]}")
    return json.loads(done.stdout)


def fake_qt(running=None, families=("Arial",), current=True, fail=None, folders=None):
    """A stand-in PySide6 whose QGuiApplication records how it was made."""
    if folders is None:
        folders = [str(Path(importlib.util.find_spec("PySide6").origin).parent / "plugins")]

    class App:
        made = []

        def __init__(self, argv):
            if fail:
                raise fail
            App.made.append(argv)

        def thread(self):
            return types.SimpleNamespace(isCurrentThread=lambda: current)

        @staticmethod
        def instance():
            return App.running

        @staticmethod
        def libraryPaths():
            return folders

    App.running = App.__new__(App) if running == "gui" else running
    gui = types.ModuleType("PySide6.QtGui")
    gui.QGuiApplication = App
    gui.QFontDatabase = types.SimpleNamespace(families=lambda: list(families))
    package = types.ModuleType("PySide6")
    package.QtGui = gui
    return App, mock.patch.dict(sys.modules, {"PySide6": package, "PySide6.QtGui": gui})


class RefusalTests(unittest.TestCase):
    def setUp(self):
        keep = mock.patch.object(studio_gui, "_app", None)
        keep.start()
        self.addCleanup(keep.stop)

    def test_call_from_another_thread_refused(self):
        app, qt = fake_qt()
        got = []
        with qt:
            worker = threading.Thread(target=lambda: got.append(studio_gui.ensure_app()))
            worker.start()
            worker.join()
        self.assertEqual(got, [Refused(studio_gui.NOT_MAIN_THREAD)])
        self.assertEqual(app.made, [])

    def test_pyside6_missing_refused(self):
        with mock.patch.dict(sys.modules, {"PySide6": None}):
            self.assertEqual(studio_gui.ensure_app(), Refused(studio_gui.QT_MISSING))

    def test_running_app_of_another_thread_refused(self):
        _, qt = fake_qt(running="gui", current=False)
        with qt:
            self.assertEqual(studio_gui.ensure_app(), Refused(studio_gui.NOT_MAIN_THREAD))

    def test_other_system_refused_before_qt_can_abort(self):
        app, qt = fake_qt()
        with qt, mock.patch.object(studio_gui.sys, "platform", "linux"):
            self.assertEqual(studio_gui.ensure_app(), Refused(studio_gui.NO_PLATFORM))
        self.assertEqual(app.made, [])

    def test_missing_windows_plugin_refused(self):
        with tempfile.TemporaryDirectory() as empty, tempfile.TemporaryDirectory() as full:
            plugin = Path(full, "platforms", "qwindows.dll")
            plugin.parent.mkdir()
            Path(empty, "platforms").mkdir()
            Path(empty, "platforms", "qminimal.dll").touch()
            for folders in ([], [empty], [empty, full]):  # full has no plugin yet
                with self.subTest(len(folders)):
                    app, qt = fake_qt(folders=folders)
                    with qt, mock.patch.object(studio_gui.sys, "platform", "win32"):
                        self.assertEqual(studio_gui.ensure_app(), Refused(studio_gui.NO_PLATFORM))
                    self.assertEqual(app.made, [])
            plugin.touch()
            app, qt = fake_qt(folders=[empty, full])
            with qt, mock.patch.object(studio_gui.sys, "platform", "win32"):
                self.assertIs(type(studio_gui.ensure_app()), app)
            self.assertEqual(len(app.made), 1)

    def test_no_font_after_creation_refused(self):
        app, qt = fake_qt(families=())
        with qt, mock.patch.object(studio_gui.sys, "platform", "win32"):
            self.assertEqual(studio_gui.ensure_app(), Refused(studio_gui.NO_FONTS))
        self.assertEqual(len(app.made), 1)

    def test_qt_error_refused(self):
        _, qt = fake_qt(fail=RuntimeError("no"))
        with qt, mock.patch.object(studio_gui.sys, "platform", "win32"):
            self.assertEqual(studio_gui.ensure_app(), Refused(studio_gui.FAILED))


class RealQtTests(unittest.TestCase):
    def test_platform_with_no_font_family_refused(self):
        got = child("""
from PySide6 import QtGui
app = QtGui.QGuiApplication(["t"])
out([app.platformName(), ensure_app().reason])
""", platform="offscreen")
        self.assertEqual(got, ["offscreen", studio_gui.NO_FONTS])

    def test_console_only_application_refused(self):
        got = child("""
from PySide6 import QtCore
app = QtCore.QCoreApplication(["t"])
out(ensure_app().reason)
""")
        self.assertEqual(got, studio_gui.NOT_GUI_APP)

    @unittest.skipUnless(sys.platform == "win32", "the Windows plugin")
    def test_missing_plugin_does_not_end_the_process(self):
        self.assertEqual(child(
            "from PySide6.QtCore import QCoreApplication\n"
            "QCoreApplication.setLibraryPaths([])\n"
            "out(ensure_app().reason)"
        ), studio_gui.NO_PLATFORM)

    def test_no_window_is_created(self):
        got = child("""
import ctypes, os
from ctypes import wintypes
app = ensure_app()
from PySide6 import QtGui
seen = []
@ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
def each(hwnd, _):
    pid = wintypes.DWORD()
    ctypes.windll.user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
    if pid.value == os.getpid() and ctypes.windll.user32.IsWindowVisible(wintypes.HWND(hwnd)):
        seen.append(hwnd)
    return True
ctypes.windll.user32.EnumWindows(each, 0)
out([app.platformName(), len(QtGui.QGuiApplication.allWindows()), len(seen)])
""")
        self.assertEqual(got, ["windows", 0, 0])

    def test_no_environment_write_and_no_subprocess(self):
        # PySide6's own import adds its folder to PATH; it is imported first, so that only
        # what ensure_app() does is seen
        got = child("""
import os
from PySide6 import QtGui
before, events = dict(os.environ), []
sys.addaudithook(lambda name, args: events.append(name) if name in (
    "os.putenv", "os.unsetenv", "subprocess.Popen", "os.system", "os.startfile",
    "os.spawn", "os.exec", "_winapi.CreateProcess") else None)
app = ensure_app()
same = dict(os.environ) == before
seen = list(events)
os.putenv("PDFGUI1_PROBE", "1")
out([isinstance(app, QtGui.QGuiApplication), same, seen, events])
""")
        self.assertEqual(got, [True, True, [], ["os.putenv"]])
        source = Path(studio_gui.__file__).read_text(encoding="utf-8")
        for word in ("os.environ", "putenv", "subprocess", "import os", "QProcess"):
            self.assertNotIn(word, source)

    def test_running_application_reused(self):
        got = child("""
from PySide6 import QtGui
mine = QtGui.QGuiApplication(["t", "-platform", "windows"])
out([ensure_app() is mine, ensure_app() is mine, studio_gui._app is None])
""")
        self.assertEqual(got, [True, True, True])

    def test_own_application_stays_alive_and_wins_over_the_environment(self):
        got = child("""
ensure_app()
gc.collect()
from PySide6 import QtGui
app = QtGui.QGuiApplication.instance()
out([app is not None and app.platformName(), ensure_app() is app])
""", platform="offscreen")
        self.assertEqual(got, ["windows", True])

    def test_import_alone_loads_no_qt(self):
        self.assertIs(child('out(any(m.startswith("PySide6") for m in sys.modules))'), False)

    def test_turkish_letters_come_back_from_a_pdf_made_with_it(self):
        got = child(f"""
app = ensure_app()
from PySide6 import QtCore, QtGui, QtPdf
buffer = QtCore.QBuffer()
buffer.open(QtCore.QIODevice.OpenModeFlag.ReadWrite)
writer = QtGui.QPdfWriter(buffer)
text = QtGui.QTextDocument()
text.setPlainText({TURKISH!r})
text.print_(writer)
del writer
buffer.seek(0)
pdf = QtPdf.QPdfDocument()
pdf.load(buffer)
out([pdf.pageCount(), pdf.getAllText(0).text().splitlines()[0]])  # the next line is the page number
""", platform="offscreen")
        self.assertEqual(got, [1, TURKISH])


if __name__ == "__main__":
    unittest.main()
