"""ENGINEPROC1: a shared separate-process adapter for STT and TTS engines.

The engine runs as a small script under a separate venv's python; this repo
never imports an engine package. Both ways a frame is a 4-byte big-endian
length plus strict JSON. The reply frame comes from another process, so it is
an outer boundary and is checked at byte level. The engine's stderr keeps only
its last 40 lines in memory and is never logged. Public functions never raise;
they return Refused(reason).
"""
from __future__ import annotations

import base64
import collections
import ctypes
import json
import os
import queue
import signal
import struct
import subprocess  # nosec B404 - the engine is a fixed argv, shell=False
import sys
import threading
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path

FRAME_CAP = 16 * 1024 * 1024
STDERR_LINES = 40
STDERR_LINE_BYTES = 4096
BACKOFF_SECONDS = 300.0
TIMEOUTS = {"stt": 120.0, "tts": 20.0}
KILL_SECONDS = 5.0
EXIT_BAD_FRAME = 3  # an old worker exits 3 when the request's key set (the added "rid") is not its own (POLISHC8)
ERROR_CHARS = 200
_READ_CHUNK = 1024 * 1024
_PUMP_POLL = 0.2  # how soon a pump holding a frame notices the engine was stopped
_REPLY_KEYS = {"stt": {"ok", "text"}, "tts": {"ok", "wav_b64"}}
_JOB_EXTENDED_LIMITS = 9  # JobObjectExtendedLimitInformation
_JOB_KILL_ON_CLOSE = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
# Unicode control, format (bidi, zero-width) and lone surrogate code points.
_DROPPED = {"Cc", "Cf", "Cs"}


@dataclass(frozen=True)
class Refused:
    reason: str
    detail: str = ""


class _Bad(Exception):
    pass


def _no_dupes(pairs):
    keys = [key for key, _ in pairs]
    if len(set(keys)) != len(keys):
        raise _Bad("duplicate key")
    return dict(pairs)


def _no_constant(name):
    raise _Bad(name)


def _pcm16_mono(wav: bytes) -> bool:
    if len(wav) < 44 or wav[:4] != b"RIFF" or wav[8:12] != b"WAVE":
        return False
    if struct.unpack_from("<I", wav, 4)[0] != len(wav) - 8:  # RIFF size must match the real length
        return False
    pos, fmt_ok = 12, False
    while pos + 8 <= len(wav):
        chunk, size = wav[pos:pos + 4], struct.unpack_from("<I", wav, pos + 4)[0]
        body = pos + 8
        if body + size > len(wav):
            return False
        if chunk == b"fmt ":
            if size < 16:
                return False
            tag, channels, _rate, _rate_bytes, _align, bits = struct.unpack_from("<HHIIHH", wav, body)
            fmt_ok = tag == 1 and channels == 1 and bits == 16
            if not fmt_ok:
                return False
        elif chunk == b"data":
            return fmt_ok and not size & 1  # PCM16 samples are 2 bytes each
        pos = body + size + (size & 1)
    return False


def _clean_error(text: str) -> str:
    return "".join(ch for ch in text if unicodedata.category(ch) not in _DROPPED)


def parse_reply(raw: bytes, kind: str, rid=None):
    """One reply frame body -> str (stt), WAV bytes (tts) or Refused. Never raises.

    With rid, the reply must echo that int "rid": another int is Refused("stale_reply"), a missing or
    non-int one Refused("bad_frame", "rid"). Without rid, an echoed "rid" may be there and must be an int.
    """
    try:
        if type(raw) is not bytes or kind not in _REPLY_KEYS:
            return Refused("bad_frame")
        reply = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_dupes, parse_constant=_no_constant)
        if type(reply) is not dict:
            return Refused("bad_frame")
        echoed = reply.pop("rid", None)
        if (echoed is not None or rid is not None) and type(echoed) is not int:
            return Refused("bad_frame", "rid")
        body = _reply_body(reply, kind)
        if rid is None or echoed == rid or (isinstance(body, Refused) and body.reason == "bad_frame"):
            return body
        return Refused("stale_reply")
    except Exception:  # noqa: BLE001 - any malformed frame (incl. RecursionError) is bad_frame
        return Refused("bad_frame")


def _reply_body(reply, kind):
    try:
        if type(reply.get("ok")) is not bool:
            return Refused("bad_frame")
        if reply["ok"] is False:
            error = reply.get("error")
            if set(reply) != {"ok", "error"} or type(error) is not str or len(error) > ERROR_CHARS:
                return Refused("bad_frame")
            return Refused("engine_error", _clean_error(error))
        if set(reply) != _REPLY_KEYS[kind]:
            return Refused("bad_frame")
        if kind == "stt":
            text = reply["text"]
            if type(text) is not str:
                return Refused("bad_frame")
            text.encode("utf-8")  # JSON-escaped lone surrogates (Cs) raise here -> bad_frame below
            return text
        encoded = reply["wav_b64"]
        if type(encoded) is not str or not encoded.isascii():
            return Refused("bad_frame")
        wav = base64.b64decode(encoded, validate=True)
        return wav if _pcm16_mono(wav) else Refused("bad_frame")
    except Exception:  # noqa: BLE001 - any malformed frame (incl. RecursionError) is bad_frame
        return Refused("bad_frame")


def read_frame(stream):
    """("frame", body) | ("bad", None) for length 0 or over the cap | ("eof", None). Never raises."""
    try:
        head = _read_exact(stream, 4)
        if head is None:
            return "eof", None
        size = struct.unpack(">I", head)[0]
        if size == 0 or size > FRAME_CAP:
            return "bad", None
        body = _read_exact(stream, size)
        return ("eof", None) if body is None else ("frame", body)
    except Exception:  # noqa: BLE001 - a broken pipe reads as end of stream
        return "eof", None


def _read_exact(stream, size):
    parts, got = [], 0
    while got < size:
        chunk = stream.read(min(size - got, _READ_CHUNK))
        if not chunk:
            return None
        parts.append(chunk)
        got += len(chunk)
    return b"".join(parts)


def _pump_frames(stream, replies, stopped):
    kind = "frame"
    while kind == "frame" and not stopped.is_set():
        kind, body = read_frame(stream)
        # bounded: one item queued and this one held; later frames stay unread in the pipe and die with the process
        while not stopped.is_set():
            try:
                replies.put((kind, body), timeout=_PUMP_POLL)  # wakes as soon as the queued item is taken
                break
            except queue.Full:
                pass
    try:
        stream.close()
    except Exception:  # noqa: BLE001, S110  # nosec B110 - closing a dead pipe
        pass


def _pump_stderr(stream, tail):
    try:
        for line in iter(lambda: stream.readline(STDERR_LINE_BYTES), b""):
            tail.append(line.decode("utf-8", "replace").rstrip("\r\n"))
        stream.close()
    except Exception:  # noqa: BLE001, S110  # nosec B110 - stderr is best effort, never logged
        pass


def _write(stream, data, replies):
    try:
        stream.write(data)
        stream.flush()
    except Exception:  # noqa: BLE001 - a dead engine reads as end of stream
        try:
            replies.put_nowait(("eof", None))
        except queue.Full:  # a reply is already waiting; the caller reads that one
            pass


class _JobLimits(ctypes.Structure):  # JOBOBJECT_EXTENDED_LIMIT_INFORMATION
    _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", ctypes.c_uint32), ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", ctypes.c_uint32),
                ("Affinity", ctypes.c_size_t), ("PriorityClass", ctypes.c_uint32),
                ("SchedulingClass", ctypes.c_uint32)]


class _JobInfo(ctypes.Structure):
    _fields_ = [("BasicLimitInformation", _JobLimits), ("IoInfo", ctypes.c_uint64 * 6),
                ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]


def _kernel32():
    """The kernel32 seam for the job object: a private WinDLL, None off Windows. Never raises."""
    if sys.platform != "win32":
        return None
    try:
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateJobObjectW.argtypes, k.CreateJobObjectW.restype = [ctypes.c_void_p, ctypes.c_void_p], ctypes.c_void_p
        k.SetInformationJobObject.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
        k.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        k.CloseHandle.argtypes = [ctypes.c_void_p]
        return k
    except Exception:  # noqa: BLE001
        return None


def _new_job(proc):
    """(kernel32, job handle) with kill-on-close holding proc, or None; the engine runs without it. Never raises."""
    try:
        k = _kernel32()
        if k is None:
            return None
        job = k.CreateJobObjectW(None, None)
        if not job:
            return None
        try:
            info = _JobInfo()
            info.BasicLimitInformation.LimitFlags = _JOB_KILL_ON_CLOSE
            if k.SetInformationJobObject(job, _JOB_EXTENDED_LIMITS, ctypes.byref(info), ctypes.sizeof(info)) \
                    and k.AssignProcessToJobObject(job, int(getattr(proc, "_handle", proc.pid))):  # pid: fakes only
                return k, job
        except Exception:  # noqa: BLE001, S110  # nosec B110 - the handle is closed below
            pass
        _close_job((k, job))
        return None
    except Exception:  # noqa: BLE001
        return None


def _close_job(job):
    """Closing the last job handle kills every process in it, grandchildren outside the /T tree too."""
    if job is None:
        return
    try:
        job[0].CloseHandle(job[1])
    except Exception:  # noqa: BLE001, S110  # nosec B110 - taskkill /T and proc.kill still run
        pass


def _taskkill():
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        buf = ctypes.create_unicode_buffer(32768)
        size = ctypes.windll.kernel32.GetSystemDirectoryW(buf, len(buf))
        return str(Path(buf.value, "taskkill.exe")) if 0 < size < len(buf) else None
    except Exception:  # noqa: BLE001
        return None


def _end_tree(proc):
    """Kill the engine and its children (BRAINCANCEL1 pattern). Never raises."""
    taskkill = _taskkill()
    if taskkill is not None:
        try:
            subprocess.run([taskkill, "/F", "/T", "/PID", str(proc.pid)], stdin=subprocess.DEVNULL,  # nosec B603
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, shell=False, check=False,
                           timeout=KILL_SECONDS, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except Exception:  # noqa: BLE001, S110  # nosec B110 - proc.kill below still runs
            pass
    elif sys.platform != "win32":
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except Exception:  # noqa: BLE001, S110  # nosec B110 - group already gone
            pass
    # stdin closes off-thread: a stuck writer holds its lock while an orphan outside the /T tree keeps the pipe open
    closer = threading.Thread(target=proc.stdin.close, daemon=True)
    for step in (proc.kill, lambda: proc.wait(KILL_SECONDS), closer.start):
        try:
            step()
        except Exception:  # noqa: BLE001, S110  # nosec B110 - best effort teardown
            pass


def _bin_dir(venv: Path) -> Path:
    return venv / ("Scripts" if sys.platform == "win32" else "bin")


def child_env(venv) -> dict:
    """Only PATH (the venv's scripts first) and VIRTUAL_ENV reach the engine; on Windows also the parent's
    non-empty SYSTEMROOT, without which Winsock cannot load (asyncio's _overlapped: WinError 10106)."""
    bin_dir, parent = str(_bin_dir(Path(venv))), os.environ.get("PATH", "")
    env = {"PATH": bin_dir + os.pathsep + parent if parent else bin_dir, "VIRTUAL_ENV": str(venv)}
    root = os.environ.get("SYSTEMROOT", "")
    if os.name == "nt" and root:
        env["SYSTEMROOT"] = root
    return env


class Engine:
    """One engine process; requests run in order; restart once, then back off."""

    def __init__(self, python, script, venv, args, timeout, clock):
        self._argv = [str(python), str(script), *args]
        self._venv, self._cwd = venv, script.parent
        self._timeout, self._clock = timeout, clock
        self._lock = threading.Lock()
        self._proc, self._replies, self._job = None, queue.Queue(maxsize=1), None
        self._stopped = threading.Event()
        self._tail = collections.deque(maxlen=STDERR_LINES)
        self._failures, self._down_until = 0, None
        self._closed = False
        self._rid, self._stale = 0, 0  # last request id sent; replies dropped for a wrong or missing rid

    def request(self, kind: str, payload: dict):
        try:  # serialized before any engine state or pipe is touched
            if type(payload) is not dict or "rid" in payload:  # the request id is ours, never the caller's
                return Refused("bad_request")
            body = json.dumps(payload, ensure_ascii=True, allow_nan=False).encode("ascii")
        except Exception:  # noqa: BLE001 - NaN/inf, not serializable, too deep
            return Refused("bad_request")
        with self._lock:
            self._rid += 1  # same bytes as json.dumps({**payload, "rid": rid})
            body = body[:-1] + (b', "rid": %d}' if len(body) > 2 else b'"rid": %d}') % self._rid
            if len(body) > FRAME_CAP:  # the one size check, on the encoded bytes
                return Refused("bad_input")
            try:
                return self._call(kind, body)
            except Exception:  # noqa: BLE001 - e.g. the engine could not be started
                try:
                    return self._fault("crashed")
                except Exception:  # noqa: BLE001 - a clock that raises; the process is already stopped
                    return Refused("crashed")

    def stderr_tail(self) -> list:
        try:
            return list(tuple(self._tail))
        except Exception:  # noqa: BLE001 - mutated while copying
            return []

    def stale_replies(self) -> int:
        """Reply frames dropped because their rid was not the waiting request's (or was missing)."""
        return self._stale

    def close(self) -> None:
        """Terminal: later requests refuse "engine_down" and never start a process. Idempotent, never raises."""
        with self._lock:
            self._closed = True
            try:
                self._stop()
            except Exception:  # noqa: BLE001 - a broken kill; the engine stays closed  # nosec B110 - close never raises
                pass

    def _call(self, kind, body):
        rid = self._rid  # set by request() under the lock; the body carries it
        if self._closed:  # F3: no worker after close()
            return Refused("engine_down")
        if self._down_until is not None:
            now = self._now()
            if now is None or now < self._down_until:
                return Refused("engine_down")
            self._down_until, self._failures = None, 0
        if self._proc is not None and (self._proc.poll() is not None or not self._replies.empty()):
            self._stop()  # died or spoke while idle: that counts as a crash
            if self._failed():
                return Refused("engine_down", "crashed")
        if self._proc is None:
            self._start()
        # The write runs beside the timed get, so an engine that never reads stdin cannot outlast the timeout;
        # _fault kills the tree, which breaks the pipe and frees the writer.
        writer = threading.Thread(target=_write, daemon=True,
                                  args=(self._proc.stdin, struct.pack(">I", len(body)) + body, self._replies))
        writer.start()
        deadline = time.monotonic() + self._timeout  # real time: an injected clock may never advance
        while True:
            try:
                got, frame = self._replies.get(timeout=max(0.0, deadline - time.monotonic()))
            except queue.Empty:
                return self._fault("timeout")
            if got == "bad":
                return self._fault("bad_frame")
            if got != "frame":
                try:
                    code = self._proc.wait(timeout=min(KILL_SECONDS, max(0.0, deadline - time.monotonic())))
                except Exception:  # noqa: BLE001 - no exit code in time: plain crash
                    code = None
                if code == EXIT_BAD_FRAME:  # rollback to an old worker: the rid it refused, counted
                    self._stale += 1
                    return self._fault("bad_frame")
                return self._fault("crashed")
            writer.join(KILL_SECONDS)
            if writer.is_alive():  # replied before reading the whole request: the stream is out of step
                return self._fault("bad_frame")
            reply = parse_reply(frame, kind, rid)
            if reply == Refused("stale_reply"):  # another request's reply: dropped, this one keeps waiting
                self._stale += 1
                continue
            if isinstance(reply, Refused) and reply.reason == "bad_frame":
                self._stale += reply.detail == "rid"  # an old worker without rid fails closed, counted
                return self._fault("bad_frame")
            self._failures = 0
            return reply

    def _start(self):
        win = sys.platform == "win32"
        proc = subprocess.Popen(self._argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,  # nosec B603
                                stderr=subprocess.PIPE, env=child_env(self._venv), cwd=str(self._cwd),
                                shell=False, start_new_session=not win,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if win else 0)
        # shortcut: the engine runs briefly before it joins the job; fine while it spawns children only per request
        self._job = _new_job(proc)
        self._proc, self._replies, self._stopped = proc, queue.Queue(maxsize=1), threading.Event()
        self._tail = collections.deque(maxlen=STDERR_LINES)
        threading.Thread(target=_pump_frames, args=(proc.stdout, self._replies, self._stopped), daemon=True).start()
        threading.Thread(target=_pump_stderr, args=(proc.stderr, self._tail), daemon=True).start()

    def _stop(self):
        proc, self._proc = self._proc, None
        job, self._job = self._job, None
        self._stopped.set()  # frees a pump that holds a frame for the abandoned queue
        self._replies = queue.Queue(maxsize=1)  # K68b: no queued or held frame outlives a failure
        _close_job(job)
        if proc is not None:
            _end_tree(proc)  # fallback when there is no job

    def _fault(self, reason):
        self._stop()
        return Refused("engine_down", reason) if self._failed() else Refused(reason)

    def _failed(self) -> bool:
        self._failures += 1
        if self._failures >= 2:
            now = self._now()
            self._down_until = float("inf") if now is None else now + BACKOFF_SECONDS  # a broken clock stays down
            return True
        return False

    def _now(self):
        """One clock reading as a finite float, or None when the clock raises or is not a finite number."""
        try:
            now = self._clock()
            if type(now) not in (int, float):
                return None
            now = float(now)
            return now if now - now == 0 else None  # nan and inf fail this
        except Exception:  # noqa: BLE001 - a broken clock
            return None


def build(venv, script, *, args=(), timeout, clock=time.monotonic):
    """Engine, Refused("relative_path") for an existing script given by a relative path, or
    Refused("no_engine") when unconfigured, missing or the clock is not callable. Never raises."""
    try:
        if not venv or not script or type(args) is not tuple or any(type(a) is not str for a in args):
            return Refused("no_engine")
        if type(timeout) not in (int, float) or not 0 < timeout <= 3600:
            return Refused("no_engine")
        if not callable(clock):
            return Refused("no_engine")
        venv, script = Path(venv), Path(script)
        python = _bin_dir(venv) / ("python.exe" if sys.platform == "win32" else "python")
        if not venv.is_dir() or not python.is_file() or not script.is_file():
            return Refused("no_engine")
        if not script.is_absolute():  # argv runs with cwd=script.parent, so a relative path would resolve twice
            return Refused("relative_path")
        venv, script = venv.resolve(), script.resolve()
        python = _bin_dir(venv) / ("python.exe" if sys.platform == "win32" else "python")
        return Engine(python, script, venv, args, float(timeout), clock)
    except Exception:  # noqa: BLE001
        return Refused("no_engine")


class Stt:
    """Transcriber engine: Path -> str, or Refused."""

    def __init__(self, engine: Engine):
        self.engine = engine

    def __call__(self, path):
        if not isinstance(path, (str, Path)) or not str(path):
            return Refused("bad_input")
        return self.engine.request("stt", {"op": "stt", "path": str(path)})


class Tts:
    """Speaker engine: speak(str) -> WAV bytes, or Refused."""

    def __init__(self, engine: Engine):
        self.engine = engine

    def speak(self, text):
        if type(text) is not str or not text:
            return Refused("bad_input")
        return self.engine.request("tts", {"op": "tts", "text": text})


def stt(venv, script, *, args=(), timeout=TIMEOUTS["stt"], clock=time.monotonic):
    engine = build(venv, script, args=args, timeout=timeout, clock=clock)
    return engine if isinstance(engine, Refused) else Stt(engine)


def tts(venv, script, *, args=(), timeout=TIMEOUTS["tts"], clock=time.monotonic):
    engine = build(venv, script, args=args, timeout=timeout, clock=clock)
    return engine if isinstance(engine, Refused) else Tts(engine)
