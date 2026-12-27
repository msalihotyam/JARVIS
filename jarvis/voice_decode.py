"""Phone voice notes (OGG/Opus) to the 16 kHz mono 16-bit WAV the offline transcriber takes.

The one module that runs ffmpeg (K46): a fixed argv without a shell, our own temp names only, a
minimal environment, a wall-time cap, and size caps on both sides; ffmpeg itself stops the output at
the duration and size bounds while it runs (-t, -fs). No public function raises; a failure is a
Refused(reason). ffmpeg absent, or a queue without an engine, means no wrapper at all, so the phone
path stays as it was.
"""

import functools
import os
import re
import secrets
import shutil
import stat
import subprocess  # nosec B404 - ffmpeg only, fixed argv, shell=False
import time
from dataclasses import dataclass
from pathlib import Path

MAX_INPUT_BYTES = 20 * 1024 * 1024  # K31
MAX_SECONDS = 30 * 60  # K31
WALL_SECONDS = 120
MAX_WAV_BYTES = 120 * 1024 * 1024
WAV_BYTES_PER_SECOND = 16000 * 2  # 16 kHz, mono, s16
WAV_HEADER_SLACK = 4096  # RIFF header plus ffmpeg's LIST/INFO chunk
WORK_DIR = ("state", "tg_voice_dec")
_OURS = re.compile(r"[0-9a-f]{32}\.(?:ogg|wav)")  # the only names this module creates


@dataclass(frozen=True)
class Refused:
    reason: str


@dataclass(frozen=True)
class Limits:
    max_input_bytes: int = MAX_INPUT_BYTES
    max_seconds: int = MAX_SECONDS
    wall_seconds: int = WALL_SECONDS
    max_wav_bytes: int = MAX_WAV_BYTES


_CAPS = {"max_input_bytes": MAX_INPUT_BYTES, "max_seconds": MAX_SECONDS, "wall_seconds": WALL_SECONDS,
         "max_wav_bytes": MAX_WAV_BYTES}


def _limits_ok(limits) -> bool:
    if type(limits) is not Limits:
        return False
    return all(type(getattr(limits, k)) is int and 0 < getattr(limits, k) <= cap for k, cap in _CAPS.items())


def _exe(path):
    """str(path) when it is an absolute existing file (an .exe on Windows), else None."""
    if not isinstance(path, (str, Path)) or not str(path):
        return None
    p = Path(path)
    if os.name == "nt" and p.suffix.lower() != ".exe":
        return None  # a .cmd/.bat shim would run through cmd.exe
    return str(p) if p.is_absolute() and p.is_file() else None


def find_ffmpeg(config_path=None):
    """The configured absolute path, else one PATH lookup; an absolute existing file or None. Never raises."""
    try:
        return _exe(config_path) if config_path is not None else _exe(shutil.which("ffmpeg"))
    except Exception:
        return None


def _argv(ffmpeg, src, dst, limits) -> list:
    # -t and -fs one past the caps: ffmpeg stops there, and the size checks still tell too_long from too_big
    return [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-protocol_whitelist", "file",
            "-i", str(src), "-vn", "-ac", "1", "-ar", "16000", "-sample_fmt", "s16",
            "-t", str(limits.max_seconds + 1), "-fs", str(limits.max_wav_bytes + 1), "-f", "wav", str(dst)]


def _env(ffmpeg) -> dict:
    """SYSTEMROOT and a PATH of ffmpeg's folder (+ System32) only: no key, token or metered variable."""
    root = os.environ.get("SYSTEMROOT")
    path = [str(Path(ffmpeg).parent)] + ([str(Path(root) / "System32")] if root else [])
    return {"PATH": os.pathsep.join(path), **({"SYSTEMROOT": root} if root else {})}


def _drop(path):
    try:
        path.unlink(missing_ok=True)
    except Exception:  # nosec B110 - OSError, or ValueError for a NUL in the path: nothing to remove
        pass


def _linked(path) -> bool:
    """True for a symlink, junction or other reparse point (never followed); an unreadable entry counts."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    except Exception:
        return True
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _work_ok(work) -> bool:
    return not (_linked(work.parent) or _linked(work))


def _sweep(work):
    """Our own temp files a stopped host left; nothing through a link, no other name."""
    try:
        if not _work_ok(work) or not work.is_dir():
            return
        for p in work.iterdir():
            if _OURS.fullmatch(p.name) and not _linked(p) and p.is_file():
                _drop(p)
    except Exception:  # nosec B110 - a sweep failure leaves files, never stops the phone
        pass


def _kill_tree(proc, runner):
    """End ffmpeg and anything it started: taskkill /T /F on Windows, then kill() (the POSIX path too)."""
    root = os.environ.get("SYSTEMROOT")
    if os.name == "nt" and root:
        try:
            runner([str(Path(root) / "System32" / "taskkill.exe"), "/T", "/F", "/PID", str(int(proc.pid))],  # nosec B603
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10,
                   shell=False, check=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except Exception:  # nosec B110 - kill() below still ends ffmpeg itself
            pass
    for step in (proc.kill, lambda: proc.wait(timeout=10)):
        try:
            step()
        except Exception:  # nosec B110 - already gone
            pass


def _watched(proc, cancel, wall, runner, clock=time.monotonic):
    """ffmpeg's exit code, or "stopped"/"timeout" once its process tree is ended."""
    end = clock() + wall
    while True:
        if cancel.is_set() or clock() >= end:
            _kill_tree(proc, runner)
            return "stopped" if cancel.is_set() else "timeout"
        try:
            code = proc.wait(timeout=0.2)
        except subprocess.TimeoutExpired:
            continue
        if cancel.is_set() or clock() >= end:  # set during the last wait: the output is not taken
            return "stopped" if cancel.is_set() else "timeout"
        return code


def decode(src, dst_dir, *, ffmpeg, runner=subprocess.run, limits=Limits(), cancel=None, popen=subprocess.Popen):
    """Path of a fresh WAV in dst_dir, or Refused(reason); the WAV is never left behind on a refusal.

    With cancel (an Event) and the default runner, or an injected popen, ffmpeg runs under popen and a set
    cancel ends its process tree: Refused("stopped"). An injected runner alone is still the one called; cancel
    is then checked before and after it."""
    dst = None
    try:
        if not _limits_ok(limits):
            return Refused("limits")
        exe = _exe(ffmpeg)
        if exe is None:
            return Refused("no_ffmpeg")
        src = Path(src)
        if not src.is_file():
            return Refused("input")
        if src.stat().st_size > limits.max_input_bytes:
            return Refused("too_big")
        dst = Path(dst_dir) / (secrets.token_hex(16) + ".wav")  # not created: without -y ffmpeg will not overwrite
        if cancel is not None and (runner is subprocess.run or popen is not subprocess.Popen):
            proc = popen(_argv(exe, src, dst, limits), stdin=subprocess.DEVNULL,  # nosec B603
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=_env(exe), shell=False,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            try:
                code = _watched(proc, cancel, limits.wall_seconds, runner)
            except Exception:
                _kill_tree(proc, runner)  # no ffmpeg outlives a failure; the except below drops dst
                raise
            if code in ("stopped", "timeout"):
                _drop(dst)
                return Refused(code)
            done = subprocess.CompletedProcess([], code)
        else:
            if cancel is not None and cancel.is_set():
                return Refused("stopped")
            try:
                # subprocess.run kills the child when the timeout expires
                done = runner(_argv(exe, src, dst, limits), stdin=subprocess.DEVNULL,  # nosec B603
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=_env(exe),
                              timeout=limits.wall_seconds, shell=False, check=False,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except subprocess.TimeoutExpired:
                _drop(dst)
                return Refused("stopped" if cancel is not None and cancel.is_set() else "timeout")
            if cancel is not None and cancel.is_set():
                _drop(dst)
                return Refused("stopped")
        if getattr(done, "returncode", None) != 0 or not dst.is_file():
            _drop(dst)
            return Refused("decode")
        size = dst.stat().st_size
        if size > limits.max_wav_bytes:
            _drop(dst)
            return Refused("too_big")
        if size > limits.max_seconds * WAV_BYTES_PER_SECOND + WAV_HEADER_SLACK:
            _drop(dst)
            return Refused("too_long")
        with open(dst, "rb") as fh:
            head = fh.read(12)
        if head[:4] != b"RIFF" or head[8:12] != b"WAVE":
            _drop(dst)
            return Refused("decode")
        return dst
    except Exception:
        if dst is not None:
            _drop(dst)
        return Refused("failed")


def _is_wav(audio) -> bool:
    return audio[:4] == b"RIFF" and audio[8:12] == b"WAVE"


class DecodingTranscriber:
    """The transcriber surface over inner: WAV passes through, OGG is decoded first, anything else is refused."""

    cancellable = True  # submit(audio, cancel=Event): a set cancel ends the decoder's process tree

    def __init__(self, inner, decode_fn, work_dir):
        self._inner, self._decode = inner, decode_fn
        try:
            self._work = Path(work_dir)
        except Exception:
            self._work = None  # every OGG is then refused "failed"

    def submit(self, audio, *, cancel=None, source="pc"):
        """inner.submit's answer, or Refused(reason) with both temp files gone. Never raises.
        source goes to inner unchanged (inner refuses a bad one); "pc" keeps the plain call an older inner takes."""
        try:
            if type(audio) is not bytes or len(audio) > MAX_INPUT_BYTES:
                return Refused("format")
            if _is_wav(audio):
                return self._queue(audio, source)
            if audio[:4] != b"OggS":
                return Refused("format")
            data = self._decoded(audio, cancel)
            return data if type(data) is Refused else self._queue(data, source)
        except Exception:
            return Refused("failed")

    def _queue(self, data, source):
        return self._inner.submit(data) if type(source) is str and source == "pc" else self._inner.submit(data, source=source)

    def _decoded(self, audio, cancel=None):
        if not _work_ok(self._work):
            return Refused("workdir")
        self._work.mkdir(parents=True, exist_ok=True)
        if not _work_ok(self._work):
            return Refused("workdir")
        src, wav = self._work / (secrets.token_hex(16) + ".ogg"), None
        try:
            with open(src, "xb") as fh:
                fh.write(audio)
            wav = self._decode(src, self._work) if cancel is None else self._decode(src, self._work, cancel=cancel)
            if type(wav) is Refused:
                return wav
            if not isinstance(wav, Path) or wav.parent != self._work:
                wav = None  # never delete a path we did not name
                return Refused("decode")
            if wav.stat().st_size > MAX_WAV_BYTES:
                return Refused("too_big")
            with open(wav, "rb") as fh:
                data = fh.read(MAX_WAV_BYTES + 1)
            return data if len(data) <= MAX_WAV_BYTES and _is_wav(data) else Refused("decode")
        finally:
            _drop(src)
            if isinstance(wav, Path):
                _drop(wav)

    def result(self, job):
        try:
            return self._inner.result(job)
        except Exception:
            return None  # unknown job

    def engine_limit(self, job):
        """inner's answer (None: the job still waits); 0.0 when inner cannot tell. Never raises."""
        try:
            return self._inner.engine_limit(job)
        except Exception:
            return 0.0

    def forget(self, job):
        try:
            return self._inner.forget(job)
        except Exception:
            return None


def for_phone(transcriber, talk_dir):
    """The phone's transcriber: transcriber behind the decoder, or None (no queue, no engine bound, or no
    ffmpeg). Sweeps the work folder of a stopped host's temp files first. Never raises."""
    try:
        work = Path(talk_dir).joinpath(*WORK_DIR)
        _sweep(work)
        # talk_stt.Transcriber binds its engine only at construction: None means every upload is "no_engine"
        if transcriber is None or getattr(transcriber, "_engine", True) is None:
            return None
        exe = find_ffmpeg()
        if exe is None:
            return None
        return DecodingTranscriber(transcriber, functools.partial(decode, ffmpeg=exe), work)
    except Exception:
        return None
