"""JOBSRC1: real job sources for JOBREG1 and their stoppers for JOBSTOP1.

Sources keeps one record per job (start/end, JOBREG1 Job) and owns the
JOBSTOP1 engine. Kinds and their stop paths:
  brain_turn     the brain runner's cancel(); BrainTurns wraps the brain port and, before
                 the brain call, links the turn's record key to its job root in
                 <talk_state>/turn_jobs.jsonl (TURNJOBLINK1); no link, no turn
  speech         Speaker.speak_stop(device); speech_stopper()
  send_to_phone  cancel only before sending started, then "already_sent"
  phone_media    the media worker's cancel(uid) through queue.move; PhoneMedia
  dictation      no cancel path: stoppable=False -> "not_stoppable"
Wrappers at the service setup point: BrainTurns (brain port), Dictations (transcription
queue), PhoneSends (Telegram client of the phone sender); they pass the wrapped object's
own answers and exceptions through.
Public functions never raise; a refusal is this module's Refused(reason).
"""

import dataclasses
import os
import secrets
import threading
import time
import unicodedata
from pathlib import Path

from jarvis import brain_out, brain_port
from jarvis import job_registry as jr
from jarvis import job_stop as js
from jarvis import turn_jobs

ELLIPSIS = "…"
NO_CANCEL_KINDS = ("dictation",)
PHONE_MEDIA_TITLES = {"voice": "Telefon sesi", "photo": "Telefon fotoğrafı", "document": "Telefon dosyası"}
Refused = js.Refused  # the engine reads only its own Refused as a stopper refusal


def title(text, default="job"):
    """JOBREG1 title from record text: control/invisible chars -> space, <= 120 chars cut with "…"."""
    if type(text) is not str:
        return default
    clean = "".join(" " if unicodedata.category(c).startswith("C") or c in jr._INVISIBLE else c for c in text)
    clean = " ".join(clean.split())
    if len(clean) > jr.TITLE_CAP:
        clean = clean[:jr.TITLE_CAP - 1].rstrip() + ELLIPSIS
    return clean if jr._title_ok(clean) else default


def _not_stoppable(job):
    return Refused("not_stoppable")


class Sources:
    """Job records + the stop engine; one per service."""

    def __init__(self, engine, clock):
        self._engine, self._clock = engine, clock
        self._lock = threading.Lock()
        self._jobs = {}  # id -> jr.Job, insertion order
        self._handles = {}  # id -> what the kind's stopper needs (a speech device)
        self._sent, self._cancelled = set(), set()

    def _now(self):
        try:
            now = self._clock()
            if type(now) not in (int, float):
                return None
            ms = int(now * 1000)
            return ms if 0 <= ms < 2**63 else None
        except Exception:  # a broken clock (also OverflowError/ValueError) refuses, never raises
            return None

    def register(self, kind, stopper):
        """Bind the stopper for kind; None or Refused."""
        got = self._engine.register(kind, stopper)
        return Refused(got.reason) if got is not None else None

    def begin(self, kind, text, *, stoppable, parent=None, handle=None):
        """Start a running job; its id, or Refused (e.g. "stopped_root")."""
        now = self._now()
        if now is None:
            return Refused("clock_error")
        job = jr.make_job(f"{kind}-{secrets.token_hex(8)}", kind, title(text, kind), "running",
                          parent, stoppable, now, None)
        if isinstance(job, jr.Refused):
            return Refused(job.reason)
        with self._lock:
            got = self._engine.start(job)
            if got is not None:
                return Refused(got.reason)
            self._jobs[job.id] = job
            if handle is not None:
                self._handles[job.id] = handle
        return job.id

    def _set(self, job, state, now):
        ended = max(now if now is not None else job.started, job.started) if state in jr.ENDED_STATES else None
        got = jr.make_job(job.id, job.kind, job.title, state, job.parent, job.stoppable, job.started, ended)
        if not isinstance(got, jr.Refused):
            self._jobs[job.id] = got

    def _prune(self):
        ended = [i for i, j in self._jobs.items() if j.state in jr.ENDED_STATES]
        for job_id in ended[:max(0, len(ended) - jr.DONE_LIMIT)]:
            del self._jobs[job_id]
            self._handles.pop(job_id, None)
            self._sent.discard(job_id)
            self._cancelled.discard(job_id)

    def recovered(self, roots):
        """UNKVIS2R2: one terminal "unknown_outcome" brain_turn row per {turn: root} that startup
        recovery read; never through the engine, never stoppable, an id already held is kept.
        The count added, or Refused."""
        if type(roots) is not dict:
            return Refused("bad roots")
        now = self._now()
        if now is None:
            return Refused("clock_error")
        added = 0
        with self._lock:
            fresh = {}  # root -> turn, first turn wins; filtered before the cap so bad rows never crowd out good ones
            for turn, root in list(roots.items()):
                if turn_jobs.turn_ok(turn) and jr._id_ok(root) and root not in self._jobs and root not in fresh:
                    fresh[root] = turn
            for root, turn in list(fresh.items())[-jr.DONE_LIMIT:]:  # roots arrive oldest first: keep the newest
                job = jr.make_unknown_outcome(root, "brain_turn", title("Tur " + turn[6:], "brain_turn"), now, now)
                if type(job) is jr.Job:
                    self._jobs[root] = job
                    added += 1
            self._prune()
        return added

    def end(self, job_id, ok):
        """The job ended on its own: done/failed, or stopped when a stop reached it."""
        now = self._now()
        with self._lock:
            job = self._jobs.get(job_id) if type(job_id) is str else None
            if job is None:
                return Refused("unknown job")
            if job.state not in jr.ENDED_STATES:
                stopped = job_id in self._cancelled or self._engine.states().get(job_id) in (js.PENDING, js.CONFIRMED)
                self._set(job, "stopped" if stopped or job.state == "stopping" else ("done" if ok is True else "failed"), now)
            self._engine.finish(job_id)
            self._prune()
        return None

    def stop(self, job_id):
        """Stop a job tree (JOBSTOP1); the StopResult, or Refused."""
        result = self._engine.stop(job_id)
        if isinstance(result, (js.Refused, jr.Refused)):
            return Refused(result.reason)
        now = self._now()
        with self._lock:
            items = tuple(dataclasses.replace(o, reason="already_sent")
                          if o.state == "stop_failed" and o.id in self._sent else o for o in result.items)
            if items != result.items:
                reason = result.reason
                if reason == "refused" and not any(o.reason == "refused" for o in items):
                    reason = "already_sent"
                result = dataclasses.replace(result, reason=reason, items=items)
            for o in result.items:
                job = self._jobs.get(o.id)
                if job is None:
                    continue
                if o.state == js.CONFIRMED:
                    self._set(job, "stopped", now if job.ended is None else job.ended)  # stopped wins over failed
                elif job.state not in jr.ENDED_STATES and o.state in ("stopping", "stop_failed"):
                    self._set(job, o.state, now)
        return result

    def handle(self, job_id):
        with self._lock:
            return self._handles.get(job_id)

    def jobs(self):
        """Job records (feed jr.build_view)."""
        with self._lock:
            return list(self._jobs.values())

    # send_to_phone: cancel only before sending started; no recall afterwards.
    def sending(self, job_id):
        """Mark that sending starts now; Refused("stopped") if a stop came first (then do not send)."""
        with self._lock:
            if job_id in self._cancelled:
                return Refused("stopped")
            if job_id not in self._jobs:
                return Refused("unknown job")
            self._sent.add(job_id)
        return None

    def _phone_stopper(self, job):
        with self._lock:
            if job.id in self._sent:
                return Refused("already_sent")
            self._cancelled.add(job.id)
        return js.CONFIRMED

    def send_to_phone(self, text, send):
        """Run one phone send as a job; send's answer, or Refused."""
        job_id = self.begin("send_to_phone", text, stoppable=True)
        if isinstance(job_id, Refused):
            return job_id
        gate = self.sending(job_id)
        if gate is not None:
            self.end(job_id, False)
            return gate
        try:
            got = send(text)
        except Exception:
            self.end(job_id, False)
            return Refused("send_error")
        self.end(job_id, True)
        return got


def make(talk_state, clock=time.time, limit=js.DEFAULT_LIMIT):
    """Sources over <talk_state>/job_stops.jsonl with the fixed stoppers bound; or Refused."""
    engine = js.make_engine(jr.FileStopMarkStore(talk_state), limit)
    if isinstance(engine, (js.Refused, jr.Refused)):
        return Refused(engine.reason)
    if not callable(clock):
        return Refused("bad argument")
    sources = Sources(engine, clock)
    sources.register("send_to_phone", sources._phone_stopper)
    for kind in NO_CANCEL_KINDS:
        sources.register(kind, _not_stoppable)
    sources.register("phone_media", _not_stoppable)  # refused until PhoneMedia binds its own stopper
    sources._links = turn_jobs.FileTurnLinks(talk_state)  # no I/O until the first linked turn
    return sources


def speech_stopper(speaker, sources):
    """Stopper for speech jobs begun with handle=<device>: Speaker.speak_stop(device)."""
    def stop(job):
        got = speaker.speak_stop(sources.handle(job.id))
        return js.CONFIRMED if getattr(got, "ok", False) is True else Refused(getattr(got, "reason", "refused"))
    return stop



def _protected_name(path) -> bool:
    """BRAINOUTCHIP1RFIX2: the serve side's --out-root name check, built on the same one protected-name list
    (pinned equal to it in tests/test_brain_out_chip.py). Windows trailing dots/spaces and ":stream" are cut
    first; any doubt is True. No file is opened."""
    try:
        import re

        from jarvis import brain_fs  # the repo's one protected-name list
        segs = [seg.split(":")[0].rstrip(". ") for seg in re.split(r"[\\/]", path)]
        return brain_fs._refused_name([brain_fs._fold(seg) for seg in segs if seg])
    except Exception:
        return True


def out_root(root, home):
    """BRAINOUTCHIP1: brain_out.DEFAULT_ROOT when the serve side would accept it for this --root/--home, else None.

    Same forbidden list and protected names as brain_serve; "creatable" is a stat-only walk up to the nearest
    existing ancestor, which must be a folder. Nothing is made, listed or read here. Never raises."""
    try:
        out = os.fspath(brain_out.DEFAULT_ROOT)
        repo = Path(__file__).resolve().parents[1]
        forbidden = [str(repo), str(repo / "data"), str(Path.home() / ".jarvis"), str(root), str(home)]
        if type(out) is not str or not out or brain_out.root_refusal(out, forbidden, _protected_name) is not None:
            return None
        probe = os.path.abspath(out)
        while not os.path.lexists(probe):
            parent = os.path.dirname(probe)
            if parent == probe:
                return None
            probe = parent
        return out if os.path.isdir(probe) else None
    except Exception:  # noqa: BLE001 - a refused root only drops --out-root
        return None


class BrainTurns:
    """The brain port, each ask() a brain_turn job; stoppable when the runner has cancel().

    The runner's cancel() ends whatever call is running, so the stopper cancels only while
    its own job is the live turn, and a second turn is answered "busy" before it reaches
    the runner (the port answers the same while one call runs)."""

    _RESERVED = object()  # an ask between its check and its begin(): never a job id

    def __init__(self, port, sources):
        self._port, self._sources = port, sources
        self._lock = threading.Lock()  # never held while taking the Sources or engine lock
        self._live = None
        try:
            cancel = getattr(getattr(port, "_runner", None), "cancel", None)
        except Exception:
            cancel = None
        self._cancel = cancel
        self._stoppable = callable(cancel)
        sources.register("brain_turn", self._stop if self._stoppable else _not_stoppable)

    def _stop(self, job):
        with self._lock:  # ask() clears _live before end(): a stale or other turn's stop never cancels
            if self._live is None or self._live != job.id:
                return Refused("not_running")
            return js.CONFIRMED if self._cancel() is True else Refused("not_running")

    def _busy(self):
        try:
            return brain_port.Failure("busy", brain_port.FAILURES["busy"], self._port.counters())
        except Exception:
            return Refused("busy")

    def ask(self, text, entry=""):
        """The port's answer (Reply/Failure), or Refused; never raises."""
        if self._stoppable:
            with self._lock:
                if self._live is not None:
                    return self._busy()
                self._live = self._RESERVED
        job_id = self._sources.begin("brain_turn", text, stoppable=self._stoppable)
        if isinstance(job_id, Refused):
            self._release()
            return job_id
        if entry and self._link(entry, job_id) is not None:
            self._release()  # no brain turn without its link on disk
            self._sources.end(job_id, False)
            return Refused("link_write_failed")
        if self._stoppable:
            with self._lock:
                self._live = job_id
        try:
            if not entry:
                got = self._port.ask(text)
            else:
                try:
                    got = self._port.ask(text, entry=entry)
                except TypeError:
                    got = self._port.ask(text)
        except Exception:
            got = Refused("brain_error")
        self._release()
        self._sources.end(job_id, type(got) is brain_port.Reply)
        return got

    def _link(self, entry, job_id):
        """None once entry -> job_id is durable in turn_jobs.jsonl, else the refusal."""
        try:
            links = getattr(self._sources, "_links", None)
            return Refused("no links") if links is None else links.append(entry, job_id)
        except Exception:
            return Refused("io")

    def _release(self):
        if self._stoppable:
            with self._lock:
                self._live = None


class Dictations:
    """The transcription queue, each accepted upload a dictation job until its result is final.

    Same shape as the queue (submit/result/forget/close). The view polls result() for at most
    `limit` ids, so older jobs end "failed" when a newer one pushes them out."""

    def __init__(self, transcriber, sources, limit):
        self._inner, self._sources, self._limit = transcriber, sources, max(1, limit)
        self._lock = threading.Lock()
        self._jobs = {}  # upload id -> job id, insertion order

    def submit(self, body, source="pc"):
        # only forwards; "pc" is the inner default, so a legacy inner submit(body) keeps working
        got = self._inner.submit(body) if source == "pc" else self._inner.submit(body, source=source)
        if not (type(got) is str and len(got) == 32 and set(got) <= set("0123456789abcdef")):
            return got  # a refusal (the sink's own id rule): no job
        job_id = self._sources.begin("dictation", "dictation", stoppable=False)
        if isinstance(job_id, Refused):
            return got  # the upload stands; only its record is missing
        with self._lock:
            ended = [self._jobs.pop(got)] if got in self._jobs else []
            self._jobs[got] = job_id
            while len(self._jobs) > self._limit:
                ended.append(self._jobs.pop(next(iter(self._jobs))))
        for old in ended:
            self._sources.end(old, False)
        return got

    def _finish(self, blob_id, ok):
        if type(blob_id) is not str:
            return
        with self._lock:
            job_id = self._jobs.pop(blob_id, None)
        if job_id is not None:
            self._sources.end(job_id, ok)

    def result(self, blob_id):
        try:
            got = self._inner.result(blob_id)
            status = getattr(got, "status", None)
        except BaseException:
            self._finish(blob_id, False)  # the view drops an id whose result raised: never polled again
            raise
        if status != "pending":
            self._finish(blob_id, status == "done")
        return got

    def forget(self, blob_id):
        self._finish(blob_id, False)  # cleared before its result: never polled again
        forget = getattr(self._inner, "forget", None)
        return forget(blob_id) if callable(forget) else None

    def close(self):
        with self._lock:
            ended, self._jobs = list(self._jobs.values()), {}
        for job_id in ended:
            self._sources.end(job_id, False)  # the closed queue drops its results: never final
        close = getattr(self._inner, "close", None)
        return close() if callable(close) else None


class PhoneSends:
    """The Telegram client, each call() a send_to_phone job titled by the method (no message text).

    A stop before the call starts means it is never sent (Refused: the sender reads "failed");
    the client's own answer and exceptions pass through unchanged."""

    def __init__(self, client, sources):
        self._client, self._sources = client, sources

    def call(self, method, body):
        job_id = self._sources.begin("send_to_phone", method, stoppable=True)
        if isinstance(job_id, Refused):
            return job_id
        gate = self._sources.sending(job_id)
        if gate is not None:
            self._sources.end(job_id, False)
            return gate
        try:
            got = self._client.call(method, body)
        except BaseException:
            self._sources.end(job_id, False)
            raise
        self._sources.end(job_id, type(got).__name__ == "Ok")  # the client's result class, by name
        return got


def _uid_ok(uid):
    return type(uid) is int and 0 <= uid < 2**63


class PhoneMedia:
    """Phone media queue items as phone_media jobs, titled by kind only (never a file name or content).

    cancel(uid) is the media worker's: True, or a reason; the item leaves only through the queue's
    own move (K33), so there is no second writer. Begun on the first put of a queued item."""

    def __init__(self, sources, cancel):
        self._sources, self._cancel = sources, cancel
        self._lock = threading.Lock()  # held over sources.begin; the stopper never takes it
        self._jobs = {}  # update_id -> job id
        sources.register("phone_media", self._stop)

    def begin(self, uid, kind):
        """The item's job id (the same one on a repeat), or Refused("bad_id")."""
        if not _uid_ok(uid) or type(kind) is not str or kind not in PHONE_MEDIA_TITLES:
            return Refused("bad_id")
        with self._lock:
            if uid not in self._jobs:
                job_id = self._sources.begin("phone_media", PHONE_MEDIA_TITLES[kind], stoppable=True, handle=uid)
                if isinstance(job_id, Refused):
                    return job_id
                self._jobs[uid] = job_id
            return self._jobs[uid]

    def end(self, uid, ok):
        """The item finished (done/failed) or left the queue stopped; None or Refused."""
        if not _uid_ok(uid):
            return Refused("bad_id")
        with self._lock:
            job_id = self._jobs.pop(uid, None)
        return None if job_id is None else self._sources.end(job_id, ok)

    def put(self, put):
        """queue.put that begins a job for each newly queued item; put's own answer, unchanged."""
        def wrapped(*args, **kwargs):
            got = put(*args, **kwargs)
            if getattr(got, "state", None) == "queued":
                try:
                    self.begin(got.update_id, got.kind)
                except Exception:  # noqa: BLE001 - the item stands; only its record is missing
                    pass
            return got
        return wrapped

    def _stop(self, job):
        uid = self._sources.handle(job.id)
        if not _uid_ok(uid):
            return Refused("bad_id")
        try:
            got = self._cancel(uid)
        except Exception:  # noqa: BLE001
            return Refused("cancel_error")
        return js.CONFIRMED if got is True else Refused(got if type(got) is str else "refused")
