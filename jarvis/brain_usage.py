"""BRAINUSAGE1: one int-only usage line per brain CLI run, appended to <service root>/talk/state/brain_usage.jsonl.

A line is exactly {"t", "in", "out", "cache_w", "cache_r", "packet_chars", "spawn_ms", "init_ms", "tool_ms",
"first_out_ms", "total_ms", "ok", "rc", "sub", "turns", "err", "gap_s", "warm"}: epoch seconds, the four token counts of the CLI
result event, the packet length in characters, the cold-start split in ms from just before the CLI start (BRAINWARM1:
start returned, init event, tool server connected, first assistant event, end), whether the ask gave a reply and
(BRAINDIAG1) why not: the CLI exit code (-1 unknown), the result event's subtype as one of SUBTYPES / "other" /
"none", its num_turns (0..MAX_TURNS, else -1) and its is_error as "false" / "true" / "other" / "none", then
(WARMTTL1) gap_s, whole seconds from the previous line's t (that turn's end) to this turn's start (t - total_ms), or
null when there is no readable previous line, total_ms is unknown or the gap would be negative, and warm: the run was
started with --resume, whatever its end. A resume that ends without a reply is run again fresh, so that ask has two
lines, true then false; a timeout, a cancel or a CLI limit is not run again. One face brain writes this file, so the
previous line is this brain's previous run. No text, id, path, model output or tool name is ever written (K27: the
CLI JSON itself never reaches disk; sub and err are only these fixed words). A count that is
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
DIAG_KEYS = ("rc", "sub", "turns", "err")  # BRAINDIAG1
KEYS = ("t", "in", "out", "cache_w", "cache_r", "packet_chars", *TIMING_KEYS, "ok", *DIAG_KEYS, "gap_s", "warm")
NO_TIMINGS = (-1,) * len(TIMING_KEYS)
SUBTYPES = ("success", "error_max_turns", "error_max_budget_usd", "error_during_execution")
SUB_WORDS = (*SUBTYPES, "other", "none")
ERR_WORDS = ("false", "true", "other", "none")
MAX_TURNS = 10_000
NO_DIAG = (-1, "none", -1, "none")
MAX_COUNT = 2**63 - 1
MIN_RC = -(2**63)  # a Windows exit code read as signed, or a POSIX -signal, is still an exit code
PREV_BYTES = 4096  # WARMTTL1: one line is ~400 bytes; the previous line is read from at most this tail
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


def _diag(diag):
    """(rc, sub, turns, err) with each value an int in range or one of the fixed words; anything else is unknown."""
    if not isinstance(diag, tuple) or len(diag) != len(DIAG_KEYS):
        diag = NO_DIAG
    rc, sub, turns, err = diag
    return (rc if type(rc) is int and MIN_RC <= rc <= MAX_COUNT else -1,
            sub if type(sub) is str and sub in SUB_WORDS else "none",
            turns if type(turns) is int and 0 <= turns <= MAX_TURNS else -1,
            err if type(err) is str and err in ERR_WORDS else "none")


def line(counts, packet_chars, ok, now, timings=NO_TIMINGS, diag=NO_DIAG, gap_s=None, warm=False):
    """The JSON line (bytes, newline-terminated) for one CLI run; every value is an int, a bool, null or a fixed word."""
    if not isinstance(counts, tuple) or len(counts) != 4:
        counts = (-1, -1, -1, -1)
    if not isinstance(timings, tuple) or len(timings) != len(TIMING_KEYS):
        timings = NO_TIMINGS
    t = int(now) if type(now) in (int, float) and 0 <= now <= MAX_COUNT else -1  # NaN and inf fail the range
    values = (t, *(_count(c) for c in counts), _count(packet_chars), *(_count(v) for v in timings), ok is True,
              *_diag(diag), gap_s if type(gap_s) is int and 0 <= gap_s <= MAX_COUNT else None, warm is True)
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


def _prev_t(path):
    """The t of the file's last complete line, or None; a bounded byte-level read of the tail, never raises."""
    try:
        size = os.lstat(path).st_size
        with open(path, "rb") as f:
            f.seek(max(0, size - PREV_BYTES))
            tail = f.read(PREV_BYTES)
        lines = tail.split(b"\n")
        if len(lines) < 2 or lines[-1] or (size > PREV_BYTES and len(lines) < 3):  # torn last or only line: unknown
            return None
        row = json.loads(lines[-2].decode("ascii"))
        t = row.get("t") if isinstance(row, dict) else None
        return t if type(t) is int and 0 <= t <= MAX_COUNT else None
    except (OSError, ValueError, RecursionError):
        return None


def _gap(path, now, timings):
    """Whole seconds from the previous turn's end to this turn's start, or None (first turn or unknown)."""
    total_ms = timings[-1] if isinstance(timings, tuple) and len(timings) == len(TIMING_KEYS) else -1
    if type(now) not in (int, float) or not 0 <= now <= MAX_COUNT or _count(total_ms) < 0:
        return None
    prev = _prev_t(path)
    gap = None if prev is None else int(now - total_ms / 1000 - prev)
    return gap if gap is not None and gap >= 0 else None


def save(service_root, counts, packet_chars, ok, clock=None, timings=NO_TIMINGS, diag=NO_DIAG, warm=False):
    """Append one usage line. Returns True when written, False on any failure; never raises."""
    try:
        now = (clock or time.time)()
        folder = Path(str(service_root), *PATH[:-1])
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / PATH[-1]
        with _LOCK:
            if not _regular_or_absent(path):
                return False
            if path.exists() and os.lstat(path).st_size >= CAP_BYTES:
                _trim(path)
            data = line(counts, packet_chars, ok, now, timings, diag, _gap(path, now, timings), warm)
            with open(path, "ab") as f:
                f.write(data)
        return True
    except Exception:  # noqa: BLE001 - usage is telemetry: a failure must never fail the ask
        return False
