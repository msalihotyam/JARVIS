"""One microphone session behind the face talk toggle."""

from collections import deque
from dataclasses import dataclass
from itertools import islice
from math import isfinite
import os
import stat
from struct import iter_unpack
from tempfile import TemporaryDirectory
from threading import RLock, Timer
import wave


PCM_FORMAT = (16000, 1, "s16le")  # sample rate, channels, signed little-endian encoding
LIMIT_SECONDS = 30 * 60
MAX_CHUNK_BYTES = 32000  # one second of PCM per callback
_WINDOW_FRAMES = 800
_MIN_FRAMES = 4800
_MAX_FRAMES = PCM_FORMAT[0] * LIMIT_SECONDS
_RESERVED = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"} | {
    prefix + digit for prefix in ("COM", "LPT") for digit in "0123456789¹²³"
}


@dataclass(frozen=True)
class Wav:
    bytes: bytes
    seconds: float


@dataclass(frozen=True)
class Refusal:
    reason: str


def _local_path(value):
    path = os.fspath(value).replace("\\", "/")
    if path.startswith("//"):
        raise ValueError("nonlocal path")
    drive, tail = os.path.splitdrive(path)
    if os.name == "nt" and (len(drive) != 2 or not drive[0].isascii()
                            or not drive[0].isalpha() or drive[1] != ":"):
        raise ValueError("drive required")
    if not tail.startswith("/"):
        raise ValueError("absolute path required")
    for part in tail[1:].split("/"):
        if (not part or part.endswith((".", " ")) or not part.isprintable()
                or any(c in part for c in ':~<>"|?*')
                or part.split(".")[0].rstrip(" ").upper() in _RESERVED
                or part.casefold() in {"data", ".jarvis"}):
            raise ValueError("invalid path component")
    return os.path.normpath(path)


def _spool_dir(talk_root, temp_dir):
    root, directory = _local_path(talk_root), _local_path(temp_dir)
    norm_root, norm_dir = os.path.normcase(root), os.path.normcase(directory)
    if (os.path.basename(norm_root) != "talk" or norm_root == norm_dir
            or os.path.commonpath((norm_root, norm_dir)) != norm_root):
        raise ValueError("spool must be inside talk")
    # Check every ancestor before opening a file, including junctions on Windows.
    ancestors = [directory]
    while os.path.dirname(ancestors[-1]) != ancestors[-1]:
        ancestors.append(os.path.dirname(ancestors[-1]))
    for path in reversed(ancestors):
        info = os.lstat(path)
        if (not stat.S_ISDIR(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError("plain directory required")
    return directory


class MicSession:
    """Single-use session with a monotonic clock and a caller-owned talk tree.

    The source advertises `format` and implements `start(feed, on_error)` and
    `stop()`. A literal False from start means no device. The source sends PCM
    bytes to feed and reports asynchronous capture failures to on_error.
    Its methods must return without waiting on callbacks. Stop must be usable
    after a failed start and from the capture callback or timer thread.
    """

    def __init__(self, source, clock, *, talk_root=None, temp_dir=None):
        self.state = "idle"
        self.limit_reached = False
        self._source = source
        self._clock = clock
        self._talk_root = talk_root
        self._temp_dir = temp_dir
        self._lock = RLock()
        self._source_active = False
        self._scratch = self._file = self._wave = self._timer = None
        self._failure = None
        self._deadline = 0.0
        self._frames = self._window_frames = self._squares = 0
        self._has_signal = False
        self._levels = deque(maxlen=_MAX_FRAMES // _WINDOW_FRAMES)

    def _time(self):
        value = self._clock()
        if (type(value) is not float and type(value) is not int) or not isfinite(value):
            raise ValueError("invalid clock")
        return float(value)

    def start(self) -> Refusal | None:
        with self._lock:
            if self.state != "idle":
                return Refusal("already_started")
            if self._source is None:
                return self._halt("no_device")
            try:
                fmt = self._source.format
                if (type(fmt) is not tuple or len(fmt) != 3 or tuple(map(type, fmt)) != (int, int, str)
                        or fmt != PCM_FORMAT):
                    return self._halt("unsupported_format")
            except Exception:
                return self._halt("source_error")
            try:
                directory = _spool_dir(self._talk_root, self._temp_dir)
            except Exception:
                return self._halt("bad_temp_dir")
            try:
                self._deadline = self._time() + LIMIT_SECONDS
            except Exception:
                return self._halt("bad_clock")
            try:
                self._scratch = TemporaryDirectory(dir=directory, prefix="mic-")
                self._file = open(os.path.join(self._scratch.name, "capture.wav"), "x+b")
                self._wave = wave.open(self._file, "wb")
                self._wave.setparams((1, 2, PCM_FORMAT[0], 0, "NONE", "not compressed"))
                self._timer = Timer(LIMIT_SECONDS, self._expire)
                self._timer.daemon = True
                self.state = "recording"
                self._timer.start()
            except Exception:
                return self._halt("spool_error")
            return self._start_source()

    def _start_source(self):
        # Synchronous callbacks can finish the session while start is still on the stack.
        failure = None
        try:
            if self._source.start(self.feed, self._source_error) is False:
                failure = "no_device"
        except Exception:
            failure = "source_error"
        self._source_active = True
        if failure or self.state == "done":
            return self._halt(failure)
        return None

    def _source_error(self, error=None) -> None:
        with self._lock:
            if self.state == "recording":
                self._halt("source_error")

    def _expire(self) -> None:
        with self._lock:
            if self.state == "recording":
                self.limit_reached = True
                self._halt()

    def _halt(self, reason=None) -> Refusal | None:
        self.state = "done"
        self._failure = self._failure or reason
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if self._source_active:
            self._source_active = False
            try:
                self._source.stop()
            except Exception:
                self._source_active = True  # close() retries; cleared first so re-entry skips stop()
                self._failure = self._failure or "source_error"
        if self._failure:
            return self._discard()
        return None

    def _discard(self) -> Refusal | None:
        self._levels.clear()
        self._frames = self._window_frames = self._squares = 0
        self._has_signal = False
        try:
            if self._wave is not None:
                self._wave.close()
        except Exception:
            self._failure = self._failure or "spool_error"
        finally:
            self._wave = None
            if self._file is not None:
                try:
                    self._file.close()
                except Exception:
                    self._failure = self._failure or "spool_error"
                else:
                    self._file = None
        if self._scratch is not None:
            try:
                self._scratch.cleanup()
            except Exception:
                self._failure = self._failure or "spool_error"
            else:
                self._scratch = None
        return Refusal(self._failure) if self._failure else None

    def _check_deadline(self):
        try:
            expired = self._time() >= self._deadline
        except Exception:
            self._halt("bad_clock")
        else:
            if expired:
                self._expire()

    def feed(self, chunk: bytes) -> None:
        """Accept one bounded chunk of complete PCM samples from the source."""
        with self._lock:
            if self.state != "recording":
                return
            self._check_deadline()
            if (self.state != "recording" or type(chunk) is not bytes
                    or not 0 < len(chunk) <= MAX_CHUNK_BYTES or len(chunk) % 2):
                return
            try:
                remaining = _MAX_FRAMES - self._frames
                pcm = memoryview(chunk)[:remaining * 2]
                self._wave.writeframesraw(pcm)
                self._frames += len(pcm) // 2
                self._measure(pcm)
                if self._frames == _MAX_FRAMES:
                    self._expire()
            except Exception:
                self._halt("spool_error")

    def _measure(self, pcm):
        offset = 0
        while offset < len(pcm):
            size = 2 * (_WINDOW_FRAMES - self._window_frames)
            window = pcm[offset:offset + size]
            squares = sum(sample * sample for (sample,) in iter_unpack("<h", window))
            self._has_signal |= squares > 0
            self._squares += squares
            self._window_frames += len(window) // 2
            offset += len(window)
            if self._window_frames == _WINDOW_FRAMES:
                rms = (self._squares / _WINDOW_FRAMES) ** 0.5 / 32768
                previous = self._levels[-1] if self._levels else 0
                self._levels.append(min(1.0, max(0.0, (rms + previous) / 2)))
                self._window_frames = self._squares = 0

    def levels(self, n: int) -> list[float]:
        with self._lock:
            if type(n) is not int or n <= 0:
                return []
            latest = list(islice(reversed(self._levels), min(n, len(self._levels))))
            latest.reverse()
            return latest

    def stop(self) -> Wav | Refusal:
        """Stop the source, hand over at most one WAV, and delete the spool."""
        with self._lock:
            recording = self.state == "recording"
            if recording:
                self._check_deadline()
                if self.state == "recording":
                    self._halt()
            if self._failure:
                # A later stop retries a failed source stop and leftover spool cleanup.
                return Refusal(self._failure) if recording else self._halt()
            if self._wave is None:
                return Refusal("not_recording")
            if self._frames < _MIN_FRAMES:
                return self._halt("empty")
            if not self._has_signal:
                return self._halt("all_zero")
            try:
                self._wave.close()
                self._wave = None
                self._file.seek(0)
                result = Wav(self._file.read(), self._frames / PCM_FORMAT[0])
            except Exception:
                return self._halt("spool_error")
            return self._discard() or result

    def cancel(self) -> Refusal | None:
        with self._lock:
            return self._halt() or self._discard()

    def close(self) -> Refusal | None:
        return self.cancel()
