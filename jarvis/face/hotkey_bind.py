"""Bind the one talk key to the window: one registration, one native filter, one toggle.

attach() registers TALK_KEY through hotkey.HotKey and installs one Qt native event
filter that decodes WM_HOTKEY through hotkey_msg. The filter never consumes a
message. A key held by another program is quiet: one log line, the button still works.
"""

from __future__ import annotations

import logging
import sys
from dataclasses import dataclass

from PySide6.QtCore import QAbstractNativeEventFilter, QByteArray

from jarvis.face import hotkey, hotkey_msg

TALK_KEY = "Delete"  # K22: the single source of the talk key; changing it is this line
NOTE_TAKEN = f"Kısayol kullanılamıyor ({TALK_KEY} başka programda)"

_LOG = logging.getLogger(__name__)
_BOUND: dict[int, Binding] = {}


@dataclass(frozen=True)
class Refused:
    reason: str


def _address(message: object) -> int | None:
    if isinstance(message, (str, bytes, bytearray, float)):
        return None
    return message if isinstance(message, int) else int(message)  # Qt passes a VoidPtr


class _Filter(QAbstractNativeEventFilter):
    def __init__(self, key: hotkey.HotKey) -> None:
        super().__init__()
        self._key = key

    def nativeEventFilter(self, eventType: object, message: object) -> tuple[bool, int]:  # noqa: N802,N803 - Qt API
        try:
            if isinstance(eventType, QByteArray):
                eventType = eventType.data()
            ident = hotkey_msg.from_native(eventType, _address(message))
            if ident is not None:
                self._key.on_message(ident)
        except Exception:  # nosec B110 - a native callback must never raise; the message still passes
            pass
        return False, 0


class Binding:
    def __init__(self, app: object, key: hotkey.HotKey | None = None) -> None:
        self._app = app
        self._key = key
        self._filter: _Filter | None = None
        self._on_quit = False

    @property
    def state(self) -> hotkey.State:
        return "off" if self._key is None else self._key.state

    @property
    def note(self) -> str:
        return NOTE_TAKEN if self.state == "taken" else ""

    def detach(self) -> None:
        """Unregister the key and remove the filter; safe to call any number of times."""
        try:
            if self._key is not None:
                self._key.close()
        except Exception:  # nosec B110 - HotKey.close swallows OS errors itself
            pass
        try:
            if self._filter is not None:
                self._app.removeNativeEventFilter(self._filter)
        except Exception:  # nosec B110 - the app may already be gone at quit
            pass
        self._filter = None
        try:
            if self._on_quit:
                self._app.aboutToQuit.disconnect(self.detach)
        except Exception:  # nosec B110 - the app may already be gone at quit
            pass
        self._on_quit = False
        if _BOUND.get(id(self._app)) is self:
            del _BOUND[id(self._app)]


def _os_pair(os: object) -> tuple[hotkey.Register, hotkey.Unregister] | hotkey.Refusal | Refused:
    if os is None:
        os = hotkey.default_os()
    if isinstance(os, hotkey.Refusal):
        return os
    if type(os) is tuple and len(os) == 2 and all(callable(f) for f in os):
        return os
    return Refused("Kısayol işlevleri geçersiz.")


def attach(app: object, on_toggle: object, os: object = None) -> Binding | Refused:
    """Bind TALK_KEY on app; a second attach returns the live binding, never a second registration."""
    binding = None
    try:
        existing = _BOUND.get(id(app))
        if existing is not None and existing._app is app:
            return existing
        if not (all(callable(getattr(app, name, None))
                    for name in ("installNativeEventFilter", "removeNativeEventFilter"))
                and callable(getattr(getattr(app, "aboutToQuit", None), "connect", None))):
            return Refused("Uygulama yerel olay süzgeci desteklemiyor.")
        if not callable(on_toggle):
            return Refused("Konuşma geçişi çağrılabilir değil.")
        pair = _os_pair(os)
        if isinstance(pair, Refused):
            return pair
        if isinstance(pair, hotkey.Refusal) or sys.platform != "win32":
            binding = Binding(app)
        else:
            key = hotkey.HotKey(pair[0], pair[1], on_toggle)
            binding = Binding(app, key)
            status = key.apply(TALK_KEY)
            if status.state == "active":
                binding._filter = _Filter(key)
                app.installNativeEventFilter(binding._filter)
                app.aboutToQuit.connect(binding.detach)
                binding._on_quit = True
            elif status.state == "taken":
                _LOG.warning("talk key %s is held by another program; the button still works", TALK_KEY)
        _BOUND[id(app)] = binding
        return binding
    except Exception:
        if binding is not None:  # a failure after registration must not leave the key or filter alive
            binding.detach()
            if binding.state != "off":  # the OS kept the key: a retry gets this binding to detach, never a second registration
                _BOUND[id(app)] = binding
        return Refused("Konuşma kısayolu bağlanamadı.")
