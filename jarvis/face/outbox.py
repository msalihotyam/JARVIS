"""SPEAKBLOB0: an in-memory per-device outbox the face service fills and one device reads.

The service puts bytes for ONE device under (kind, job id, index); only that device gets
them back. Kinds are "speech" and "output" (CHATFILEGATE1: a file JARVIS made). A put over a
cap is refused; reading never deletes; the TTL or a new job for the same device AND kind drops
the old job, so the kinds never drop each other; every cap counts both. Bytes live in memory only:
this module writes nothing to disk, the network or a log. No public method raises; a
refusal is a frozen Refused(reason) record, and status() maps it to an HTTP code.
"""
import re
import threading
import time
from dataclasses import dataclass

KINDS = ("speech", "output")
ITEM_CAP = 2 * 1024 * 1024
DEVICE_CAP = 16 * 1024 * 1024
TOTAL_CAP = 32 * 1024 * 1024
TTL_SECONDS = 600.0
MAX_INDEX = 255
MAX_CONCURRENT = 2
STATUS = {"not_found": 404, "not_ready": 409, "busy": 429}

_DEVICE = re.compile(r"[A-Za-z0-9_.-]{1,128}", re.ASCII)
_JOB_ID = re.compile(r"[0-9a-f]{32}", re.ASCII)


@dataclass(frozen=True)
class Refused:
    reason: str


def _owner_ok(device, kind):
    return type(device) is str and _DEVICE.fullmatch(device) is not None and type(kind) is str and kind in KINDS


def _key_ok(device, kind, job_id, index):
    return (_owner_ok(device, kind)
            and type(job_id) is str and _JOB_ID.fullmatch(job_id) is not None
            and type(index) is int and 0 <= index <= MAX_INDEX)


def _size(items):
    return sum(len(data) for data in items.values() if data is not None)


class Outbox:
    """Per device and kind: one job id, its items {index: bytes | None (not ready)} and an expiry time."""

    def __init__(self, clock=time.monotonic, ttl=TTL_SECONDS):
        self._clock, self._ttl = clock, ttl
        self._lock = threading.Lock()
        self._jobs = {}  # (device, kind) -> [job_id, {index: bytes | None}, expires]
        self._reading = {}  # (device, kind) -> concurrent reads in flight

    def _drop_expired(self, now):
        for key in [k for k, job in self._jobs.items() if job[2] <= now]:
            del self._jobs[key]

    def put(self, device, kind, job_id, index, data):
        """Store data (bytes, or None = announced but not ready) for device. True or Refused."""
        try:
            if not _key_ok(device, kind, job_id, index) or (data is not None and type(data) is not bytes):
                return Refused("bad_input")
            if data is not None and len(data) > ITEM_CAP:
                return Refused("too_big")
            with self._lock:
                now = self._clock()
                self._drop_expired(now)
                job = self._jobs.get((device, kind))
                same = job is not None and job[0] == job_id
                items = dict(job[1]) if same else {}  # a new job replaces the old one of its kind
                items[index] = data
                mine = _size(items) + sum(_size(j[1]) for (d, k), j in self._jobs.items() if d == device and k != kind)
                if mine > DEVICE_CAP:
                    return Refused("device_cap")
                others = sum(_size(j[1]) for (d, _), j in self._jobs.items() if d != device)
                if others + mine > TOTAL_CAP:
                    return Refused("total_cap")
                self._jobs[(device, kind)] = [job_id, items, now + self._ttl]
                return True
        except Exception:
            return Refused("error")

    def get(self, device, kind, job_id, index):
        """The bytes for device's own item, or Refused("not_found" | "not_ready"); never deletes."""
        try:
            if not _key_ok(device, kind, job_id, index):
                return Refused("not_found")
            with self._lock:
                self._drop_expired(self._clock())
                job = self._jobs.get((device, kind))  # another device's job is invisible: same 404 as missing
                if job is None or job[0] != job_id or index not in job[1]:
                    return Refused("not_found")
                data = job[1][index]
                return Refused("not_ready") if data is None else data
        except Exception:
            return Refused("not_found")

    def acquire(self, device, kind="speech"):
        """One read slot for device: True, Refused("busy") past MAX_CONCURRENT, or Refused("bad_input").
        Slots are per kind: a slow file download never makes a speech read wait."""
        try:
            if not _owner_ok(device, kind):
                return Refused("bad_input")
            with self._lock:
                if self._reading.get((device, kind), 0) >= MAX_CONCURRENT:
                    return Refused("busy")
                self._reading[(device, kind)] = self._reading.get((device, kind), 0) + 1
                return True
        except Exception:
            return Refused("busy")

    def release(self, device, kind="speech"):
        """Free one slot; a device or kind acquire refuses holds none, so nothing changes."""
        try:
            if not _owner_ok(device, kind):
                return
            with self._lock:
                left = self._reading.get((device, kind), 0) - 1
                if left > 0:
                    self._reading[(device, kind)] = left
                else:
                    self._reading.pop((device, kind), None)
        except Exception:
            pass

    def purge(self):
        """Drop every expired job now; the count dropped."""
        try:
            with self._lock:
                before = len(self._jobs)
                self._drop_expired(self._clock())
                return before - len(self._jobs)
        except Exception:
            return 0


def status(refusal):
    """The HTTP status for a get/acquire refusal; anything unknown is a plain 404."""
    return STATUS.get(getattr(refusal, "reason", None), 404)
