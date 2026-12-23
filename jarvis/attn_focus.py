# pyright: strict
"""E3FOCUS1: is Salih present, away or in a meeting? Read-only, not wired.

The attention ladder (design decision C11) needs to know where an alert may go.

- Every signal is an injected callable (FocusCalls). A call that raises, or
  answers with anything but the exact type, makes the focus UNKNOWN with a
  reason code. A failed read is never taken for "away".
- locked -> AWAY. Fullscreen or presentation -> MEETING, also without input
  (it stands for a meeting; the microphone of another app is not read).
- No input for IDLE_LIMIT_MS and no command from any JARVIS window for as long
  -> AWAY, else PRESENT. The command age counts because Salih may be working on
  the other PC. A locked PC is AWAY even then.
- idle_ms is meant to be ui_input.last_input_ms. read_locked and
  read_notification_state are the two readers of this module; both answer None
  when Windows gives no clear answer.
- No window title, process name or user name is read, and reasons are fixed
  codes, so no private text can leave this module.
"""

from __future__ import annotations

import ctypes
import struct
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from jarvis.attn_plan import AWAY, MEETING, PRESENT, UNKNOWN

IDLE_LIMIT_MS = 5 * 60 * 1000

# QUERY_USER_NOTIFICATION_STATE (shellapi.h)
QUNS_NOT_PRESENT = 1  # screen saver, lock screen or another user's session
QUNS_FULLSCREEN = (2, 3, 4)  # busy (fullscreen app), Direct3D fullscreen, presentation mode
QUNS_NORMAL = (5, 6)  # accepts notifications, quiet time
# 7 (a Store app is running) does not say whether it is fullscreen: UNKNOWN.

# WTSQuerySessionInformationW (wtsapi32.h)
_CURRENT_SESSION = 0xFFFFFFFF
_SESSION_INFO_EX = 25
_LOCK_FLAGS = {0: True, 1: False}  # WTS_SESSIONSTATE_LOCK / _UNLOCK; 0xFFFFFFFF is unknown
_HEAD = struct.Struct("<I4xI4xI")  # Level, SessionId, (SessionState), SessionFlags; names follow it


@dataclass(frozen=True)
class FocusCalls:
    idle_ms: Callable[[], int | None]  # since the last keyboard or mouse input on this PC
    locked: Callable[[], bool | None]
    notification_state: Callable[[], int | None]
    command_age_ms: Callable[[], int | None]  # since the last command from any JARVIS window


@dataclass(frozen=True)
class Focus:
    state: str  # one of the words of attn_plan.FOCUS
    reason: str  # a fixed code


def _call(reader: Callable[[], object]) -> object:
    try:
        return reader()
    except Exception:  # a failed read is unknown; its text may be private
        return None


def _ms(reader: Callable[[], object]) -> int | None:
    value = _call(reader)
    return value if type(value) is int and value >= 0 else None


def read_focus(calls: FocusCalls) -> Focus:
    """The focus now. Never raises on a bad reader or a bad answer."""
    if type(calls) is not FocusCalls:
        return Focus(UNKNOWN, "bad_calls")
    locked = _call(calls.locked)
    if type(locked) is not bool:
        return Focus(UNKNOWN, "lock_unreadable")
    if locked:
        return Focus(AWAY, "locked")
    screen = _call(calls.notification_state)
    if type(screen) is not int or screen not in (QUNS_NOT_PRESENT, *QUNS_FULLSCREEN, *QUNS_NORMAL):
        return Focus(UNKNOWN, "screen_unreadable")
    if screen in QUNS_FULLSCREEN:
        return Focus(MEETING, "fullscreen")
    idle = _ms(calls.idle_ms)
    if idle is None:
        return Focus(UNKNOWN, "idle_unreadable")
    if idle < IDLE_LIMIT_MS and screen != QUNS_NOT_PRESENT:
        return Focus(PRESENT, "input")
    age = _ms(calls.command_age_ms)
    if age is None:
        return Focus(UNKNOWN, "command_unreadable")
    if age < IDLE_LIMIT_MS:
        return Focus(PRESENT, "command")
    return Focus(AWAY, "idle")


def _dll(name: str) -> Any:
    return ctypes.WinDLL(name)  # a private handle: argtypes set here reach no other module


def read_locked(api: Any = None) -> bool | None:
    """Whether this Windows session is locked; None when unreadable. api: a fake wtsapi32 in tests."""
    try:
        dll = _dll("wtsapi32") if api is None else api
        query, free = dll.WTSQuerySessionInformationW, dll.WTSFreeMemory
        query.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int,
                          ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_uint32)]
        query.restype = ctypes.c_int
        free.argtypes, free.restype = [ctypes.c_void_p], None
        data, size = ctypes.c_void_p(), ctypes.c_uint32()
        if not query(None, _CURRENT_SESSION, _SESSION_INFO_EX, ctypes.byref(data), ctypes.byref(size)):
            return None
        if not data.value:
            return None
        try:
            if size.value < _HEAD.size:
                return None
            level, session, flags = _HEAD.unpack(ctypes.string_at(data.value, _HEAD.size))
        finally:
            free(data)
        if level != 1 or session == 0:  # session 0 is a Windows service: nobody sits there
            return None
        return _LOCK_FLAGS.get(flags)
    except Exception:  # no such DLL or function: unreadable
        return None


def read_notification_state(api: Any = None) -> int | None:
    """The QUNS_* number of this session; None when unreadable. api: a fake shell32 in tests."""
    try:
        dll = _dll("shell32") if api is None else api
        query = dll.SHQueryUserNotificationState
        query.argtypes, query.restype = [ctypes.POINTER(ctypes.c_int)], ctypes.c_int32
        state = ctypes.c_int()
        if query(ctypes.byref(state)) != 0:  # not S_OK
            return None
        return state.value
    except Exception:  # no such DLL or function: unreadable
        return None
