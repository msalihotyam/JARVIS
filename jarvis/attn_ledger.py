"""E3LEDGER1: the durable record of alerts, one JSON line per event: raised (new or in place of an older alert), route
planned, step claimed, step released, step given up (its output is not configured), seen, over (its fact no longer
holds; nobody saw it).

Append-only: nothing here edits or removes a line that was written in full. Every write takes the lock file, rereads
and replays the whole ledger with the new record on the end, and only then appends and fsyncs. So of two callers with
the same event or the same step, one gets True. One bad line refuses the whole file: a ledger that cannot be read in
full must never look like "nothing left to see". Only what follows the last line end is no line: that write never
finished and its caller never got a True. A read leaves it out, the next write cuts it off and logs it.

A step is claimed BEFORE it is sent. Release it only when the output says that nothing went out; when the output
raises, nobody knows, so the claim stays and the step is not repeated. A release names the time of the claim it gives
back, and that time is not accepted again for the same step, so a release sent twice cannot take a newer claim away.

"<ledger>.lock" is the lock and also holds the size the ledger had after the last write, so a ledger that was deleted
or cut is refused. Keep the two files together. A size that could not be written is put right by the next call.
Accepted limit: when that write fails and, before any next call, the ledger is also cut from outside to its old size,
nothing shows the cut, and a step claimed in the lost line can be claimed again.

"<ledger>.lock.lock" is held for a whole pass over the ledger (pass_lock). It is empty, no record waits for it, and it
cannot be the lock of another ledger, because no ledger may end in ".lock".

The ledger holds ids and times only, never the text of an alert. Every line carries the mode; "shadow" (a step is
recorded, nothing is sent) is the only one there is. Each function takes the path; there is no default.
"""

import contextlib
import errno
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

_log = logging.getLogger(__name__)

MODE = "shadow"
TIERS = ("A", "B", "C", "D")  # C11: urgent, important, info, suggestion
STEPS = ("ring", "toast", "telegram", "voice", "summary")
MAX_N = 9999  # the repeat number of a step, from 1; the caller counts it
# shortcut: no rotation, a full ledger refuses new records; start a new file per period when this gets close
MAX_BYTES = 4 * 1024 * 1024
_MAX_AT = 1e11  # epoch seconds; a time in milliseconds is above it
_WAIT_S = 5.0
_LATE_S = 5.0  # a caller takes its time before it waits for the lock, so its record may be this much too old
_FLAGS = getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0) | getattr(os, "O_NOFOLLOW", 0)
_FIELDS = {
    "raised": {"event", "mode", "key", "at", "tier", "replaces"},
    "planned": {"event", "mode", "key", "at", "steps"},
    "step": {"event", "mode", "key", "at", "step", "n"},
    "released": {"event", "mode", "key", "at", "step", "n", "claimed_at"},
    "given_up": {"event", "mode", "key", "at", "step"},
    "seen": {"event", "mode", "key", "at"},
    "over": {"event", "mode", "key", "at"},
}


@dataclass(frozen=True)
class Refused:
    reason: str


@dataclass
class _Chain:
    """What an alert shares with the ones it replaced and the one that replaced it: he has been waiting since first_at."""

    first_at: float
    latest_at: float  # the latest time of any record of the chain up to seen
    seen: bool = False
    back: bool = False  # the clock was set back before seen, on any alert; stays so when it catches up later

    def note(self, at, claimed_at=0):
        if not self.seen:  # a release may come after seen; that is no sign of a wrong clock
            self.back = self.back or at < claimed_at  # _read sees the larger steps back, over all alerts
            self.latest_at = max(self.latest_at, at)


@dataclass
class Alert:
    """One alert as the ledger proves it. A snapshot: changing it changes nothing on disk."""

    key: str
    tier: str
    raised_at: float
    replaces: str | None = None
    state: str = "open"  # open, seen, over or replaced
    closed_at: float | None = None
    replaced_by: str | None = None
    steps: dict = field(default_factory=dict)  # (step, n) -> when it was claimed; a released step is not here
    released: set = field(default_factory=set)  # (step, n, when it was claimed) of every claim given back
    chain: _Chain | None = None  # None: a chain of its own
    route: tuple = ()  # the steps planned for it, as the first pass wrote them down; () = none was written
    planned_at: float | None = None
    given_up: dict = field(default_factory=dict)  # step -> when it was given up: its output is not configured

    def __post_init__(self):
        if self.chain is None:
            self.chain = _Chain(self.raised_at, self.raised_at)

    @property
    def seen_after(self):
        """Seconds from the first raise of the chain until seen, however often the alert was updated on the way.

        None when not seen, when the clock was set back on the way, or when these fields cannot come from a ledger. Set
        back: a record of the chain is later than seen, a release is earlier than its claim, or a record of any alert,
        written while this one was unseen, is more than _LATE_S earlier than one before it. A smaller step back between
        other records may be a caller that waited.
        """
        if not _sound(self) or self.state != "seen" or self.chain.back:
            return None
        if self.closed_at < max(self.chain.first_at, self.chain.latest_at, self.raised_at, *self.steps.values()):
            return None
        return self.closed_at - self.chain.first_at


@dataclass
class Clock:
    """The one time a pass works with, however long it takes. Other callers may write later records meanwhile."""

    now: float
    began: float = 0  # last_at() when the pass began
    at: float = 0  # when the last record written with this clock is dated

    @property
    def back(self):
        """The clock was really set back before the pass; a record written during the pass is no sign of that."""
        return self.now < self.began - _LATE_S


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


def last_at(path):
    """When the last record is dated (no ledger yet: 0), else Refused."""
    def run():
        name = _path(path)
        if not _there(name) and not _there(name + ".lock"):
            return 0
        with _locked(name) as lock:
            return _read(name, lock)[2]
    return _guarded(run)


def raise_alert(path, key, tier, at, replaces=None, clock=None):
    """True once the alert is on disk, else Refused ("already_raised" when this key was ever raised before).

    replaces names the open alert that this one updates; the old one closes in the same line. All writers here: Refused
    is truthy, so test `is True`. "unknown" means the record may have landed; every other reason means it did not.

    clock (here and in the steps) is for a pass, which writes many records at its one now: a record is then dated at,
    but not before the last record of the ledger, which would read as a clock set back. After a real one its
    first record is never dated after now.
    """
    return _commit(path, {"event": "raised", "key": key, "at": at, "tier": tier, "replaces": replaces}, clock)


def plan_route(path, key, steps, at, clock=None):
    """True once it is on disk which steps this open alert gets, else Refused ("already_planned": a route never changes)."""
    return _commit(path, {"event": "planned", "key": key, "at": at,
                          "steps": list(steps) if type(steps) is tuple else None}, clock)


def claim_step(path, key, step, n, at, clock=None):
    """True for the one caller that may now send repeat n of this step of an open alert, else Refused."""
    return _commit(path, {"event": "step", "key": key, "at": at, "step": step, "n": n}, clock)


def release_step(path, key, step, n, claimed_at, at, clock=None):
    """Give the claim made at claimed_at back after the output said that nothing was sent.

    The step can be claimed again, at another time than claimed_at ("already_released").
    """
    return _commit(path, {"event": "released", "key": key, "at": at, "step": step, "n": n, "claimed_at": claimed_at},
                   clock)


def give_up_step(path, key, step, at, clock=None):
    """True once it is on disk that this open alert never gets this step, else Refused ("already_given_up").

    One line, no claim and no release, so it never counts as a step. A build older than this record refuses the ledger.
    """
    return _commit(path, {"event": "given_up", "key": key, "at": at, "step": step}, clock)


def mark_seen(path, key, at):
    """True once it is on disk that he saw this open alert; no step can be claimed for it after that."""
    return _commit(path, {"event": "seen", "key": key, "at": at})


def mark_over(path, key, at, clock=None):
    """True once it is on disk that the fact of this open alert no longer holds. It is closed like a seen one, but he
    did not see it: it never counts as seen and has no seen_after. A build older than this record refuses the ledger."""
    return _commit(path, {"event": "over", "key": key, "at": at}, clock)


@contextlib.contextmanager
def pass_lock(path):
    """One pass over this ledger at a time: gives the one name of the ledger, or Refused at once ("busy": another pass).

    The system lets the lock go when the process ends, so a file that was left behind blocks nobody.
    """
    got = _guarded(lambda: _hold(path))
    if isinstance(got, Refused):
        yield got
        return
    name, fd = got
    try:
        yield name
    finally:
        with contextlib.suppress(OSError):  # closing lets go too
            _os_lock(fd, unlock=True)
        _close(fd)


def daily(alerts, start, end):
    """Counts per tier of what load() gave (all of it), for start <= time < end, else Refused.

    The caller gives the limits of his local day, so a day of 23 or 25 hours is right too. Each event counts on the day
    it happened: an alert raised yesterday and seen today is in today's "seen" and "seen_after" (list of seconds).
    """
    def run():
        if not (_time_ok(start) and _time_ok(end) and start < end):
            raise _Stop("bad_time")
        if not _whole(alerts):
            raise _Stop("malformed")
        out = {name: dict.fromkeys(TIERS, 0) for name in ("raised", "seen", "over", "replaced")}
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


def _hold(path):
    name = _path(path)  # refuses a link before the open, which would make the file a link points to
    fd = _open(name + ".lock.lock", os.O_RDWR | os.O_CREAT)
    try:
        _os_lock(fd)
    except OSError as error:
        _close(fd)
        if error.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            raise _Stop("busy") from None
        raise
    return os.path.normcase(name), fd


def _commit(path, record, clock=None):
    def run():
        rec = {**record, "mode": MODE}
        _check(rec)
        if clock is not None and not _time_ok(clock.now):
            raise _Stop("bad_time")
        name = _path(path)
        with _locked(name) as lock:
            alerts, end, latest, size = _read(name, lock)
            if clock is not None:  # under the lock: no other record can come in between
                rec["at"] = max(min(rec["at"], clock.now), latest)
                if clock.back and not clock.at:  # its first record; what is later than that one came during the pass
                    rec["at"] = min(rec["at"], clock.now)
            _apply(alerts, rec)  # the compare: a second caller stops here
            data = _line(rec)
            if end + len(data) > MAX_BYTES:
                raise _Stop("store_full")
            _append(name, data, end, size)
            _note(lock, end + len(data))
            if clock is not None:
                clock.at = rec["at"]
        return True
    return _guarded(run)


def _time_ok(at):
    return type(at) in (int, float) and 0 < at < _MAX_AT


def _key_ok(key):
    """The ids of the alert plan: what it can plan, this can store."""
    return type(key) is str and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", key) is not None


def _step_ok(step):
    return type(step) is str and step in STEPS


def _route_ok(steps):
    return bool(steps) and all(map(_step_ok, steps)) and len(set(steps)) == len(steps)


def _n_ok(n):
    return type(n) is int and 1 <= n <= MAX_N


def _sound(alert):
    """Whether these fields can come from a ledger. Anyone can build or change an Alert, so this never raises."""
    a = alert
    if type(a) is not Alert or type(a.steps) is not dict or type(a.chain) is not _Chain:
        return False
    if type(a.chain.back) is not bool:
        return False
    if not (_key_ok(a.key) and type(a.tier) is str and a.tier in TIERS and type(a.state) is str):
        return False
    if not all(map(_time_ok, (a.raised_at, a.chain.first_at, a.chain.latest_at, *a.steps.values()))):
        return False
    if not all(type(s) is tuple and len(s) == 2 and _step_ok(s[0]) and _n_ok(s[1]) for s in a.steps):
        return False
    if type(a.route) is not tuple or (a.route or a.planned_at is not None) and not (
            _route_ok(a.route) and _time_ok(a.planned_at)):
        return False
    if type(a.given_up) is not dict or not (
            all(map(_step_ok, a.given_up)) and all(map(_time_ok, a.given_up.values()))):
        return False
    if a.replaces is None:
        if a.chain.first_at != a.raised_at:
            return False
    elif not _key_ok(a.replaces) or a.replaces == a.key:
        return False
    if a.state == "open":
        return a.closed_at is None and a.replaced_by is None
    if a.state in ("seen", "over"):
        return _time_ok(a.closed_at) and a.replaced_by is None
    return a.state == "replaced" and _time_ok(a.closed_at) and _key_ok(a.replaced_by) and a.replaced_by != a.key


def _whole(alerts):
    """Whether these are the alerts of one ledger: each sound, under its own key, after the one it replaced."""
    if type(alerts) is not dict or not all(_sound(a) and type(k) is str and k == a.key for k, a in alerts.items()):
        return False
    before = set()
    for key, alert in alerts.items():
        if alert.replaces is not None:
            old = alerts[alert.replaces] if alert.replaces in before else None
            if old is None or (old.replaced_by, old.closed_at, old.chain) != (key, alert.raised_at, alert.chain):
                return False
            if _lowers_urgent(old, alert.tier):
                return False
        if alert.state == "replaced":
            new = alerts.get(alert.replaced_by)
            if new is None or new.replaces != key:
                return False
        before.add(key)
    return True


def _check(rec):
    """Stops unless this is exactly one of the records in _FIELDS, by itself."""
    if type(rec) is not dict or type(rec.get("event")) is not str or rec.keys() != _FIELDS.get(rec["event"]):
        raise _Stop("malformed")
    if rec["mode"] != MODE:
        raise _Stop("bad_mode")
    if not _key_ok(rec["key"]) or not (rec.get("replaces") is None or _key_ok(rec["replaces"])):
        raise _Stop("bad_key")
    if not (_time_ok(rec["at"]) and _time_ok(rec.get("claimed_at", rec["at"]))):
        raise _Stop("bad_time")
    if "tier" in rec and not (type(rec["tier"]) is str and rec["tier"] in TIERS):
        raise _Stop("bad_tier")
    if "step" in rec and not _step_ok(rec["step"]):
        raise _Stop("bad_step")
    if "steps" in rec and not (type(rec["steps"]) is list and _route_ok(rec["steps"])):
        raise _Stop("bad_step")
    if "n" in rec and not _n_ok(rec["n"]):
        raise _Stop("bad_number")


def _lowers_urgent(old, tier):
    """C11: an urgent alert stays urgent until seen."""
    return old.tier == "A" and tier != "A"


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
        chain = None
        if rec["replaces"] is not None:
            old = _open_alert(alerts, rec["replaces"])
            if _lowers_urgent(old, rec["tier"]):
                raise _Stop("lowers_urgent")
            old.state, old.closed_at, old.replaced_by = "replaced", at, key
            chain = old.chain
            chain.note(at)
        alerts[key] = Alert(key, rec["tier"], at, rec["replaces"], chain=chain)
    elif event == "released":  # also after he saw it: the output may answer late
        alert, step = alerts.get(key), (rec["step"], rec["n"])
        if alert is None or alert.steps.get(step) != rec["claimed_at"]:
            raise _Stop("not_claimed")
        del alert.steps[step]
        alert.released.add((*step, rec["claimed_at"]))
        alert.chain.note(at, rec["claimed_at"])
    elif event == "planned":
        alert = _open_alert(alerts, key)
        if alert.route:
            raise _Stop("already_planned")
        alert.route, alert.planned_at = tuple(rec["steps"]), at
        alert.chain.note(at)
    elif event == "step":
        alert, step = _open_alert(alerts, key), (rec["step"], rec["n"])
        if rec["step"] in alert.given_up:
            raise _Stop("already_given_up")
        if step in alert.steps:
            raise _Stop("already_claimed")
        if (*step, at) in alert.released:
            raise _Stop("already_released")
        alert.steps[step] = at
        alert.chain.note(at)
    elif event == "given_up":
        alert = _open_alert(alerts, key)
        if rec["step"] in alert.given_up:
            raise _Stop("already_given_up")
        alert.given_up[rec["step"]] = at
        alert.chain.note(at)
    else:  # seen or over: both end the chain
        alert = _open_alert(alerts, key)
        alert.state, alert.closed_at, alert.chain.seen = event, at, True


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
    if not ok or path.lower().endswith(".lock") or not _local(path):  # .lock: it may be the lock of another ledger
        raise _Stop("bad_path")
    for name in (path, path + ".lock", path + ".lock.lock"):  # the ledger, its lock and the lock of a pass
        _plain(name)
    return os.path.normpath(path)


def _local(path):
    """False for a mapped network drive; asks only what the drive letter stands for, never the drive."""
    if os.name != "nt":
        return True
    import ctypes
    kind = ctypes.WinDLL("kernel32").GetDriveTypeW(ctypes.c_wchar_p(path[0] + ":\\"))
    return kind in (2, 3, 6)  # removable, fixed, RAM disk


def _plain(name):
    """Stops when some part of this name is a link."""
    real, name = os.path.realpath(name), os.path.normpath(name)
    if real == name:
        return
    # the same name in other case is the usual loose spelling, but in a case-sensitive folder it can be a link
    if os.path.normcase(real) != os.path.normcase(name) or any(
            os.path.islink(p) or os.path.isjunction(p) for p in (name, *Path(name).parents)):
        raise _Stop("not_plain_file")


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
        _plain(path)  # again: it may have become a link since _path looked
    except BaseException:
        _close(fd)
        raise
    return fd


def _close(fd):
    """What matters was fsynced before this, so an error here must not turn a landed record into a refusal."""
    with contextlib.suppress(OSError):
        os.close(fd)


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
        _close(fd)


def _noted(lock):
    os.lseek(lock, 0, os.SEEK_SET)
    return os.read(lock, 64)


def _note(lock, size):
    """Best effort: the records are safe without it, a smaller size only proves less until the next _read."""
    with contextlib.suppress(Exception):
        old, new = _noted(lock), b"%012d\n" % size
        os.lseek(lock, 0, os.SEEK_SET)
        with contextlib.suppress(Exception):
            os.write(lock, new)
        # a write that failed before the first byte leaves the old proof; a read that raises here shows nothing wrong
        if _noted(lock) not in (old, new):  # digits of two sizes are a wrong size; none at all is only no proof
            os.ftruncate(lock, 0)
        os.fsync(lock)


def _line(rec):
    return json.dumps(rec, separators=(",", ":"), allow_nan=False).encode("ascii") + b"\n"


def _read(path, lock):
    """(alerts, end of the last line, latest time since the clock was last set back, size in bytes), under the lock."""
    try:
        fd = _open(path, os.O_RDONLY)
    except FileNotFoundError:
        raw = b""
    else:
        with open(fd, "rb") as fh:
            raw = fh.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise _Stop("too_large")
    whole = raw[:raw.rfind(b"\n") + 1]
    size = _noted(lock)
    if re.fullmatch(rb"[0-9]{0,12}", size):  # none, or a first note that was cut short: no proof
        size = b"0"
    elif not re.fullmatch(rb"[0-9]{12}\n", size):
        raise _Stop("corrupt_lock")
    if len(whole) < int(size):  # a noted size was a finished write, never a tail
        raise _Stop("lost_lines")
    try:
        records = [json.loads(line) for line in whole.decode("ascii").split("\n")[:-1]]
        if b"".join(map(_line, records)) != whole:  # a key given twice, any other spelling
            raise _Stop("corrupt_file")
    except (ValueError, RecursionError):
        raise _Stop("corrupt_file") from None
    alerts, latest = {}, 0
    fresh = []  # chains raised since the last set-back; every older one is seen or marked, so each is visited once
    for rec in records:
        try:
            _check(rec)
            if rec["at"] < latest - _LATE_S:  # the clock was set back: no time that is running now can be known
                for chain in fresh:
                    chain.back = chain.back or not chain.seen
                fresh = []
                latest = 0  # what is raised from here on is measured by the new clock
            latest = max(latest, rec["at"])
            _apply(alerts, rec)
            if rec["event"] == "raised":
                fresh.append(alerts[rec["key"]].chain)
        except _Stop:
            raise _Stop("corrupt_file") from None
    if len(whole) > int(size):  # the last _note failed
        with contextlib.suppress(Exception):
            fd = _open(path, os.O_WRONLY | os.O_APPEND)
            try:
                os.fsync(fd)  # the size may only prove what is on the disk
            finally:
                _close(fd)
            _note(lock, len(whole))
    return alerts, len(whole), latest, len(raw)


def _append(path, data, end, size):
    """Returns once data is fsynced at end; the caller holds the lock and has read size bytes."""
    # a ledger that went since it was read is not made anew: this record alone would hide the lost ones
    fd = _open(path, os.O_WRONLY | os.O_APPEND | (0 if size else os.O_CREAT))
    try:
        if os.fstat(fd).st_size != size:
            raise _Stop("changed_file")
        try:
            if end < size:
                os.ftruncate(fd, end)
                _log.warning("alert ledger: yarım kalan kayıt atıldı")
            whole = os.write(fd, data) == len(data)
        except OSError:
            whole = False
        try:
            if not whole:  # a full disk: take the half line away
                os.ftruncate(fd, end)
            os.fsync(fd)
        except Exception:
            raise _Stop("unknown") from None
        if not whole:
            raise _Stop("write_failed")
    finally:
        _close(fd)
