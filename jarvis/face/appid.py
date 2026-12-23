"""APPID1: the one Windows taskbar identity of JARVIS (Salih 19 Dec 15:06).

Windows groups windows by AppUserModelID; without one every python window shares an icon. The shell sets APP_ID
for its process before its first window, and every shortcut scripts/jarvis_ctl.py writes carries the same id.
"""
from __future__ import annotations

import sys
from dataclasses import dataclass

APP_ID = "Salih.JARVIS"


@dataclass(frozen=True)
class Refused:
    reason: str


def _windows_call(app_id: str) -> int:
    import ctypes  # lazy: nothing here is needed off Windows
    fn = ctypes.WinDLL("shell32").SetCurrentProcessExplicitAppUserModelID
    fn.argtypes, fn.restype = [ctypes.c_wchar_p], ctypes.c_long
    return fn(app_id)


def set_process_id(call=None, platform=None):
    """Give this process APP_ID. None when set, else Refused; never raises, no Windows call off Windows."""
    if (sys.platform if platform is None else platform) != "win32":
        return Refused("not windows")
    try:
        result = (_windows_call if call is None else call)(APP_ID)
    except Exception as exc:
        return Refused(type(exc).__name__)
    if result != 0:  # S_OK is the only success
        return Refused(f"result {result}")
    return None
