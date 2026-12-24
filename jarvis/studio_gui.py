"""One Qt GUI application for a process that has none, so that text gets real fonts.

Writing a PDF needs a QGuiApplication: without one, or on a platform without font families,
the file is made but its text is lost. ensure_app() returns the one application of the
process or a typed refusal; it never raises. Qt is imported only when it is asked for.
No window is made, no environment variable is written here and no process is started.
"""

import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

NOT_MAIN_THREAD = "gui_not_main_thread"
QT_MISSING = "gui_qt_missing"
NOT_GUI_APP = "gui_other_app"  # a console-only Qt application runs already; Qt allows one per process
NO_PLATFORM = "gui_no_platform"
NO_FONTS = "gui_no_fonts"
FAILED = "gui_failed"

# the argument wins over an inherited QT_QPA_PLATFORM; "offscreen" would have no fonts
_ARGV = ("jarvis", "-platform", "windows")
_PLUGIN = "platforms/qwindows.dll"  # what Qt loads for it, in one of its library folders

_app: Any = None  # keeps the application alive: Qt ends it when the last Python reference goes


@dataclass(frozen=True)
class Refused:
    reason: str


def ensure_app() -> Any:
    """The running QGuiApplication, or a new one, or Refused. Call it on the main thread."""
    global _app
    if threading.current_thread() is not threading.main_thread():
        return Refused(NOT_MAIN_THREAD)
    try:
        from PySide6 import QtGui
    except Exception:  # missing, or installed but broken
        return Refused(QT_MISSING)
    try:
        app = QtGui.QGuiApplication.instance()
        if app is None:
            if sys.platform != "win32":  # Qt aborts the process on an unknown platform name
                return Refused(NO_PLATFORM)
            folders = QtGui.QGuiApplication.libraryPaths()
            if not any((Path(folder) / _PLUGIN).is_file() for folder in folders):  # nor can it go on without this
                return Refused(NO_PLATFORM)
            app = _app = QtGui.QGuiApplication(list(_ARGV))
        if not isinstance(app, QtGui.QGuiApplication):
            return Refused(NOT_GUI_APP)
        if not app.thread().isCurrentThread():  # made earlier on some other thread
            return Refused(NOT_MAIN_THREAD)
        if not QtGui.QFontDatabase.families():
            return Refused(NO_FONTS)
        return app
    except Exception:
        return Refused(FAILED)
