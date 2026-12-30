"""Offline WAV-to-draft queue for a caller-owned local talk/stt spool."""

from __future__ import annotations

import math
import os
import re
import secrets
import struct
import threading
import time
import unicodedata
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from jarvis import talk_home

_RATE = 16_000
_MIN_FRAMES = 4_800
_MAX_FRAMES = 30 * 60 * _RATE
_MAX_WAV_BYTES = 64 * 1024 * 1024
_MAX_ENGINE_TEXT = 1024 * 1024
_MAX_DRAFT = 32_000
_PER_SOURCE = True  # rollback: False restores the one shared waiting cap _MAX_WAITING and plain FIFO
_MAX_WAITING = 4
_MAX_WAITING_PER_SOURCE = 2
_SOURCES = ("pc", "phone")
_MAX_ABANDONED = 2
_MAX_RESULTS = 8
_RESULT_TTL = 600
_ID = re.compile(r"[0-9a-f]{32}")
_SPOOL_FILE = re.compile(r"[0-9a-f]{32}\.(wav|part)")
_PCM = (1, 1, _RATE, _RATE * 2, 2, 16)
_EXTENSIBLE_PCM = bytes.fromhex("0100000000001000800000aa00389b71")


@dataclass(frozen=True)
class Limits:
    max_wav_bytes: int = _MAX_WAV_BYTES


@dataclass(frozen=True)
class Refusal:
    reason: str


@dataclass(frozen=True)
class Result:
    status: str
    text: str | None = field(default=None, repr=False)
    truncated: bool = False
    corrected: bool = False
    reason: str | None = None


@dataclass(frozen=True)
class _Job:
    path: Path
    seconds: float
    source: str = "pc"


@dataclass
class _Call:
    finished_at: float | None = None
    abandoned: bool = False
    text: object = field(default=None, repr=False)
    reason: str | None = None
    # Set by the helper after the fields above, without the condition lock.
    done: threading.Event = field(default_factory=threading.Event, repr=False)
    # Per-call only: stamp+publish is atomic against the waiter's abandon check.
    stamp: threading.Lock = field(default_factory=threading.Lock, repr=False)


_UNKNOWN = Result("unknown")
_PENDING = Result("pending")


def _pcm_format(wav: bytes, start: int, size: int) -> bool:
    if size < 16:
        return False
    fields = struct.unpack_from("<HHIIHH", wav, start)
    if fields == _PCM:
        return size == 16 or (size == 18 and wav[start + 16:start + 18] == b"\0\0")
    return (
        size == 40 and fields[0] == 0xFFFE and fields[1:] == _PCM[1:]
        and struct.unpack_from("<HH", wav, start + 16) == (22, 16)
        and wav[start + 24:start + 40] == _EXTENSIBLE_PCM
    )


def _wav_seconds(wav: bytes, cap: int) -> float | Refusal:
    if type(wav) is not bytes:
        return Refusal("not_bytes")
    if len(wav) > cap:
        return Refusal("wav_too_large")
    invalid = Refusal("invalid_wav")
    if len(wav) < 44 or wav[:4] != b"RIFF" or wav[8:12] != b"WAVE":
        return invalid
    if struct.unpack_from("<I", wav, 4)[0] != len(wav) - 8:
        return invalid

    pcm = False
    frames = None
    offset = 12
    while offset + 8 <= len(wav):
        kind, size = struct.unpack_from("<4sI", wav, offset)
        start = offset + 8
        offset = start + size + size % 2
        if offset > len(wav):
            return invalid
        if kind == b"fmt ":
            if pcm or not _pcm_format(wav, start, size):
                return invalid
            pcm = True
        elif kind == b"data":
            if not pcm or frames is not None or size % 2:
                return invalid
            frames = size // 2
    if offset != len(wav) or frames is None:
        return invalid
    if not _MIN_FRAMES <= frames <= _MAX_FRAMES:
        return Refusal("wav_duration")
    return frames / _RATE


def _spool_path(value: str | Path) -> Path:
    raw = os.fspath(value)
    if not isinstance(talk_home.layout(raw.replace("/", os.sep)), talk_home.Layout):
        raise ValueError("invalid_spool")
    path = Path(raw)
    parts = tuple(os.path.normcase(part) for part in path.parts[1:])
    if ("talk", "stt") not in zip(parts, parts[1:]):
        raise ValueError("invalid_spool")
    for parent in (*reversed(path.parents), path):
        talk_home._plain_folder(parent, os.lstat, None, "FOLDER_NOT_FOLDER")
    if path.resolve() != path:
        raise ValueError("invalid_spool")
    return path


def _write_audio(path: Path, audio: bytes) -> None:
    staging = path.with_suffix(".part")
    with staging.open("xb") as stream:
        stream.write(audio)
    os.replace(staging, path)


def _engine_timeout(audio_seconds: float) -> float:
    return max(130, 2 * audio_seconds)  # DICTREASON1: above the worker's 120 s, so a cold model load is waited for


def _clean(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return "".join(
        ch for ch in text if ch == "\n" or not unicodedata.category(ch).startswith("C")
    )


class Transcriber:
    """One worker per spool. Pass Glossary.correct and a monotonic seconds clock.

    Construction returns a Refusal on invalid configuration or a spool error.
    A spool is exclusive to the instance until close. Drafts live in memory
    only. Close discards drafts and cancels queued and active work.

    Each source ("pc", "phone") has its own waiting cap; a full source is refused
    "busy" while the other still queues. Order is round-robin: FIFO within a
    source, and the worker takes the other source next when it has a job waiting,
    so neither source waits behind more than one job of the other.
    """

    def __new__(
        cls,
        engine: Callable[[Path], str] | None,
        corrector: Callable[[str], tuple[str, list]] | None,
        clock: Callable[[], float],
        spool_dir: str | Path,
        limits: Limits,
    ) -> Transcriber | Refusal:
        if (
            type(limits) is not Limits or type(limits.max_wav_bytes) is not int
            or not 0 < limits.max_wav_bytes <= _MAX_WAV_BYTES or not callable(clock)
            or (engine is not None and not callable(engine))
            or (corrector is not None and not callable(corrector))
        ):
            return Refusal("invalid_config")
        try:
            spool = _spool_path(spool_dir)
        except OSError:
            return Refusal("spool_error")
        except Exception:
            return Refusal("invalid_spool")

        obj = super().__new__(cls)
        try:
            obj._start(engine, corrector, clock, spool, limits)
        except talk_home._Refused as err:
            return Refusal("spool_busy" if err.refusal.code == "LOCK_BUSY" else "spool_error")
        except (OSError, RuntimeError):
            return Refusal("spool_error")
        return obj

    def _start(self, engine, corrector, clock, spool, limits):
        self._engine = engine
        self._corrector = corrector
        self._clock = clock
        self._last_now = -math.inf
        self._spool = spool
        self._limits = limits
        self._condition = threading.Condition()
        self._queue: deque[_Job] = deque()
        self._last_source: str | None = None
        self._running: _Job | None = None  # the last job taken from the queue
        self._pending: dict[str, bool] = {}
        self._results: dict[str, tuple[float, Result]] = {}
        self._leftovers: set[Path] = set()
        self._abandoned_paths: set[Path] = set()
        self._closed = False
        self._worker_stopped = False
        self._counts = dict(accepted=0, done=0, failed=0, abandoned=0,
                            corrector_failed=0, cleanup_failed=0)

        spool.mkdir(parents=True, exist_ok=True)
        self._guard = talk_home._guard(spool, os.lstat)
        self._guard.__enter__()
        try:
            for path in spool.iterdir():
                if _SPOOL_FILE.fullmatch(path.name):
                    self._remove_audio(path)
            self._worker = threading.Thread(target=self._work, daemon=True)
            self._worker.start()
        except BaseException:
            self._guard.__exit__(None, None, None)
            raise

    @property
    def counters(self) -> dict[str, int]:
        with self._condition:
            return self._counts.copy()

    def submit(self, wav_bytes: bytes, source: str = "pc") -> str | Refusal:
        if type(source) is not str or source not in _SOURCES:
            return Refusal("bad_source")
        if self._engine is None:
            return Refusal("no_engine")
        with self._condition:
            if self._closed:
                return Refusal("closed")
            if self._leftovers:
                return Refusal("cleanup_pending")
            if self._counts["abandoned"] >= _MAX_ABANDONED:
                return Refusal("engine_stuck")
            seconds = _wav_seconds(wav_bytes, self._limits.max_wav_bytes)
            if isinstance(seconds, Refusal):
                return seconds
            if _PER_SOURCE:
                full = sum(job.source == source for job in self._queue) >= _MAX_WAITING_PER_SOURCE
            else:
                full = len(self._queue) >= _MAX_WAITING
            if full:
                return Refusal("busy")
            try:
                job_id = secrets.token_hex(16)
                path = self._spool / (job_id + ".wav")
                if (job_id in self._pending or job_id in self._results or path.exists()
                        or path.with_suffix(".part").exists()):
                    return Refusal("id_collision")
            except OSError:
                return Refusal("spool_error")
            try:
                _write_audio(path, wav_bytes)
            except OSError:
                self._remove_audio(path.with_suffix(".part"))
                return Refusal("spool_error")
            self._queue.append(_Job(path, seconds, source))
            self._pending[job_id] = True
            self._counts["accepted"] += 1
            self._condition.notify_all()
            return job_id

    def result(self, job_id: str) -> Result:
        if type(job_id) is not str or not _ID.fullmatch(job_id):
            return _UNKNOWN
        with self._condition:
            self._prune()
            if self._pending.get(job_id):
                return _PENDING
            return self._results.get(job_id, (0, _UNKNOWN))[1]

    def engine_limit(self, job_id: str) -> float | None:
        """None while job_id waits in the queue; else the seconds its engine run may take, 0.0 for any other id."""
        with self._condition:
            if type(job_id) is not str or not self._pending.get(job_id):
                return 0.0
            job = self._running
            return _engine_timeout(job.seconds) if job is not None and job.path.stem == job_id else None

    def forget(self, job_id: str) -> Result:
        if type(job_id) is not str or not _ID.fullmatch(job_id):
            return _UNKNOWN
        with self._condition:
            self._prune()
            if job_id in self._pending:
                if not self._pending[job_id]:
                    return _UNKNOWN
                for job in self._queue:
                    if job.path.stem == job_id:  # not started: its place is free for the next message at once
                        self._queue.remove(job)
                        del self._pending[job_id]
                        self._remove_audio(job.path)
                        return Result("forgotten")
                self._pending[job_id] = False
            elif self._results.pop(job_id, None) is None:
                return _UNKNOWN
            return Result("forgotten")

    def close(self) -> Refusal | None:
        with self._condition:
            # Retry even after the worker released the spool guard: only our known leftovers.
            if self._closed:
                self._retry_cleanup()
                self._release_spool_if_idle()
            self._closed = True
            self._results.clear()
            self._pending.clear()
            self._condition.notify_all()
        if threading.current_thread() is not self._worker:
            self._worker.join()
        with self._condition:
            if self._leftovers:
                return Refusal("cleanup_failed")

    def _prune(self) -> float | None:
        try:
            now = self._clock()
            if type(now) not in (int, float) or not math.isfinite(now):
                self._results.clear()
                return None
        except BaseException:
            self._results.clear()
            return None
        self._last_now = max(self._last_now, now)
        for job_id, (expires, _) in tuple(self._results.items()):
            if expires <= self._last_now:
                del self._results[job_id]
        return self._last_now

    def _wait(self, timeout: float | None = None) -> None:
        now = self._prune()
        if self._results:
            expires, _ = next(iter(self._results.values()))
            until_expiry = expires - now
            timeout = until_expiry if timeout is None else min(timeout, until_expiry)
        self._condition.wait(timeout)

    def _remove_audio(self, path: Path) -> None:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            self._leftovers.add(path)
            self._counts["cleanup_failed"] += 1
        else:
            self._leftovers.discard(path)

    def _retry_cleanup(self) -> None:
        for path in tuple(self._leftovers):
            self._remove_audio(path)

    def _release_spool_if_idle(self) -> None:
        # A late helper may still retry deletion. Keep its spool exclusive
        # until it finishes or the tracked file is gone.
        if (self._worker_stopped and self._guard is not None
                and self._leftovers.isdisjoint(self._abandoned_paths)):
            guard, self._guard = self._guard, None
            guard.__exit__(None, None, None)

    def _next_job(self) -> _Job:
        """Round-robin under the condition: the oldest job of the other source, else the oldest job."""
        if _PER_SOURCE:
            for job in self._queue:
                if job.source != self._last_source:
                    self._queue.remove(job)
                    self._last_source = job.source
                    return job
        job = self._queue.popleft()
        self._last_source = job.source
        return job

    def _work(self) -> None:
        try:
            while True:
                with self._condition:
                    while not self._closed and not self._queue:
                        self._wait()
                    if self._closed:
                        return
                    job = self._running = self._next_job()
                self._process(job)
        finally:
            with self._condition:
                self._closed = True
                for job in self._queue:
                    self._remove_audio(job.path)
                self._queue.clear()
                self._retry_cleanup()
                self._pending.clear()
                self._results.clear()
                self._worker_stopped = True
                self._release_spool_if_idle()

    def _process(self, job: _Job) -> None:
        with self._condition:
            try:
                raw, reason = self._run_engine(job)
            finally:
                self._remove_audio(job.path)
            if self._closed:
                return
            if reason is None and job.path in self._leftovers:
                reason = "cleanup_failed"
        outcome = Result("failed", reason=reason) if reason else self._draft(raw)
        with self._condition:
            self._counts[outcome.status] += 1
            job_id = job.path.stem
            if not self._pending.pop(job_id, False):
                return
            now = self._prune()
            if now is not None:
                self._results[job_id] = (now + _RESULT_TTL, outcome)
                if len(self._results) > _MAX_RESULTS:
                    del self._results[next(iter(self._results))]

    def _run_engine(self, job: _Job) -> tuple[object, str | None]:
        if self._closed:
            return None, "closed"
        if self._counts["abandoned"] >= _MAX_ABANDONED:
            return None, "engine_stuck"
        call = _Call()
        deadline = time.monotonic() + _engine_timeout(job.seconds)
        helper = threading.Thread(target=self._invoke_engine, args=(job.path, call), daemon=True)
        try:
            helper.start()
        except (OSError, RuntimeError):
            return None, "engine_error"

        while not self._closed and not call.done.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            self._wait(remaining)
        # The helper's own stamp decides, even if the lock was held past the deadline.
        with call.stamp:
            finished_at = call.finished_at if call.done.is_set() else None
            if finished_at is None:
                call.abandoned = True
        if finished_at is None:
            self._abandoned_paths.add(job.path)
        if self._closed:
            return None, "closed"
        if finished_at is None or finished_at > deadline:
            self._counts["abandoned"] += 1
            return None, "timeout"
        return call.text, call.reason

    def _invoke_engine(self, path: Path, call: _Call) -> None:
        try:
            text = self._engine(path)
            reason = None
        except BaseException:
            text, reason = None, "engine_error"
        with call.stamp:
            call.text, call.reason, call.finished_at = text, reason, time.monotonic()
            call.done.set()
        with self._condition:
            if call.abandoned:
                # Windows may deny unlink until the engine's open handle closes.
                if path in self._leftovers:
                    self._remove_audio(path)
                self._abandoned_paths.discard(path)
                self._release_spool_if_idle()
            else:
                self._condition.notify_all()

    def _draft(self, raw: object) -> Result:
        if type(raw) is not str:
            return Result("failed", reason="not_text")
        if len(raw) > _MAX_ENGINE_TEXT:
            return Result("failed", reason="text_too_large")
        text = _clean(raw)
        if not text.strip():
            return Result("failed", reason="empty")
        corrected = False
        if self._corrector is not None:
            try:
                revised, _ = self._corrector(raw)
                if type(revised) is not str:
                    raise ValueError("corrector output must be text")
                if len(revised) > _MAX_ENGINE_TEXT:
                    return Result("failed", reason="text_too_large")
                corrected = revised != raw
                if corrected:
                    text = _clean(revised)
            except BaseException:
                with self._condition:
                    self._counts["corrector_failed"] += 1
        truncated = len(text) > _MAX_DRAFT
        draft = text[:_MAX_DRAFT]
        if not draft.strip():
            return Result("failed", reason="empty")
        return Result("done", draft, truncated, corrected)
