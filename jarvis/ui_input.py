"""INPUT1: paced click / type / key for the computer-use loop.

Pure module, wired later. Input never fights the user and never runs away:
- at least MIN_GAP_S between two actions;
- if the user gave input in the last YIELD_S, wait (re-reading) until they stop;
- at most MAX_ACTIONS actions per Input (one Input per job), then Refused("cap");
- one action at a time per Input: a call during another one is Refused("busy"), never queued;
- every bad argument or injected failure is a typed Refused; nothing raises.

Everything is injected (sender, idle reader, screen metrics, clock, sleep). The real
sender and idle reader are send_input / last_input_ms below, the only ctypes users of
those two Win32 calls in jarvis/ (tests check this by AST and never call them).
"""

from __future__ import annotations

import ctypes
import unicodedata
from dataclasses import dataclass
from typing import Callable

MIN_GAP_S = 0.3
YIELD_S = 5.0
MAX_ACTIONS = 60
MAX_TEXT_BYTES = 4096
MAX_SCREEN = 65536  # SendInput has 65536 absolute steps per axis, more pixels cannot be told apart
# Our own SendInput resets the idle tick too; input no later than this after our send is ours.
# shortcut: a real user input inside this window counts as ours, upgrade to a low-level hook flag if it matters.
OWN_INPUT_S = 0.05

MOUSE, KEYBOARD = 0, 1
MOVE, LEFTDOWN, LEFTUP, VIRTUALDESK, ABSOLUTE = 0x0001, 0x0002, 0x0004, 0x4000, 0x8000
KEYUP, UNICODE = 0x0002, 0x0004

KEYS = {
    "enter": 0x0D, "tab": 0x09, "escape": 0x1B, "backspace": 0x08, "delete": 0x2E,
    "space": 0x20, "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
    "home": 0x24, "end": 0x23, "pageup": 0x21, "pagedown": 0x22,
}

# One event = (MOUSE, dx, dy, flags) or (KEYBOARD, vk, scan, flags); the sender returns how many it inserted.
Event = tuple[int, int, int, int]


@dataclass(frozen=True)
class Refused:
    reason: str


def _int(value) -> bool:
    return type(value) is int


def _time(value) -> bool:
    """A clock read the pacing math can use: int or finite float within 2**53 (NaN fails the compare)."""
    return type(value) in (int, float) and -2**53 <= value <= 2**53


class Input:
    def __init__(self, sender: Callable[[tuple[Event, ...]], int], last_input_ms: Callable[[], int],
                 clock: Callable[[], float], sleep: Callable[[float], None],
                 metrics: Callable[[], tuple[int, int, int, int]]) -> None:
        self._sender = sender
        self._idle_ms = last_input_ms
        self._clock = clock
        self._sleep = sleep
        self._metrics = metrics
        self._count = 0
        self._sent_at: float | None = None
        self._free = [True]  # the one token an action holds while it runs

    def click(self, x, y) -> Refused | None:
        return self._alone(self._click, x, y)

    def type_text(self, text) -> Refused | None:
        return self._alone(self._type_text, text)

    def key(self, name) -> Refused | None:
        return self._alone(self._key, name)

    def _alone(self, action, *args) -> Refused | None:
        """Run one action from cap check through send; a second caller is refused at once, never queued."""
        try:
            token = self._free.pop()  # atomic, so only one caller gets it
        except IndexError:
            return Refused("busy")
        try:
            return action(*args)
        finally:
            self._free.append(token)

    def _click(self, x, y) -> Refused | None:
        if self._count >= MAX_ACTIONS:
            return Refused("cap")
        try:
            left, top, width, height = self._metrics()
        except Exception:
            return Refused("metrics")
        if not all(map(_int, (left, top, width, height))) \
                or not (0 < width <= MAX_SCREEN and 0 < height <= MAX_SCREEN):
            return Refused("metrics")
        if not (_int(x) and _int(y)) or not (left <= x < left + width and top <= y < top + height):
            return Refused("coordinates")
        dx = -(-(x - left) * 65535 // max(width - 1, 1))  # ceil: maps back to x
        dy = -(-(y - top) * 65535 // max(height - 1, 1))
        where = MOVE | ABSOLUTE | VIRTUALDESK
        return self._act(((MOUSE, dx, dy, where), (MOUSE, dx, dy, where | LEFTDOWN), (MOUSE, dx, dy, where | LEFTUP)))

    def _type_text(self, text) -> Refused | None:
        if self._count >= MAX_ACTIONS:
            return Refused("cap")
        if type(text) is not str or not text:
            return Refused("text")
        try:
            data = text.encode("utf-8")
        except UnicodeEncodeError:  # lone surrogate
            return Refused("text")
        if len(data) > MAX_TEXT_BYTES:
            return Refused("text_size")
        if any(unicodedata.category(c) == "Cc" and c not in "\t\n" for c in text):
            return Refused("control")
        events: list[Event] = []
        for c in text:
            if c in "\t\n":
                vk = KEYS["tab" if c == "\t" else "enter"]
                events += [(KEYBOARD, vk, 0, 0), (KEYBOARD, vk, 0, KEYUP)]
                continue
            raw = c.encode("utf-16-le")
            for i in range(0, len(raw), 2):  # astral chars go as two surrogate units
                unit = int.from_bytes(raw[i:i + 2], "little")
                events += [(KEYBOARD, 0, unit, UNICODE), (KEYBOARD, 0, unit, UNICODE | KEYUP)]
        return self._act(tuple(events))

    def _key(self, name) -> Refused | None:
        if self._count >= MAX_ACTIONS:
            return Refused("cap")
        vk = KEYS.get(name) if type(name) is str else None
        if vk is None:
            return Refused("key")
        return self._act(((KEYBOARD, vk, 0, 0), (KEYBOARD, vk, 0, KEYUP)))

    def _wait(self) -> Refused | float:
        """Sleep out the action gap and any recent user input; re-read after every sleep. Returns the last clock read."""
        while True:
            try:
                now = self._clock()
                idle_ms = self._idle_ms()
            except Exception:
                return Refused("idle")
            # the real reader wraps at 2**32 ms; anything outside these bounds would overflow the float math below
            if not _int(idle_ms) or not 0 <= idle_ms <= 2**32 or not _time(now):
                return Refused("idle")
            idle = idle_ms / 1000
            wait = 0.0 if self._sent_at is None else self._sent_at + MIN_GAP_S - now
            own = self._sent_at is not None and now - idle <= self._sent_at + OWN_INPUT_S
            if not own:
                wait = max(wait, YIELD_S - idle)
            if wait <= 0:
                return now
            try:
                self._sleep(wait)
            except Exception:
                return Refused("sleep")

    def _act(self, events: tuple[Event, ...]) -> Refused | None:
        now = self._wait()
        if isinstance(now, Refused):
            return now
        self._count += 1  # a failed send may still have landed in part, so it counts
        try:
            sent = self._sender(events)
        except Exception:
            sent = None
        try:
            after = self._clock()
        except Exception:
            after = None
        if not _time(after):
            self._sent_at = now  # the send happened: keep the gap from the last good read
            return Refused("idle")
        self._sent_at = after
        if not _int(sent) or sent != len(events):
            return Refused("sender")
        return None


def send_input(events: tuple[Event, ...]) -> int:
    """The real sender: user32 SendInput; returns how many events Windows inserted (0 on any failure)."""
    try:
        class Mouse(ctypes.Structure):
            _fields_ = [("dx", ctypes.c_long), ("dy", ctypes.c_long), ("data", ctypes.c_ulong),
                        ("flags", ctypes.c_ulong), ("time", ctypes.c_ulong), ("extra", ctypes.c_size_t)]

        class Keyboard(ctypes.Structure):
            _fields_ = [("vk", ctypes.c_ushort), ("scan", ctypes.c_ushort), ("flags", ctypes.c_ulong),
                        ("time", ctypes.c_ulong), ("extra", ctypes.c_size_t)]

        class Union(ctypes.Union):
            _fields_ = [("mi", Mouse), ("ki", Keyboard)]

        class Record(ctypes.Structure):
            _fields_ = [("type", ctypes.c_ulong), ("u", Union)]

        records = (Record * len(events))()
        for record, (kind, a, b, flags) in zip(records, events):
            record.type = kind
            if kind == MOUSE:
                record.u.mi = Mouse(a, b, 0, flags, 0, 0)
            else:
                record.u.ki = Keyboard(a, b, flags, 0, 0)
        return int(ctypes.windll.user32.SendInput(len(events), records, ctypes.sizeof(Record)))
    except Exception:  # no windll off Windows, bad event shape
        return 0


def last_input_ms() -> int | None:
    """The real idle reader: milliseconds since the last input of this session (None when unreadable)."""
    try:
        class LastInput(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

        info = LastInput(cbSize=ctypes.sizeof(LastInput))
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
            return None
        tick = ctypes.windll.kernel32.GetTickCount() & 0xFFFFFFFF
        return (tick - info.dwTime) & 0xFFFFFFFF  # both wrap at 2**32 ms
    except Exception:  # no windll off Windows
        return None
