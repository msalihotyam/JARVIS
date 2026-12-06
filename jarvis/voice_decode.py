"""Phone voice notes (OGG/Opus) to the 16 kHz mono 16-bit WAV the offline transcriber takes.

The one module that runs ffmpeg (K46): a fixed argv without a shell, our own temp names only, a
minimal environment, a wall-time cap and size caps on both sides. No public function raises; a
failure is a Refused(reason). ffmpeg absent means no wrapper at all, so the phone path stays as it was.
"""

import functools
import os
import secrets
import shutil
import subprocess  # nosec B404 - ffmpeg only, fixed argv, shell=False
from dataclasses import dataclass
from pathlib import Path

MAX_INPUT_BYTES = 20 * 1024 * 1024  # K31
MAX_SECONDS = 30 * 60  # K31
WALL_SECONDS = 120
MAX_WAV_BYTES = 120 * 1024 * 1024
WAV_BYTES_PER_SECOND = 16000 * 2  # 16 kHz, mono, s16
WAV_HEADER_SLACK = 4096  # RIFF header plus ffmpeg's LIST/INFO chunk
WORK_DIR = ("state", "tg_voice_dec")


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
    """str(path) when it is an absolute existing file, else None."""
    if not isinstance(path, (str, Path)) or not str(path):
        return None
    p = Path(path)
    return str(p) if p.is_absolute() and p.is_file() else None


def find_ffmpeg(config_path=None):
    """The configured absolute path, else one PATH lookup; an absolute existing file or None. Never raises."""
    try:
        return _exe(config_path) if config_path is not None else _exe(shutil.which("ffmpeg"))
    except Exception:
        return None


def argv(ffmpeg, src, dst) -> list:
    return [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-protocol_whitelist", "file",
            "-i", str(src), "-vn", "-ac", "1", "-ar", "16000", "-sample_fmt", "s16", "-f", "wav", str(dst)]


def _env(ffmpeg) -> dict:
    """SYSTEMROOT and a PATH of ffmpeg's folder (+ System32) only: no key, token or metered variable."""
    root = os.environ.get("SYSTEMROOT")
    path = [str(Path(ffmpeg).parent)] + ([str(Path(root) / "System32")] if root else [])
    return {"PATH": os.pathsep.join(path), **({"SYSTEMROOT": root} if root else {})}


def _drop(path):
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def decode(src, dst_dir, *, ffmpeg, runner=subprocess.run, limits=Limits()):
    """Path of a fresh WAV in dst_dir, or Refused(reason); the WAV is never left behind on a refusal."""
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
        try:
            # subprocess.run kills the child when the timeout expires
            done = runner(argv(exe, src, dst), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,  # nosec B603
                          stderr=subprocess.DEVNULL, env=_env(exe), timeout=limits.wall_seconds, shell=False,
                          check=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired:
            _drop(dst)
            return Refused("timeout")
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

    def __init__(self, inner, decode_fn, work_dir):
        self._inner, self._decode, self._work = inner, decode_fn, Path(work_dir)

    def submit(self, audio):
        """inner.submit's answer, or Refused(reason) with both temp files gone. Never raises."""
        try:
            if type(audio) is not bytes or len(audio) > MAX_INPUT_BYTES:
                return Refused("format")
            if _is_wav(audio):
                return self._inner.submit(audio)
            if audio[:4] != b"OggS":
                return Refused("format")
            data = self._decoded(audio)
            return data if type(data) is Refused else self._inner.submit(data)
        except Exception:
            return Refused("failed")

    def _decoded(self, audio):
        self._work.mkdir(parents=True, exist_ok=True)
        src, wav = self._work / (secrets.token_hex(16) + ".ogg"), None
        try:
            with open(src, "xb") as fh:
                fh.write(audio)
            wav = self._decode(src, self._work)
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
        return self._inner.result(job)

    def forget(self, job):
        return self._inner.forget(job)


def for_phone(transcriber, talk_dir):
    """The phone's transcriber: transcriber behind the decoder, or None (no queue or no ffmpeg). Never raises."""
    try:
        if transcriber is None:
            return None
        exe = find_ffmpeg()
        if exe is None:
            return None
        return DecodingTranscriber(transcriber, functools.partial(decode, ffmpeg=exe),
                                   Path(talk_dir).joinpath(*WORK_DIR))
    except Exception:
        return None
