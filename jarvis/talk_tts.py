"""SPEAKJOB1: speech job queue on the Predator (mirror of the STTJOB1 queue).

answer entry_id -> TALKSAY1 text -> TTSNORM1 spoken forms -> sentence chunks -> injected TextToSpeech
-> audio bytes held in memory with a TTL and byte caps; speak_stop(device).

The talk log reader and the TALKREDACT2 check are injected callables. This
module never opens a file, never logs and never prints: audio lives only in
memory and reading an answer writes no log row. One active job per device; a
new request stops the old one (A7c, A8). JOBSRC2: with jobs= (begin/end, e.g.
job_sources.Sources) every job is a "speech" record titled "Sesli okuma",
ended outside the lock when it finishes, fails or is replaced. The first ready chunk raises a
ready(0) event (A6). Public methods never raise; they return a typed Refusal.
"""

import math
import re
import secrets
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass

from jarvis.talk_say import prepare_speech
from jarvis.talk_speech import TextToSpeech
from jarvis.talk_tts_norm import normalize

CHUNK_CHARS = 300
CHUNK_CAP = 2 * 1024 * 1024
JOB_CAP = 16 * 1024 * 1024
TOTAL_CAP = 32 * 1024 * 1024
TTL_SECONDS = 600.0
MAX_RECORDS = 64
MAX_WAIT = 60.0
SECRET_TEXT = "Gizli içerik yazıda."
# The TALKREDACT2 fixed line; a test pins it equal to the source constant.
SECRET_MARK = "[gizli içerik var; PC'de bak]"

_DEVICE = re.compile(r"[a-z0-9_-]{1,64}")
_JOB_ID = re.compile(r"[0-9a-f]{32}")
_PIECE = re.compile(r"[^.!?…\n]*[.!?…]*")


@dataclass(frozen=True)
class Refusal:
    reason: str
    ok: bool = False


@dataclass(frozen=True)
class Started:
    job_id: str
    chunks: int
    ok: bool = True


@dataclass(frozen=True)
class Chunk:
    index: int
    audio: bytes
    last: bool
    ok: bool = True


@dataclass(frozen=True)
class JobState:
    status: str
    ready: int
    total: int
    ok: bool = True


@dataclass(frozen=True)
class Stopped:
    job_id: str | None
    ok: bool = True


@dataclass(frozen=True)
class Event:
    device: str
    job_id: str
    kind: str
    index: int


def _chunks(text):
    """Split at . ! ? … runs or a line end; a longer piece is cut at a space, else hard."""
    out = []
    for piece in _PIECE.findall(text):
        piece = piece.strip()
        while len(piece) > CHUNK_CHARS:
            cut = piece.rfind(" ", 0, CHUNK_CHARS + 1)
            cut = cut if cut > 0 else CHUNK_CHARS
            out.append(piece[:cut].rstrip())
            piece = piece[cut:].strip()
        if piece:
            out.append(piece)
    return out


def _device_ok(device):
    return type(device) is str and _DEVICE.fullmatch(device) is not None


def _job_id_ok(job_id):
    return type(job_id) is str and _JOB_ID.fullmatch(job_id) is not None


class _Job:
    __slots__ = ("device", "job_id", "texts", "audio", "size", "status", "born", "stop", "thread", "src")

    def __init__(self, device, job_id, texts, born):
        self.device, self.job_id, self.texts, self.born = device, job_id, texts, born
        self.audio, self.size, self.status = [], 0, "running"
        self.stop, self.thread, self.src = threading.Event(), None, None


class Speaker:
    """Speech jobs for the Predator service; engine=None constructs and refuses no_engine."""

    def __new__(cls, engine: TextToSpeech | None, read, redact, *, clock=time.monotonic, on_event=None,
                jobs=None):
        if engine is not None and not callable(getattr(engine, "speak", None)):
            return Refusal("bad_engine")
        if not (callable(read) and callable(redact) and callable(clock)):
            return Refusal("bad_config")
        if on_event is not None and not callable(on_event):
            return Refusal("bad_config")
        if jobs is not None and not (callable(getattr(jobs, "begin", None)) and callable(getattr(jobs, "end", None))):
            return Refusal("bad_config")
        self = super().__new__(cls)
        self._engine, self._read, self._redact = engine, read, redact
        self._clock, self._on_event = clock, on_event
        self._src, self._ended = jobs, []  # job records; (record id, ok) ends not yet told
        self._lock = threading.Condition()
        self._jobs = {}
        self._active = {}
        self._total = 0
        self._closed = False
        self.norm_fallbacks = 0  # normalize refusals that fell back to the raw text
        return self

    def start(self, device, entry_id):
        """Open a speech job for one logged answer; returns Started or Refusal."""
        try:
            return self._start(device, entry_id)
        finally:
            self._flush()

    def _start(self, device, entry_id):
        if not _device_ok(device) or type(entry_id) is not int or entry_id < 0:
            return Refusal("bad_request")
        if self._closed:
            return Refusal("closed")
        if self._engine is None:
            return Refusal("no_engine")
        texts = self._texts(entry_id)
        if isinstance(texts, Refusal):
            return texts
        src = self._begin(device)
        with self._lock:
            if self._closed:
                self._ended += [(src, False)] if src is not None else []
                return Refusal("closed")
            now = self._now()
            if now is None:
                self._prune(None)
                self._ended += [(src, False)] if src is not None else []
                return Refusal("clock_error")
            self._prune(now)
            old = self._jobs.get(self._active.pop(device, ""))
            if old is not None:
                self._end(old, "stopped")
            job = _Job(device, secrets.token_hex(16), texts, now)
            job.src = src
            self._jobs[job.job_id] = job
            self._active[device] = job.job_id
            try:
                job.thread = threading.Thread(target=self._run, args=(job,), daemon=True)
                job.thread.start()
            except Exception:
                job.thread = None  # F5: a never-started thread is never joined
                self._end(job, "engine_error")
                return Refusal("engine_error")
            return Started(job.job_id, len(texts))

    def chunk(self, device, job_id, index):
        """Audio of one chunk for the owning device; returns Chunk or Refusal."""
        if type(index) is not int or index < 0:
            return Refusal("bad_request")
        with self._lock:
            job = self._owned(device, job_id)
            if isinstance(job, Refusal):
                return job
            if job.status in ("stopped", "expired"):
                return Refusal(job.status)
            if index < len(job.audio):
                return Chunk(index, job.audio[index], index == len(job.texts) - 1)
            if index >= len(job.texts):
                return Refusal("no_chunk")
            return Refusal("pending" if job.status == "running" else job.status)

    def state(self, device, job_id, wait=0.0):
        """Job status, waiting up to `wait` seconds while it is still running."""
        if type(wait) not in (int, float) or not 0 <= wait <= MAX_WAIT:
            return Refusal("bad_request")
        with self._lock:
            job = self._owned(device, job_id)
            if isinstance(job, Refusal):
                return job
            if wait:
                self._lock.wait_for(lambda: job.status != "running", wait)
            return JobState(job.status, len(job.audio), len(job.texts))

    def speak_stop(self, device):
        """Stop the device's active job; its audio is dropped and no new chunk is made."""
        if not _device_ok(device):
            return Refusal("bad_request")
        with self._lock:
            job = self._jobs.get(self._active.pop(device, ""))
            if job is None:
                return Stopped(None)
            if job.status != "expired":
                self._end(job, "stopped")
        self._flush()
        return Stopped(job.job_id)

    def stop_all(self):
        """TTSBARGE1: new input stops every device's active job and its pending chunks; unlike close, later starts work."""
        with self._lock:
            for device in list(self._active):
                job = self._jobs.get(self._active.pop(device, ""))
                if job is not None and job.status != "expired":
                    self._end(job, "stopped")
        self._flush()
        return Stopped(None)

    def close(self, wait=2.0):
        """Stop every job; later starts refuse "closed". A bad wait refuses and closes nothing.
        F4: one wait budget covers every join; a job thread not ended by its own synthesis (running,
        stopped or expired: it may still be inside engine.speak) and alive after it refuses "still_running"."""
        if type(wait) not in (int, float) or not 0 <= wait <= MAX_WAIT:
            return Refusal("bad_request")
        with self._lock:
            self._closed = True
            self._active.clear()
            jobs = list(self._jobs.values())
            busy = [job for job in jobs if job.status in ("running", "stopped", "expired")]
            for job in jobs:
                if job.status != "expired":
                    self._end(job, "stopped")
        self._flush()
        end, mine = time.monotonic() + wait, threading.current_thread()
        threads = [job.thread for job in jobs if job.thread is not None and job.thread is not mine]
        for thread in threads:
            thread.join(max(0.0, end - time.monotonic()))
        if any(job.thread in threads and job.thread.is_alive() for job in busy):
            return Refusal("still_running")
        return None

    def _texts(self, entry_id):
        try:
            entries = self._read()
            if not isinstance(entries, (list, tuple)):
                return Refusal("log_error")
            entry = next((e for e in entries if isinstance(e, Mapping)
                          and type(e.get("id")) is int and e.get("id") == entry_id), None)
            if entry is None:
                return Refusal("unknown_entry")
            if entry.get("who") != "jarvis" or entry.get("kind") != "text":
                return Refusal("not_answer")
            text = entry.get("text")
        except Exception:
            return Refusal("log_error")
        if type(text) is not str or not text.strip():
            return Refusal("no_text")
        if self._secret(text):
            return [SECRET_TEXT]
        speech = prepare_speech({"text": text})
        if getattr(speech, "ok", False) is not True:
            return Refusal("no_text")
        # SPEAKNORM1: after the secret check; a refused normalize reads the raw text and is counted.
        try:
            spoken = normalize(speech.spoken)
        except Exception:
            spoken = None
        if type(spoken) is not str:
            with self._lock:
                self.norm_fallbacks += 1
            spoken = speech.spoken
        texts = _chunks(spoken)
        return texts if texts else Refusal("no_text")

    def _secret(self, text):
        if SECRET_MARK in text:
            return True
        try:
            return getattr(self._redact(text), "flagged", None) is not False
        except Exception:
            return True

    def _begin(self, device):
        if self._src is None:
            return None
        try:
            got = self._src.begin("speech", "Sesli okuma", stoppable=True, handle=device)
        except Exception:
            return None
        return got if type(got) is str else None  # no record: the speech still runs

    def _flush(self):
        """Tell the job records the ends _end queued; outside the lock, a raising end is dropped."""
        with self._lock:
            ended, self._ended = self._ended, []
        for src, ok in ended:
            try:
                self._src.end(src, ok)
            except Exception:
                pass  # the record stays running; the speech itself is already over

    def _run(self, job):
        try:
            self._speak(job)
        finally:
            self._flush()

    def _speak(self, job):
        for index, text in enumerate(job.texts):
            if job.stop.is_set():
                return
            try:
                audio = self._engine.speak(text)
            except Exception:
                audio = None
            with self._lock:
                self._prune(self._now())
                if job.status != "running":
                    return
                if type(audio) is not bytes or not audio:
                    self._end(job, "engine_error")
                    return
                size = len(audio)
                if size > CHUNK_CAP or job.size + size > JOB_CAP or self._total + size > TOTAL_CAP:
                    self._end(job, "too_large")
                    return
                job.audio.append(audio)
                job.size += size
                self._total += size
                if index == len(job.texts) - 1:
                    self._end(job, "done")
                self._lock.notify_all()
            if index == 0 and self._on_event is not None:
                try:
                    self._on_event(Event(job.device, job.job_id, "ready", 0))
                except Exception:
                    pass  # a broken listener never stops the job

    def _owned(self, device, job_id):
        if not _device_ok(device) or not _job_id_ok(job_id):
            return Refusal("bad_request")
        self._prune(self._now())
        job = self._jobs.get(job_id)
        if job is None:
            return Refusal("unknown_job")
        return job if job.device == device else Refusal("not_yours")

    def _now(self):
        try:
            now = self._clock()
            # float() and isfinite raise OverflowError on a huge int, so they stay inside the try
            if type(now) not in (int, float) or not math.isfinite(now):
                return None
            return float(now)
        except Exception:
            return None

    def _prune(self, now):
        """Expire jobs past the TTL (a broken or backward clock expires all); bound the records."""
        for job in list(self._jobs.values()):
            if job.status != "expired" and (now is None or not 0 <= now - job.born < TTL_SECONDS):
                self._end(job, "expired")
        for job_id in list(self._jobs)[:max(0, len(self._jobs) - MAX_RECORDS)]:
            job = self._jobs[job_id]
            if job.status != "running":
                if job.status != "expired":
                    self._end(job, "expired")  # frees its bytes from _total before the record goes
                del self._jobs[job_id]

    def _end(self, job, status):
        job.status = status
        if job.src is not None:  # the first end only; a replaced or expired job ends its record "done"
            self._ended.append((job.src, status not in ("engine_error", "too_large")))
            job.src = None
        job.stop.set()
        if status in ("stopped", "expired"):
            self._total -= job.size
            job.audio, job.size = [], 0
        self._lock.notify_all()
