"""In-memory store for uploaded files (blob kind "file"): nothing is written to disk.

put keeps one upload for the device that sent it; take hands it back to that device once.
Limits are enforced on every put, expiry lazily on every put and take (no thread).
Bytes and names never leave through repr, str, logs or exception text: no method raises,
refusals are fixed words, and repr shows counts only.
"""

import secrets
import threading
import time

MAX_BLOB_BYTES = 20 * 1024 * 1024  # one file; net_server's own BLOB_LIMIT (8 MiB) refuses first
MAX_PER_DEVICE = 4  # pending files per device
MAX_TOTAL_BYTES = 80 * 1024 * 1024  # pending bytes across all devices
TTL_SECONDS = 600
_TRIES = 8  # token draws before a put gives up; a live id is never overwritten
_HEX = frozenset("0123456789abcdef")


def _is_id(got):
    return type(got) is str and len(got) == 32 and set(got) <= _HEX


def _checked(device_id, name, data):
    """(reason, copy): the size limit is applied to the copy, since a bytearray may change size until it is copied."""
    if type(device_id) is not str or not device_id:
        return "unknown_device", None
    if type(name) is not str or not name:
        return "bad_input", None
    if type(data) not in (bytes, bytearray, memoryview):
        return "bad_input", None
    if (data.nbytes if type(data) is memoryview else len(data)) > MAX_BLOB_BYTES:
        return "too_big", None  # checked before the copy too, so a huge buffer is never copied
    data = bytes(data)  # a bytes object is kept as is; a bytearray or memoryview is copied
    return ("too_big" if len(data) > MAX_BLOB_BYTES else ""), data


class FileBlobs:
    """put(device_id, name, data) -> (blob_id, "") or ("", reason); take(blob_id, device_id) -> (name, data) or None."""

    def __init__(self, clock=time.monotonic, token=secrets.token_hex):
        self._clock, self._token = clock, token
        self._lock = threading.Lock()
        self._blobs = {}  # blob_id -> (device_id, name, data, put time)
        self._total = 0

    def __repr__(self):
        with self._lock:
            return f"FileBlobs(pending={len(self._blobs)}, bytes={self._total})"

    def _now(self):  # caller holds the lock; drops every expired entry first
        now = self._clock()
        if type(now) not in (int, float):
            raise TypeError("clock")
        checked = float(now)  # a huge int raises here; ages use now itself, so an int past 2**53 keeps its precision
        if checked - checked != 0:  # inf or nan: no age can be measured
            raise ValueError("clock")
        # a clock that went backwards also expires: a blob's life stays bounded
        for blob_id in [b for b, e in self._blobs.items() if not 0 <= now - e[3] < TTL_SECONDS]:
            self._total -= len(self._blobs.pop(blob_id)[2])
        return now

    def put(self, device_id, name, data):
        """Keep data for device_id; reason is too_big, too_many, unknown_device or bad_input. Never raises."""
        try:
            reason, data = _checked(device_id, name, data)
        except Exception:  # e.g. a released memoryview
            reason = "bad_input"
        try:
            with self._lock:
                now = self._now()  # first, so a refused put still sweeps
                if reason:
                    return "", reason
                size = len(data)
                held = sum(1 for e in self._blobs.values() if e[0] == device_id)
                if held >= MAX_PER_DEVICE or self._total + size > MAX_TOTAL_BYTES:
                    return "", "too_many"
                for _ in range(_TRIES):
                    blob_id = self._token(16)
                    if _is_id(blob_id) and blob_id not in self._blobs:
                        self._blobs[blob_id] = (device_id, name, data, now)
                        self._total += size
                        return blob_id, ""
                return "", "bad_input"
        except Exception:
            return "", "bad_input"

    def take(self, blob_id, device_id):
        """(name, data) once for the device that put it; None for any other case, alike. Never raises."""
        try:
            with self._lock:
                self._now()  # first, so a refused take still sweeps
                if type(blob_id) is not str or type(device_id) is not str or not device_id:
                    return None
                entry = self._blobs.get(blob_id)
                if entry is None or entry[0] != device_id:
                    return None  # another device's blob stays for its owner
                del self._blobs[blob_id]
                self._total -= len(entry[2])
                return entry[1], entry[2]
        except Exception:
            return None
