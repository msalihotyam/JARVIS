"""BRAINUSAGE1: one int-only usage line per brain ask, appended to <service root>/talk/state/brain_usage.jsonl.

A line is exactly {"t", "in", "out", "cache_w", "cache_r", "packet_chars", "spawn_ms", "init_ms", "tool_ms",
"first_out_ms", "total_ms", "ok"}: epoch seconds, the four token counts of the CLI result event, the packet length
in characters, the cold-start split in ms from just before the CLI start (BRAINWARM1: start returned, init event,
tool server connected, first assistant event, end) and whether the ask gave a reply. No text, id,
path, model output or tool name is ever written (K27: the CLI JSON itself never reaches disk). A count that is
missing or not a non-negative int is -1, never guessed.

Size cap, rule "tail-keep-1MB-at-2MB": when the file has reached CAP_BYTES before an append, only its newest
KEEP_BYTES are read (one bounded read, whatever the file size), the torn first line is dropped, and the rest
replaces the file through a .part file and os.replace. The file never grows past CAP_BYTES plus one line.

The writer never raises: a failure returns False and the ask goes on unaffected.
"""
import json
import os
import stat
import threading
import time
from pathlib import Path

PATH = ("talk", "state", "brain_usage.jsonl")
CAP_BYTES = 2_000_000
KEEP_BYTES = CAP_BYTES // 2
TIMING_KEYS = ("spawn_ms", "init_ms", "tool_ms", "first_out_ms", "total_ms")
KEYS = ("t", "in", "out", "cache_w", "cache_r", "packet_chars", *TIMING_KEYS, "ok")
NO_TIMINGS = (-1,) * len(TIMING_KEYS)
MAX_COUNT = 2**63 - 1
# shortcut: serializes writers in this process only; a second process may lose a line, add a file lock if that matters.
_LOCK = threading.Lock()


def _count(value):
    return value if type(value) is int and 0 <= value <= MAX_COUNT else -1


def _regular_or_absent(path):
    """True for a regular file or nothing; a link, junction, folder or device is refused."""
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        return True
    return stat.S_ISREG(mode) and not stat.S_ISLNK(mode)


def line(counts, packet_chars, ok, now, timings=NO_TIMINGS):
    """The JSON line (bytes, newline-terminated) for one ask; every value is an int or a bool."""
    if not isinstance(counts, tuple) or len(counts) != 4:
        counts = (-1, -1, -1, -1)
    if not isinstance(timings, tuple) or len(timings) != len(TIMING_KEYS):
        timings = NO_TIMINGS
    t = int(now) if type(now) in (int, float) and 0 <= now <= MAX_COUNT else -1  # NaN and inf fail the range
    values = (t, *(_count(c) for c in counts), _count(packet_chars), *(_count(v) for v in timings), ok is True)
    return (json.dumps(dict(zip(KEYS, values)), separators=(",", ":")) + "\n").encode("ascii")


def _trim(path):
    """Keep the newest KEEP_BYTES of a file that reached CAP_BYTES; the torn first line is dropped."""
    part = path.with_name(path.name + ".part")
    if not _regular_or_absent(part):
        raise OSError("brain usage .part is not a regular file")
    with open(path, "rb") as f:
        f.seek(-KEEP_BYTES, os.SEEK_END)
        tail = f.read(KEEP_BYTES)
    tail = tail[tail.find(b"\n") + 1:]  # -1 + 1 = 0 only if no newline: then drop it all
    if b"\n" not in tail:
        tail = b""
    with open(part, "wb") as f:
        f.write(tail)
    os.replace(part, path)


def save(service_root, counts, packet_chars, ok, clock=None, timings=NO_TIMINGS):
    """Append one usage line. Returns True when written, False on any failure; never raises."""
    try:
        data = line(counts, packet_chars, ok, (clock or time.time)(), timings)
        folder = Path(str(service_root), *PATH[:-1])
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / PATH[-1]
        with _LOCK:
            if not _regular_or_absent(path):
                return False
            if path.exists() and os.lstat(path).st_size >= CAP_BYTES:
                _trim(path)
            with open(path, "ab") as f:
                f.write(data)
        return True
    except Exception:  # noqa: BLE001 - usage is telemetry: a failure must never fail the ask
        return False
