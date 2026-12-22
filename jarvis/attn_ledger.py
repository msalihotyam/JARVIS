"""E3LEDGER1: the durable record of alerts, one JSON line per event: raised (new or in place of an older alert), step
claimed, step released, seen.

Append-only: nothing here edits or removes a line that was written in full. Every write takes the lock file, rereads
and replays the whole ledger with the new record on the end, and only then appends and fsyncs. So of two callers with
the same event or the same step, one gets True. One bad line refuses the whole file: a ledger that cannot be read in
full must never look like "nothing left to see".

A step is claimed BEFORE it is sent. Release it only when the output says that nothing went out; when the output
raises, nobody knows, so the claim stays and the step is not repeated.

"<ledger>.lock" is the lock and also holds the size the ledger had after the last write, so a ledger that was deleted
or cut is refused. Keep the two files together.

The ledger holds ids and times only, never the text of an alert. Every line carries the mode; "shadow" (a step is
recorded, nothing is sent) is the only one there is. Each function takes the path; there is no default.
"""

import contextlib
import json
import os
import re
import time
from dataclasses import dataclass, field

MODE = "shadow"
TIERS = ("A", "B", "C", "D")  # C11: urgent, important, info, suggestion
STEPS = ("ring", "toast", "telegram", "voice")
MAX_N = 9999  # the repeat number of a step, from 1
# shortcut: no rotation, a full ledger refuses new records; start a new file per period when this gets close
MAX_BYTES = 4 * 1024 * 1024
_MAX_AT = 1e11  # epoch seconds; a time in milliseconds is above it
_WAIT_S = 5.0
_FLAGS = getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0) | getattr(os, "O_NOFOLLOW", 0)
_FIELDS = {
    "raised": {"event", "mode", "key", "at", "tier", "replaces"},
    "step": {"event", "mode", "key", "at", "step", "n"},
    "released": {"event", "mode", "key", "at", "step", "n"},
    "seen": {"event", "mode", "key", "at"},
}


@dataclass(frozen=True)
class Refused:
    reason: str


@dataclass
class Alert:
    """One alert as the ledger proves it. A snapshot: changing it changes nothing on disk."""

    key: str
    tier: str
    raised_at: float
    replaces: str | None = None
    state: str = "open"  # open, seen or replaced
    closed_at: float | None = None
    replaced_by: str | None = None
    steps: dict = field(default_factory=dict)  # (step, n) -> when it was claimed; a released step is not here

    @property
    def seen_after(self):
        """Seconds until seen; None when not seen, or when the clock was set back in between."""
        if self.state != "seen" or self.closed_at < self.raised_at:
            return None
        return self.closed_at - self.raised_at


class _Stop(Exception):
    """Ends a call with this reason; never leaves the module."""


def load(path):
    """{key: Alert} in the order raised (no ledger yet: empty), else Refused."""
    def run():
        name = _path(path)
        if not _there(name) and not _there(name + ".lock"):
            return {}
        with _locked(name) as lock:
            return _read(name, lock)[0]
    return _guarded(run)


def raise_alert(path, key, tier, at, replaces=None):
    """True once the alert is on disk, else Refused ("already_raised" when this key was ever raised before).

    replaces names the open alert that this one updates; the old one closes in the same line. All writers here: Refused
    is truthy, so test `is True`. "unknown" means the record may have landed; every other reason means it did not.
    """
    return _commit(path, {"event": "raised", "key": key, "at": at, "tier": tier, "replaces": replaces})


def claim_step(path, key, step, n, at):
    """True for the one caller that may now send repeat n of this step of an open alert, else Refused."""
    return _commit(path, {"event": "step", "key": key, "at": at, "step": step, "n": n})


def release_step(path, key, step, n, at):
    """Give a claim back after the output said that nothing was sent; it can be claimed again."""
    return _commit(path, {"event": "released", "key": key, "at": at, "step": step, "n": n})


def mark_seen(path, key, at):
    """True once it is on disk that he saw this open alert; no step can be claimed for it after that."""
    return _commit(path, {"event": "seen", "key": key, "at": at})


def daily(alerts, start, end):
    """Counts per tier of what load() gave, for start <= time < end, else Refused.

    The caller gives the limits of his local day, so a day of 23 or 25 hours is right too. Each event counts on the day
    it happened: an alert raised yesterday and seen today is in today's "seen" and "seen_after" (list of seconds).
    """
    def run():
        if not (_time_ok(start) and _time_ok(end) and start < end):
            raise _Stop("bad_time")
        if type(alerts) is not dict or any(type(a) is not Alert for a in alerts.values()):
            raise _Stop("malformed")
        out = {name: dict.fromkeys(TIERS, 0) for name in ("raised", "seen", "replaced")}
        out["steps"] = {tier: dict.fromkeys(STEPS, 0) for tier in TIERS}
        out["seen_after"] = {tier: [] for tier in TIERS}
        for alert in alerts.values():
            out["raised"][alert.tier] += start <= alert.raised_at < end
            for (step, _), at in alert.steps.items():
                out["steps"][alert.tier][step] += start <= at < end
            if alert.state != "open" and start <= alert.closed_at < end:
                out[alert.state][alert.tier] += 1
                if alert.seen_after is not None:
                    out["seen_after"][alert.tier].append(alert.seen_after)
        return out
    return _guarded(run)


def _guarded(run):
    try:
        return run()
    except _Stop as stop:
        return Refused(stop.args[0])
    except OSError:
        return Refused("unreadable")
    except Exception:
        return Refused("internal_error")


def _commit(path, record):
    def run():
        rec = {**record, "mode": MODE}
        _check(rec)
        name = _path(path)
        with _locked(name) as lock:
            alerts, size = _read(name, lock)
            _apply(alerts, rec)  # the compare: a second caller stops here
            data = _line(rec)
            if size + len(data) > MAX_BYTES:
                raise _Stop("store_full")
            _append(name, data, size)
            with contextlib.suppress(Exception):  # the record is safe; an older size only proves less
                os.lseek(lock, 0, os.SEEK_SET)
                os.write(lock, b"%012d\n" % (size + len(data)))
                os.fsync(lock)
        return True
    return _guarded(run)


def _time_ok(at):
    return type(at) in (int, float) and 0 < at < _MAX_AT


def _key_ok(key):
    return type(key) is str and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,119}", key) is not None


def _check(rec):
    """Stops unless this is exactly one of the records in _FIELDS, by itself."""
    if type(rec) is not dict or type(rec.get("event")) is not str or rec.keys() != _FIELDS.get(rec["event"]):
        raise _Stop("malformed")
    if rec["mode"] != MODE:
        raise _Stop("bad_mode")
    if not _key_ok(rec["key"]) or not (rec.get("replaces") is None or _key_ok(rec["replaces"])):
        raise _Stop("bad_key")
    if not _time_ok(rec["at"]):
        raise _Stop("bad_time")
    if "tier" in rec and not (type(rec["tier"]) is str and rec["tier"] in TIERS):
        raise _Stop("bad_tier")
    if "step" in rec and not (type(rec["step"]) is str and rec["step"] in STEPS):
        raise _Stop("bad_step")
    if "n" in rec and not (type(rec["n"]) is int and 1 <= rec["n"] <= MAX_N):
        raise _Stop("bad_number")


def _open_alert(alerts, key):
    alert = alerts.get(key)
    if alert is None:
        raise _Stop("unknown_key")
    if alert.state != "open":
        raise _Stop("already_" + alert.state)
    return alert


def _apply(alerts, rec):
    """Puts one checked record into alerts, or stops when it does not follow from what is there."""
    event, key, at = rec["event"], rec["key"], rec["at"]
    if event == "raised":
        if key in alerts:
            raise _Stop("already_raised")
        if rec["replaces"] is not None:
            old = _open_alert(alerts, rec["replaces"])
            if old.tier == "A" and rec["tier"] != "A":  # C11: an urgent alert stays until seen
                raise _Stop("lowers_urgent")
            old.state, old.closed_at, old.replaced_by = "replaced", at, key
        alerts[key] = Alert(key, rec["tier"], at, rec["replaces"])
    elif event == "released":  # also after he saw it: the output may answer late
        if key not in alerts or alerts[key].steps.pop((rec["step"], rec["n"]), None) is None:
            raise _Stop("not_claimed")
    elif event == "step":
        alert = _open_alert(alerts, key)
        if (rec["step"], rec["n"]) in alert.steps:
            raise _Stop("already_claimed")
        alert.steps[rec["step"], rec["n"]] = at
    else:
        alert = _open_alert(alerts, key)
        alert.state, alert.closed_at = "seen", at


def _path(path):
    """The one absolute name of a local file: a second name would have a second lock."""
    with contextlib.suppress(Exception):  # what cannot be named is no str below
        path = os.fspath(path)
    if type(path) is not str or "\0" in path:
        raise _Stop("bad_path")
    if os.name == "nt":  # by shape, before any call that could reach a share
        ok = re.fullmatch(r"[A-Za-z]:[\\/][^:]*[^:. \\/]", path)
    else:
        ok = os.path.isabs(path) and not path.startswith("//")
    if not ok:
        raise _Stop("bad_path")
    for name in (path, path + ".lock"):
        if os.path.normcase(os.path.realpath(name)) != os.path.normcase(os.path.normpath(name)):
            raise _Stop("not_plain_file")  # a link in some part of it
    return os.path.normpath(path)


def _there(path):
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    return True


def _open(path, flags):
    fd = os.open(path, flags | _FLAGS, 0o600)
    try:
        if os.fstat(fd).st_nlink != 1:  # a hard link: a second name again
            raise _Stop("not_plain_file")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _os_lock(fd, unlock=False):
    """Lock or unlock byte 0 without waiting; OSError when another handle holds it."""
    os.lseek(fd, 0, os.SEEK_SET)
    if os.name == "nt":
        import msvcrt
        msvcrt.locking(fd, msvcrt.LK_UNLCK if unlock else msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_UN if unlock else fcntl.LOCK_EX | fcntl.LOCK_NB)


@contextlib.contextmanager
def _locked(path):
    fd = _open(path + ".lock", os.O_RDWR | os.O_CREAT)
    try:
        end = time.monotonic() + _WAIT_S
        while True:
            try:
                _os_lock(fd)
                break
            except OSError:
                if time.monotonic() >= end:
                    raise _Stop("locked") from None
            time.sleep(0.01)
        try:
            yield fd
        finally:
            with contextlib.suppress(OSError):  # closing lets go too
                _os_lock(fd, unlock=True)
    finally:
        os.close(fd)


def _line(rec):
    return json.dumps(rec, separators=(",", ":"), allow_nan=False).encode("ascii") + b"\n"


def _read(path, lock):
    """(alerts, size in bytes) of the whole ledger; the caller holds the lock."""
    raw = b""
    with contextlib.suppress(FileNotFoundError), open(_open(path, os.O_RDONLY), "rb") as fh:
        raw = fh.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise _Stop("too_large")
    os.lseek(lock, 0, os.SEEK_SET)
    size = os.read(lock, 64)
    if size and not re.fullmatch(rb"[0-9]{12}\n", size):
        raise _Stop("corrupt_lock")
    if len(raw) < int(size or b"0"):
        raise _Stop("lost_lines")
    try:
        records = [json.loads(line) for line in raw.decode("ascii").split("\n")[:-1]]
        if b"".join(map(_line, records)) != raw:  # a half line, a key given twice, any other spelling
            raise _Stop("corrupt_file")
    except (ValueError, RecursionError):
        raise _Stop("corrupt_file") from None
    alerts = {}
    for rec in records:
        try:
            _check(rec)
            _apply(alerts, rec)
        except _Stop:
            raise _Stop("corrupt_file") from None
    return alerts, len(raw)


def _append(path, data, size):
    """Returns once data is fsynced; the caller holds the lock and has read size bytes."""
    fd = _open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT)
    try:
        try:
            whole = os.write(fd, data) == len(data)
        except OSError:
            whole = False
        try:
            if not whole:  # a full disk: take the half line away, or the ledger stays unreadable
                os.ftruncate(fd, size)
            os.fsync(fd)
        except Exception:
            raise _Stop("unknown") from None
        if not whole:
            raise _Stop("write_failed")
    finally:
        os.close(fd)
