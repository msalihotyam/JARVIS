"""Decode a Windows MSG supplied by Qt's native event filter."""

import sys

WM_HOTKEY = 0x0312
EVENT_TYPES = (b"windows_generic_MSG", b"windows_dispatcher_MSG")


def _is_windows_event(event_type: object) -> bool:
    if isinstance(event_type, str):
        try:
            event_type = str.encode(event_type, "ascii")
        except UnicodeEncodeError:
            return False
    return isinstance(event_type, bytes) and any(
        bytes.__eq__(event_type, allowed) for allowed in EVENT_TYPES
    )


def hotkey_id(event_type: object, message: object, wparam: object) -> int | None:
    """Return the ID for a supported Qt hotkey event."""
    try:
        if (_is_windows_event(event_type) and message == WM_HOTKEY
                and isinstance(wparam, int) and not isinstance(wparam, bool)
                and 0 <= wparam <= 0xBFFF):
            return wparam
    except Exception:
        return None
    return None


def read(address: object) -> tuple[int, int] | None:
    """Read the message and wParam at a native MSG address on Windows."""
    try:
        if (sys.platform != "win32" or not isinstance(address, int)
                or isinstance(address, bool) or address <= 0):
            return None

        import ctypes.wintypes

        source = ctypes.c_void_p(address)
        if source.value != address:
            return None
        msg = ctypes.wintypes.MSG()
        # A checked copy handles unreadable addresses without dereferencing them in Python.
        current_process = ctypes.wintypes.HANDLE(-1)
        read_memory = ctypes.WinDLL("kernel32").ReadProcessMemory
        if read_memory(current_process, source, ctypes.byref(msg),
                       ctypes.c_size_t(ctypes.sizeof(msg)), None):
            return msg.message, msg.wParam
    except Exception:
        return None
    return None


def from_native(event_type: object, address: object) -> int | None:
    """Decode a native hotkey event after checking its Qt event type."""
    if not _is_windows_event(event_type):
        return None
    fields = read(address)
    if fields is None:
        return None
    return hotkey_id(event_type, *fields)
