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

import contextlib
import dataclasses
import hashlib
import itertools
import json
import logging
import os
import re
import secrets
import stat
import sys
import threading
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path

from jarvis import accept_card, accept_store, app_home, brain_out, brain_port, clarify, contract_dialog, job_day
from jarvis import job_registry as jr
from jarvis import job_stop as js
from jarvis import owned_process, telegram_out, turn_jobs, work_card, work_contract, work_inbox

ELLIPSIS = "…"
TELL_CAP = 60  # characters of Sources.tell: the title of the job stays readable
CLOSE_TIMEOUT, CLOSE_TIMEOUT_CAP = 5.0, 3600.0  # seconds of WorkRuns.close_all; the cap also of write_unsaved
NO_CANCEL_KINDS = ("dictation",)
TALK_KINDS = ("dictation", "speech")  # a part of talking to JARVIS, not a piece of work: no line of the day
UNSAVED_CAP = 200  # ended jobs that wait for the day journal; past it the oldest falls out
PHONE_MEDIA_TITLES = {"voice": "Telefon sesi", "photo": "Telefon fotoğrafı", "document": "Telefon dosyası"}
_SEND_TEXT = telegram_out.KIND_METHOD["text"]  # the builder's own name for it: this module builds and sends no text
SEND_TITLES = {_SEND_TEXT: "Telefona mesaj", "sendPhoto": "Telefona resim", "sendDocument": "Telefona dosya"}
SEND_OTHER = "Telefona gönderim: {}"  # any other method of the phone client: its own name, in this one form
SEND_TALK = (_SEND_TEXT,)  # the delivery of a text is a part of talking: a job in the list, no line of the day
SEND_NO_JOB = ("answerCallbackQuery",)  # the answer to a button press: no job at all
Refused = js.Refused  # the engine reads only its own Refused as a stopper refusal
_log = logging.getLogger(__name__)


def _behind(text, words):
    """A title with words behind it: the words always fit, the title gives way."""
    return f"{title(text, 'job')[:max(1, jr.TITLE_CAP - len(words) - 3)]} · {words}"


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


_RUN_JOB = re.compile(r"(work_run-[0-9a-f]{16})-[0-9a-f]{16}")
_BRIEF_KEY = re.compile(r"[0-9a-f]{16}")  # the part of a run id that names its brief file


def run_job_prefix(run_id):
    """What the id of every job of this run starts with; an operator's stop mark is the id of the job he stopped."""
    return f"work_run-{hashlib.sha256(run_id.encode('utf-8', 'surrogatepass')).hexdigest()[:16]}-"


def _new_id(kind, text):
    """A new job id. A project run's id starts with its run key, so each job of one run id shares that part."""
    if type(kind) is str and kind == "work_run" and type(text) is str:
        return run_job_prefix(text) + secrets.token_hex(8)
    return f"{kind}-{secrets.token_hex(8)}"


def _stored(folder, wall):
    """job_day.load with the job ids kept: {id: (title, state, started, ended)}, or Refused."""
    try:
        days = job_day._days(wall)
        if days is None:
            return Refused("bad time")
        rows = {}
        with job_day._LOCK:
            for day in days:
                lines = job_day._read(job_day._path(folder, day))
                if isinstance(lines, jr.Refused):
                    return Refused(lines.reason)
                for line in lines:
                    got = job_day._row(line)
                    if got is None:
                        return Refused("unreadable")
                    job_id, row = got
                    first = rows.pop(job_id, row)  # back in at the end: the dict keeps the order of the last lines
                    last = first if first[1] == jr.UNKNOWN_OUTCOME else row  # unknown is final
                    rows[job_id] = (first[0] or row[0], last[1], first[2], last[3])
        return rows
    except Exception:  # noqa: BLE001
        return Refused("io")


def _run_last(folder, job, wall):
    """(id, state) of the last row of job's project run in the day file of wall; None without one and for any other
    kind of job (one id, one end). Refused when that cannot be told: the file cannot be read, or it holds a bad
    line and no row of the run."""
    run = _RUN_JOB.fullmatch(job.id)
    if run is None:
        return None
    try:
        with jr._held(job_day._LOCK):
            lines = job_day._read(job_day._path(folder, job_day._days(wall)[1]))
        if isinstance(lines, jr.Refused):
            return Refused(lines.reason)
        rows = [job_day._row(line) for line in lines]
    except Exception:  # noqa: BLE001
        return Refused("io")
    same = [(got[0], got[1][1]) for got in rows if got is not None and got[0].startswith(run[1] + "-")]
    if same:
        return same[-1]
    return Refused("unreadable") if None in rows else None


def _journal_end(folder, job, shut):
    """Append job's end to the file of its day. When the clock stepped back over midnight, the next day's file
    already holds an earlier end of the run; the later line wins, so this end is written behind that one too.
    True when all it needs stands; a next file that cannot be read is not "no earlier end" (False). The own day is
    written either way, unless its file cannot be read: this end may stand in it. A bad line there hides none of
    this run's (append never writes one), so it stops nothing. A retry adds only what is missing. shut: the days that answered "io" in this pass; they
    are not tried again in it, as each try may wait for the journal's lock."""
    wall, own, stands = job.ended / 1000, (job.id, job.state), True
    for at in (wall, wall + job_day._DAY_S) if _RUN_JOB.fullmatch(job.id) else (wall,):
        day = job_day._days(at)
        if day in shut:
            stands = False
            continue
        last = _run_last(folder, job, at)
        if last == own or (at != wall and last is None):
            continue
        blind = isinstance(last, Refused) and (at != wall or last.reason != "unreadable")
        refused = last if blind else job_day.append(folder, job, at)
        if refused is not None:
            stands = False
            if refused.reason == "io":
                shut.add(day)
    return stands


def _by_job(rows, order=None):
    """One row per job from {id: row}: a project run counts under its run key, any other job under its id.
    Of one run's rows the highest number in order wins; a journal row has 0, and of those the later line wins.
    A start time is never compared: the wall clock can step back."""
    best = {}
    for job_id, row in rows.items():
        run = _RUN_JOB.fullmatch(job_id)
        key, rank = run[1] if run else job_id, (order or {}).get(job_id, 0)
        if key not in best or rank >= best[key][0]:
            best[key] = (rank, row)
    return [row for _rank, row in best.values()]


def journal_rows(folder, wall):
    """The day journal's rows alone, each job once; for a host whose job sources were refused. Or Refused."""
    rows = _stored(folder, wall)
    return rows if isinstance(rows, Refused) else _by_job(rows)


class Sources:
    """Job records + the stop engine; one per service."""

    _journal = None  # AC9JOURNALWIRE1: folder of the day journal; only make() sets it

    def __init__(self, engine, clock):
        self._engine, self._clock = engine, clock
        self._lock = threading.Lock()
        self._jobs = {}  # id -> jr.Job, insertion order
        self._handles = {}  # id -> what the kind's stopper needs (a speech device)
        self._sent, self._cancelled = set(), set()
        self._saved = set()  # held ids whose ended row is in the day journal
        self._talk = set()  # held ids begun with talk=True: like TALK_KINDS, no line of the day
        self._plain = {}  # id of a running job that tell() gave words -> its own title
        self._late = {}  # id -> ended job the day journal has not taken yet, oldest first, at most UNSAVED_CAP
        self._order = {}  # id in _jobs or _late -> number of its last change of state, higher = later; -1 = superseded
        self._count = itertools.count(1)
        self._cut_rows = set()  # LIVEROWS1: ids of the rows recovered_work made
        self.run_titles = None  # {run id: the title its recovered row carries}; None = the run id, as a caller without briefs
        self.own_row = None  # own_row(run job prefix) -> True while the run has a row of its own in the window
        self._before = ()  # DAYKEEP1: the ended jobs of today and yesterday that the day journal held at the start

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

    def tell(self, job_id, words):
        """Put a few fixed words behind the title of a running job, "" takes them away; None, or Refused. They are only
        shown: no new state, no line of the day, and the next state of the job drops them."""
        if type(words) is not str or len(words) > TELL_CAP:
            return Refused("bad words")
        with self._lock:
            job = self._jobs.get(job_id) if type(job_id) is str else None
            if job is None:
                return Refused("unknown job")
            if job.state != "running":
                return Refused("not_running")
            plain = self._plain.setdefault(job_id, job.title)
            self._jobs[job_id] = dataclasses.replace(job, title=_behind(plain, words) if words else plain)
        return None

    def _bare(self, job):
        """Under _lock: the job with its own title again."""
        return dataclasses.replace(job, title=self._plain.pop(job.id, job.title))

    def begin(self, kind, text, *, stoppable, parent=None, handle=None, shown=None, talk=False):
        """Start a running job; its id, or Refused (e.g. "stopped_root"). Its title is shown, else text; the id comes
        from text. talk=True: a part of talking like TALK_KINDS, in the job list but never a line of the day."""
        now = self._now()
        if now is None:
            return Refused("clock_error")
        job = jr.make_job(_new_id(kind, text), kind, title(text if shown is None else shown, kind), "running",
                          parent, stoppable, now, None)
        if isinstance(job, jr.Refused):
            return Refused(job.reason)
        with self._lock:
            got = self._engine.start(job)
            if got is not None:
                return Refused(got.reason)
            self._hold(job)
            if talk is True:
                self._talk.add(job.id)
            if handle is not None:
                self._handles[job.id] = handle
        return job.id

    def _hold(self, job):
        """Under _lock: a new job or a new state; its number makes it the latest of its run."""
        self._jobs[job.id] = job
        self._order[job.id] = next(self._count)
        self._saved.discard(job.id)  # an older state may be in the file: this one is not

    def _set(self, job, state, now):
        job = self._bare(job)
        ended = max(now if now is not None else job.started, job.started) if state in jr.ENDED_STATES else None
        got = jr.make_job(job.id, job.kind, job.title, state, job.parent, job.stoppable, job.started, ended)
        if not isinstance(got, jr.Refused):
            if state != job.state:  # a second stop of a stopped job is no change
                self._hold(got)
            self._record(got)

    def _record(self, job):
        """Under _lock: an ended job goes to the day journal. First the jobs that still wait for it, in their order,
        then this one; refused, it waits behind them, and memory keeps it for day_rows. TALK_KINDS never go there."""
        if job.kind in TALK_KINDS or job.id in self._talk:
            return
        if self._journal is None or job.state not in jr.ENDED_STATES or job.id in self._saved:
            return
        self._late.pop(job.id, None)  # its row changed
        self._supersede(job.id)
        self._write_unsaved()
        if _journal_end(self._journal, job, set()):
            self._saved.add(job.id)
            return
        self._late[job.id] = job
        if len(self._late) > UNSAVED_CAP:
            oldest = next(iter(self._late))
            del self._late[oldest]
            _log.warning("day journal: %d ended jobs wait for a write, %s is dropped", UNSAVED_CAP, oldest)

    def _write_unsaved(self, end=None):
        """Under _lock: one try per waiting job, in order; a refused one keeps its place. No new try after end."""
        shut = set()
        for job in list(self._late.values()):
            if end is not None and time.monotonic() >= end:
                break
            if _journal_end(self._journal, job, shut):
                del self._late[job.id]
                if job.id in self._jobs:
                    self._saved.add(job.id)

    def write_unsaved(self, timeout):
        """The host's stop: one more try for the waiting jobs within timeout seconds, the waits for the
        journal's locks included. True when none waits; Refused for a timeout that is no number up to the cap."""
        if type(timeout) not in (int, float) or not timeout <= CLOSE_TIMEOUT_CAP:  # nan too
            return Refused("bad_timeout")
        timeout = max(0.0, timeout)
        end = time.monotonic() + timeout
        if not self._lock.acquire(timeout=timeout):
            return False
        try:
            with jr._lock_deadline(end):
                self._write_unsaved(end)
            return not self._late
        finally:
            self._lock.release()

    def _supersede(self, job_id):
        """Under _lock: job_id is the latest end of its run, so an older one loses to it and to the file from now on
        and is not written any more: behind this one it would win there (the later line does)."""
        run, mine = _RUN_JOB.fullmatch(job_id), self._order.get(job_id, 0)
        for other, number in list(self._order.items()) if run else ():
            same = _RUN_JOB.fullmatch(other)
            if same and same[1] == run[1] and number < mine:
                self._order[other] = -1
                self._late.pop(other, None)
                if other in self._jobs:
                    self._saved.add(other)  # nothing left to write

    def _prune(self):
        ended = [i for i, j in self._jobs.items() if j.state in jr.ENDED_STATES]
        for job_id in ended[:max(0, len(ended) - jr.DONE_LIMIT)]:
            del self._jobs[job_id]  # one without a line in the day journal stays in _late
            self._handles.pop(job_id, None)
            self._sent.discard(job_id)
            self._cancelled.discard(job_id)
            self._saved.discard(job_id)
            self._talk.discard(job_id)
        for job_id in [i for i in self._order if i not in self._jobs and i not in self._late]:
            del self._order[job_id]

    def recovered(self, roots):
        """UNKVIS2R2: one terminal "unknown_outcome" brain_turn row per {turn: root} that startup
        recovery read; never through the engine, never stoppable, an id already held is kept.
        Each one goes to the day journal; memory keeps the newest DONE_LIMIT. The count memory kept, or Refused."""
        if type(roots) is not dict:
            return Refused("bad roots")
        now = self._now()
        if now is None:
            return Refused("clock_error")
        with self._lock:
            fresh = {}  # root -> turn, first turn wins; bad rows are dropped, so they never crowd out good ones
            for turn, root in list(roots.items()):
                if turn_jobs.turn_ok(turn) and jr._id_ok(root) and root not in self._jobs and root not in fresh:
                    fresh[root] = turn
            for root, turn in fresh.items():  # roots arrive oldest first: _prune keeps the newest
                job = jr.make_unknown_outcome(root, "brain_turn", title("Tur " + turn[6:], "brain_turn"), now, now)
                if type(job) is jr.Job:
                    self._hold(job)
                    self._record(job)
            self._prune()
            return sum(root in self._jobs for root in fresh)

    def recovered_work(self, run_ids):
        """JOBPROC1: one terminal "unknown_outcome" work_run row per run the start-up recovery child
        interrupted: its in-flight step's outcome is unknown and it is never retried.
        The id carries the run key, so day_rows counts the run once. The count memory kept, or Refused.
        run_titles, when set, names the rows: a run it does not know is "İş", never its raw id."""
        if type(run_ids) is not list:
            return Refused("bad runs")
        now = self._now()
        if now is None:
            return Refused("clock_error")
        with self._lock:
            ids, fresh = [], dict.fromkeys(r for r in run_ids if type(r) is str and _RUN_ID.fullmatch(r))
            names = self.run_titles
            for run_id in fresh:
                job_id = _new_id("work_run", run_id)
                name = title(run_id, "work_run") if names is None else title(names.get(run_id), "İş")
                job = jr.make_unknown_outcome(job_id, "work_run", name, now, now)
                if type(job) is jr.Job:
                    self._hold(job)
                    self._record(job)
                    self._cut_rows.add(job_id)
                    ids.append(job_id)
            self._prune()
            return sum(job_id in self._jobs for job_id in ids)

    def end(self, job_id, ok, why=None, where=None):
        """The job ended on its own: done/failed, or stopped when a stop reached it. why: a short reason behind the
        title of a failed job; the caller has made it fit for a window (a fixed sentence, never text of a child).
        where: the same for a job that is done, the words for where its result lies."""
        now = self._now()
        with self._lock:
            job = self._jobs.get(job_id) if type(job_id) is str else None
            if job is None:
                return Refused("unknown job")
            if job.state not in jr.ENDED_STATES:
                stopped = job_id in self._cancelled or self._engine.states().get(job_id) in (js.PENDING, js.CONFIRMED)
                state = "stopped" if stopped or job.state == "stopping" else ("done" if ok is True else "failed")
                job, behind = self._bare(job), {"failed": why, "done": where}.get(state)
                if type(behind) is str:
                    job = dataclasses.replace(job, title=_behind(job.title, behind))
                self._set(job, state, now)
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
        """Job records (feed jr.build_view). LIVEROWS1, one job has one row: the record of a run that a restart cut is
        left out while that run has its own row in the window or a later job. _jobs and the day keep it."""
        with self._lock:
            jobs = list(self._jobs.values())
            self._cut_rows &= self._jobs.keys()
            cut, own = set(self._cut_rows), self.own_row
        if not cut:
            return jobs
        later = {run.group(1) for job in jobs if job.id not in cut and (run := _RUN_JOB.fullmatch(job.id))}
        return [job for job in jobs if job.id not in cut or not self._doubled(_RUN_JOB.fullmatch(job.id), later, own)]

    def read_before(self, wall):
        """DAYKEEP1, called once at the start: the ended jobs of yesterday and today from the day journal, for the job
        list only (jobs() stays what this run knows, so nothing is told or alerted again). One row per job and per
        project run, the last one written. Refused when the journal cannot be read; then the list starts empty."""
        rows = {} if self._journal is None else _stored(self._journal, wall)
        if isinstance(rows, Refused):
            return rows
        last = {}
        for job_id, (name, state, started, ended) in rows.items():  # in the order of their last lines
            kind = next((k for k in jr.KINDS if k not in TALK_KINDS and job_id.startswith(k + "-")), None)
            if kind is None or state not in jr.ENDED_STATES:  # an ended row always has its end (job_day)
                continue
            name, ended = title(name, "İş"), max(started, ended)
            job = (jr.make_unknown_outcome(job_id, kind, name, started, ended) if state == jr.UNKNOWN_OUTCOME
                   else jr.make_job(job_id, kind, name, state, None, False, started, ended))
            if type(job) is jr.Job:
                run = _RUN_JOB.fullmatch(job_id)
                last[job_id if run is None else run[1]] = job
        with self._lock:
            self._before = tuple(last.values())
        return None

    def finished_before(self):
        """The rows of read_before without those this run has a row for: the same job, a later job of the same project
        run, or the run's own row in the window."""
        with self._lock:
            before, own, held = self._before, self.own_row, set(self._jobs)
        later = {run[1] for job_id in held if (run := _RUN_JOB.fullmatch(job_id))}
        return [job for job in before if job.id not in held and not self._doubled(_RUN_JOB.fullmatch(job.id), later, own)]

    @staticmethod
    def _doubled(run, later, own):
        """A question that fails hides nothing, and neither does a job of no run."""
        try:
            return run.group(1) in later or (own is not None and own(run.group(1) + "-") is True)
        except Exception:  # noqa: BLE001 - own is the caller's, and run may be None
            return False

    def _talk_ids(self):
        """A copy of the ids begun with talk=True; empty for a subclass that keeps no store of its own."""
        lock, talk = getattr(self, "_lock", None), getattr(self, "_talk", None)
        if lock is None or type(talk) is not set:
            return set()
        with lock:
            return set(talk)

    def _conv_jobs(self):
        """The hook for a subclass's own job records (conv_job_source); takes no lock of this class."""
        return []

    def day_rows(self, wall):
        """Rows for day_summary.summarize_at, a merge by job: the day journal, over it the records in memory
        (their state wins; none of TALK_KINDS), then a subclass's own rows; or Refused when the journal cannot be
        read."""
        if self._journal is None:
            talk = self._talk_ids()
            jobs, cut = list(self.jobs()), getattr(self, "_cut_rows", ())
            if cut:  # jobs() may leave these out; the day counts them
                there = {j.id for j in jobs}
                with self._lock:
                    jobs += [job for job_id, job in self._jobs.items() if job_id in cut and job_id not in there]
            return [(j.title, j.state, j.started, j.ended) for j in jobs
                    if j.kind not in TALK_KINDS and getattr(j, "id", None) not in talk]
        with self._lock:  # one moment for the file, the memory and the subclass rows
            rows, held, late = _stored(self._journal, wall), dict(self._jobs), dict(self._late)
            talk = set(self._talk)
            order = dict(self._order)
            try:
                more = list(self._conv_jobs())
            except Exception:  # noqa: BLE001 - the board never costs the day its own jobs
                more = []
        if isinstance(rows, Refused):
            return rows
        for job_id, job in {**late, **held}.items():
            if job.kind in TALK_KINDS or job_id in talk:
                continue
            title_, _state, started, _ended = rows.get(job_id, (job.title, None, job.started, None))
            ended = None if job.ended is None else max(job.ended, started)
            rows[job_id] = (title_, job.state, started, ended)  # the file's title is the screened one
        for job in more:
            rows.setdefault(job.id, (job.title, job.state, job.started, job.ended))
        return _by_job(rows, order)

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
    sources._journal = talk_state  # no I/O until the first ended job
    sources._links = turn_jobs.FileTurnLinks(talk_state)  # no I/O until the first linked turn
    return sources


def speech_stopper(speaker, sources):
    """Stopper for speech jobs begun with handle=<device>: Speaker.speak_stop(device)."""
    def stop(job):
        got = speaker.speak_stop(sources.handle(job.id))
        return js.CONFIRMED if getattr(got, "ok", False) is True else Refused(getattr(got, "reason", "refused"))
    return stop



def out_root(root, home):
    """BRAINOUTCHIP1: brain_out.DEFAULT_ROOT when it is creatable and outside the guarded trees, else None.

    Same forbidden list as brain_serve (a marked copy's main checkout too; a broken home marker: None);
    "creatable" is a stat-only walk up to the nearest existing ancestor,
    which must be a folder. The protected-name check is the serve side's alone (BRAINOUTCHIP1RFIX3): a root
    it refuses is dropped there and write_output answers no_output_root. Nothing is made, listed or read
    here. Never raises."""
    try:
        out = os.fspath(brain_out.DEFAULT_ROOT)
        repo = Path(__file__).resolve().parents[1]
        main = app_home.find(repo)
        forbidden = [str(repo), str(repo / "data"), str(Path.home() / ".jarvis"), str(root), str(home)]
        if type(main) is app_home.Home:
            forbidden += [str(main.path), str(main.path / "data")]
        if (type(main) is not app_home.Home or type(out) is not str or not out
                or brain_out.root_refusal(out, forbidden) is not None):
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
        if type(source) is not str:
            return Refused("bad argument")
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
    """The Telegram client, each call() a send_to_phone job with the short Turkish title of its method (SEND_TITLES,
    never the message text). A text (SEND_TALK) is a job without a line of the day; a failed one stays in the job
    list like any other. The answer to a button press (SEND_NO_JOB) is no job: it goes straight to the client.

    A stop before the call starts means it is never sent (Refused: the sender reads "failed");
    the client's own answer and exceptions pass through unchanged."""

    def __init__(self, client, sources):
        self._client, self._sources = client, sources

    def call(self, method, body):
        if type(method) is str and method in SEND_NO_JOB:
            return self._client.call(method, body)
        shown = SEND_TITLES.get(method, SEND_OTHER.format(method)) if type(method) is str else None
        talk = type(method) is str and method in SEND_TALK
        job_id = self._sources.begin("send_to_phone", method, stoppable=True, shown=shown, talk=talk)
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


# JOBPROC1: a work-run runs in its own job-object child (jarvis.work_proc); the service never imports it.
WORK_MODULE = "jarvis.work_proc"
_TRUSTED_ROOT = str(Path(__file__).resolve().parent.parent)
WORK_CODE = (f"import runpy,sys;sys.path.insert(0,{_TRUSTED_ROOT!r});"
             f"runpy.run_module({WORK_MODULE!r},run_name='__main__',alter_sys=True)")
WORK_DB = ("data", "jarvis.db")  # under the service root; the child opens it, this process only makes it (first_ledger)
LEDGER_SIDES = ("-wal", "-shm", "-journal")  # what SQLite keeps beside a ledger
_LEDGER_BIRTH = re.compile(re.escape(WORK_DB[-1]) + r"\.birth-[0-9a-f]{16}(?:-wal|-shm|-journal)?")
WORK_ENDS = ("done", "interrupted", "busy", "failed", "unknown_run", "no_db", "bad_args", "no_drive",
             "not_waiting", "stopped")  # == work_proc.ENDS
INTAKE_MODULE = "jarvis.work_intake"  # AC2WIRE1: the plan and approve children; same launch form as WORK_CODE
INTAKE_CODE = (f"import runpy,sys;sys.path.insert(0,{_TRUSTED_ROOT!r});"
               f"runpy.run_module({INTAKE_MODULE!r},run_name='__main__',alter_sys=True)")
INTAKE_KEYS = {"awaiting_approval": {"run", "plan_hash", "plan_size"}, "building": {"run", "session", "plan_hash"},
               "rejected": {"run", "plan_hash"}, "approved": {"run", "plan_hash"}, "still_waiting": {"run", "plan_hash"}}
INTAKE_ENDS = ("awaiting_approval", "building", "rejected", "approved", "still_waiting", "bad_args", "no_model", "no_db", "already_taken", "bad_brief",
               "no_target", "plan_failed", "ledger_refused", "unknown_run", "approval_refused",
               "tasks_incomplete", "not_known", "failed")  # == work_intake.ENDS
DIALOG_CODE = INTAKE_CODE.replace(repr(INTAKE_MODULE), repr("jarvis.start_dialog"))  # a row's dialog and its card text
GO_CODE = INTAKE_CODE.replace(repr(INTAKE_MODULE), repr("jarvis.work_live_ports"))  # VXMARK1: what his click is asked with
CARD_TEXT_CAP = 64 * 1024  # bytes; JSON writes one letter as up to six
_INTAKE_FACTS = {"run": re.compile(r"item-[0-9a-f]{16}(-([2-9]|[1-9][0-9]))?"), "plan_hash": re.compile(r"[0-9a-f]{64}"),
                 "plan_size": re.compile(r"small|medium|large"), "session": re.compile(r"[A-Za-z0-9_-]{1,64}"),
                 # VXMARK1: what the question before a real run names, and when the approval runs out (epoch seconds)
                 "sessions": re.compile(r"[1-9][0-9]{0,2}"), "corrections": re.compile(r"0|[1-9][0-9]?"),
                 "until": re.compile(r"[1-9][0-9]{9,10}"), "folder": re.compile(r"[\w .-]{1,64}")}
INTAKE_MORE = frozenset({"sessions", "corrections", "until", "folder"})  # all or none, and only on an approved plan
WORK_WAIT = 60.0
LIVE_FLAGS = ("--stage-root", "--work-root", "--delivery-root")  # == work_proc._LIVE
_REFUSAL = re.compile(r"[a-z][a-z_]{0,39}")  # a closed code of the planner, never free text
REFUSALS_CAP = 5  # == work_intake.MAX_CODES
REPORT_CAP = 4096
REASON_CAP = 200
LOST_CAP = 99
TAIL_CAP = 2000  # characters of a cause text; == work_proc.TAIL_CAP
RUNS_CAP = 64
CUT_CAP = 20  # entries of the answer "which cut runs can go on"; about 140 bytes each, so they fit REPORT_CAP
DETAIL_CAP = 8  # job_detail rows in one view
DETAIL_AGE = 3600  # seconds; the child writes only at a checkpoint and one step may be long
_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_BOOT = re.compile(r"[0-9a-f]{16}")


def _lies(path):
    """Something is at this very name (a link that leads nowhere too); what cannot be told raises."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    return True


def first_ledger(root):
    """LEDGERBIRTH1: the ledger of a PC that has none, for the start of the service only (no child makes one).

    (word, names of the files a cut birth left behind). "made"; "there" when the name is taken, by whatever it
    is: that is never opened, replaced or renamed here; else why there is none. Never raises.
    It is built and checked under a name of its own and gets its real one in a single step that refuses a taken
    name, so a cut birth is never taken for a ledger and of two services one makes it."""
    db, left = Path(root).joinpath(*WORK_DB), ()
    new = db.with_name(f"{db.name}.birth-{secrets.token_hex(8)}")
    with contextlib.suppress(OSError):  # no folder yet: nothing was left behind
        left = tuple(sorted(name for name in os.listdir(db.parent) if _LEDGER_BIRTH.fullmatch(name)))
    try:
        if _lies(db):
            return "there", left
        if any(_lies(f"{db}{side}") for side in LEDGER_SIDES):
            return "old_journal", left  # SQLite would play the journal of a lost ledger into the new one
        import sqlite3  # here: a service that has its ledger never loads the store

        from jarvis.memory import SCHEMA_VERSION, SQLiteMemoryStore

        SQLiteMemoryStore(new)
        with contextlib.closing(sqlite3.connect(new)) as conn:
            if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                return "not_sound", left
            if conn.execute("SELECT version FROM schema_version").fetchall() != [(SCHEMA_VERSION,)]:
                return "bad_version", left
        if any(_lies(f"{new}{side}") for side in LEDGER_SIDES):
            return "still_open", left  # a part of it is not in the file yet
        try:
            contract_dialog._publish(new, db)
        except FileExistsError:
            return "there", left  # another service was first
        except OSError:
            if not (_lies(db) and os.path.samefile(new, db)):
                raise  # else it has its name, and only the spare one could not be taken away
        return "made", left
    except Exception as e:  # noqa: BLE001 - no ledger is a reason word, never a service that does not start
        return type(e).__name__, left
    finally:
        for side in ("", *LEDGER_SIDES):  # only names of this call; the real one is not among them
            with contextlib.suppress(OSError):
                os.unlink(f"{new}{side}")


def _report_json(path, cap=REPORT_CAP):
    """The JSON value of a report file; None when it cannot be read, is too long or repeats a key."""
    if not isinstance(path, (str, os.PathLike)):  # open() takes a number as a file descriptor and closes it
        return None
    try:
        with open(path, "rb") as f:
            raw = f.read(cap + 1)
    except (OSError, TypeError, ValueError):
        return None
    return _json_of(raw, cap)


def _json_of(raw, cap):
    if len(raw) > cap:
        return None
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=jr._no_dupes)
    except (TypeError, ValueError, RecursionError):
        return None


BRIEF_CAP = 64 * 1024  # bytes; as in the intake
# E3FACTS1: why a run stands still, as the child words it (work_proc.WAIT_WORDS), and the state the ladder reads.
# "over": the run went on after a wait; its row then closes the alert.
_WAIT_STATES = {"blocked": "BLOCKED_BUDGET", "decision": "NEEDS_INPUT", "acceptance": "ACCEPTING", "over": "DONE"}
_UNKNOWN_WAIT = "unknown"
OVER_CAP = 256  # "over" facts kept: an alert still open for an older ended run than these stays open
_WAIT_MS_MAX = 253_402_300_799_000  # the last second of the year 9999


@dataclasses.dataclass(frozen=True)
class RunFact:
    """What the alert ladder may know of one run: closed words and the row's title, no text of a worker."""
    run_id: str
    title: str
    word: str
    at_ms: int


def _read_waits(raw, runs):
    """{run id: (word, ms)} of a report's ``waits``. One damaged entry makes every run of the report unknown."""
    lost = dict.fromkeys(runs, (_UNKNOWN_WAIT, 0))
    if type(raw) is not list or not 0 < len(raw) <= RUNS_CAP:
        return lost
    waits = {}
    for row in raw:
        if type(row) is not list or len(row) != 3:
            return lost
        run_id, word, at = row
        if run_id not in runs or run_id in waits or word not in ("blocked", "decision", "acceptance", _UNKNOWN_WAIT):
            return lost
        if type(at) is not int or not 0 <= at <= _WAIT_MS_MAX:
            return lost
        waits[run_id] = (word, at)
    return waits


def _split_cause(got):
    """(report without its cause, whether it had one). The cause is what work_proc leaves for the operator: it is
    dropped here, so no row, ledger, phone or log can get it. (None, False) when a key of it is malformed."""
    if type(got) is not dict:
        return None, False
    cause = {key: got.pop(key) for key in ("ports_error", "error_tail") if key in got}
    good = all(type(text) is str and 0 < len(text) <= TAIL_CAP for text in cause.values())
    return (got, bool(cause)) if good else (None, False)


def read_work_report(path):
    """The child's one report line, checked at byte level (another process wrote it); else None."""
    return _checked_report(_split_cause(_report_json(path))[0])


def cut_ok(one):
    """One cut run as the child names it: exactly the run, the plan and the size a trial mark is made of."""
    return type(one) is dict and set(one) == {"run", "plan_hash", "size"} and all(
        type(value) is str and _INTAKE_FACTS["plan_size" if key == "size" else key].fullmatch(value)
        for key, value in one.items())



def _numbers_ok(got):
    """Example numbers in a closed form: whole numbers that only rise, within what a brief can hold."""
    return type(got) is list and all(type(n) is int and 1 <= n <= clarify.MAX_EXAMPLES for n in got) \
        and all(a < b for a, b in itertools.pairwise(got))


def _checked_report(got):
    if type(got) is not dict or not {"end", "runs"} <= set(got) <= {"end", "runs", "reason", "lost_notices", "cut",
                                                                    "delivery", "stuck", "waiting", "waits"}:
        return None
    if "waiting" in got and not (got["waiting"] and _numbers_ok(got["waiting"])):
        return None
    folder, stuck = got.get("delivery", "-"), got.get("stuck", [1, 1, "-"])  # of a live job: its end, its stand
    if type(folder) is not str or not 0 < len(folder) <= REASON_CAP or not folder.isprintable():
        return None
    if type(stuck) is not list or len(stuck) != 3 or not work_card.stuck_words(*stuck):
        return None
    cut = got.get("cut", [])  # only of mode "cut"
    if type(cut) is not list or len(cut) > CUT_CAP or not all(map(cut_ok, cut)):
        return None
    reason, lost = got.get("reason", "-"), got.get("lost_notices", 1)  # both optional: work_proc._extras
    if type(reason) is not str or not 0 < len(reason) <= REASON_CAP or not reason.isprintable():
        return None
    if type(lost) is not int or not 0 < lost <= LOST_CAP:
        return None
    if type(got["end"]) is not str or got["end"] not in WORK_ENDS:
        return None
    runs = got["runs"]
    if type(runs) is not list or len(runs) > RUNS_CAP or not all(type(r) is str and _RUN_ID.fullmatch(r) for r in runs):
        return None
    return got


# AC2LIVEWIRE1: live work is on for ONE job, by a mark that Salih's own word made in this run of the service.
TRIAL_FILE = "work_trial.json"
_TRIAL_FACTS = {"boot": _BOOT, "run": _INTAKE_FACTS["run"], "plan_hash": _INTAKE_FACTS["plan_hash"],
                "size": _INTAKE_FACTS["plan_size"],  # what the intake read, before the project folder was there
                # the moment of the click, and from the start on that of the start, UTC: the time of the job counts from here
                "at": re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\+00:00")}
_TRIAL_LOCK = threading.Lock()  # one writer: reading the mark and replacing or removing it are one step


def _trial_ok(mark):
    if type(mark) is not dict or set(mark) != set(_TRIAL_FACTS) or not all(
            type(mark[k]) is str and rule.fullmatch(mark[k]) is not None for k, rule in _TRIAL_FACTS.items()):
        return False
    try:
        datetime.fromisoformat(mark["at"])
    except ValueError:  # the form of a moment, but no day or hour that exists
        return False
    return True


def _trial(state):
    """The mark in the state folder; None when there is none or the file is no mark. OSError: it is there, unread."""
    path = Path(state) / TRIAL_FILE
    try:
        with open(path, "rb") as f:
            raw = f.read(REPORT_CAP + 1)
    except FileNotFoundError:
        return None
    got = _json_of(raw, REPORT_CAP)
    return got if _trial_ok(got) else None


def read_trial(state, boot, run_id):
    """The trial mark of run_id made in this run (boot) of the service; None for every other file, run or boot."""
    try:
        got = _trial(state)
    except (OSError, TypeError, ValueError):
        return None
    return got if got is not None and got["boot"] == boot and got["run"] == run_id else None


def write_trial(state, boot, run_id, plan_hash, size, at=None):
    """Make the mark for this one job: None, or a typed refusal. A mark of another job of this boot is never replaced.
    at: the moment of the click, now when it is not given."""
    try:
        at = _utcnow() if at is None else at
        if at.utcoffset() is None:  # it would be read as the time of this PC's zone
            return Refused("bad_argument")
        at = at.astimezone(timezone.utc).isoformat(timespec="seconds")
    except (AttributeError, TypeError, ValueError, OverflowError):
        return Refused("bad_argument")
    mark = {"boot": boot, "run": run_id, "plan_hash": plan_hash, "size": size, "at": at}
    if not _trial_ok(mark):
        return Refused("bad_argument")
    with _TRIAL_LOCK:
        return _put_trial(state, mark)


def _put_trial(state, mark):
    try:
        path = Path(state) / TRIAL_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        now = _trial(state)
        if now is not None and now["boot"] == mark["boot"] and now["run"] != mark["run"]:
            return Refused("trial_taken")
        part = path.with_name(f"{TRIAL_FILE}.{secrets.token_hex(4)}.part")
        try:
            part.write_text(json.dumps(mark), encoding="utf-8")
            os.replace(part, path)
        except BaseException:  # only then is there a part to remove: "io" always means that no mark was made
            part.unlink(missing_ok=True)
            raise
    except (TypeError, ValueError):
        return Refused("bad_argument")
    except OSError:
        return Refused("io")
    return None


WAIT_CAP = 1024  # bytes of one kept yes


def waiting_yes(path):
    """What keep_yes wrote for the row that names this file, or None: absent, empty, too long, or not exactly such a record."""
    try:
        with open(path, "rb") as file:
            raw = file.read(WAIT_CAP + 1)
        got = json.loads(raw.decode("utf-8"), object_pairs_hook=jr._no_dupes) if len(raw) <= WAIT_CAP else None
    except (OSError, TypeError, ValueError, RecursionError):
        return None
    if type(got) is not dict or set(got) != {"run", "plan_hash", "size", "until", "told"} or type(got["told"]) is not bool:
        return None
    facts = {"run": got["run"], "plan_hash": got["plan_hash"], "until": got["until"],
             **({} if got["size"] is None else {"plan_size": got["size"]})}
    if any(type(value) is not str or not _INTAKE_FACTS[key].fullmatch(value) for key, value in facts.items()):
        return None
    return got if got["run"][5:21] == Path(path).name else None


def keep_yes(path, record):
    """Write the record of an approved run that waits, whole or not at all. A file that cannot be written costs only its line."""
    path = Path(path)
    part = path.with_name(f"{path.name}.{secrets.token_hex(4)}.part")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            part.write_text(json.dumps(record), encoding="utf-8")
            os.replace(part, path)
        finally:
            part.unlink(missing_ok=True)
    except (OSError, ValueError):
        pass


def _start_trial(state, run_id, boot, now):
    """The run starts now: its mark takes this moment for that of the click, so the time in the queue is none of the job.
    None, also for a file that is no mark of this run and boot (it stays, and the child, which reads it itself, refuses it);
    a Refused: the mark still says the click, or it cannot be read and may say it."""
    with _TRIAL_LOCK:
        try:
            got = _trial(state)
        except (OSError, TypeError, ValueError):
            return Refused("io")
        if got is None or got["run"] != run_id or got["boot"] != boot:
            return None
        try:
            return _put_trial(state, {**got, "at": now().astimezone(timezone.utc).isoformat(timespec="seconds")})
        except Exception:  # noqa: BLE001 - the clock is injected
            return Refused("io")


def end_trial(state, run_id, boot):
    """Take the mark away when it is the one of run_id and boot: True when that run has none of this boot afterwards."""
    try:
        with _TRIAL_LOCK:
            got = _trial(state)
            if got is not None and got["run"] == run_id and got["boot"] == boot:
                (Path(state) / TRIAL_FILE).unlink(missing_ok=True)
    except (OSError, TypeError, ValueError):
        return False
    return True


LIVE = "live: "  # before the word with which the child ends a run it did not do; work_proc writes it
LIVE_WHY = {
    "closed": "Gerçek çalıştırma henüz kapalı",
    "trial_left": "Önceki işin çalıştırma izni kaldırılamadı",
    "root_invalid": "Gerçek çalıştırmanın klasörleri geçersiz",
    "no_finish": "Teslim adımı yok, iş başlatılmadı",
    "too_large": "Şimdilik yalnız küçük işler gerçekten çalışır",
    "other_slice_running": "Önceki iş yarım kaldı",
    "project_folder_taken": "Proje klasörü zaten var",
    "no_checks": "Planda çalıştırılacak kontrol yok",
    "no_program": "Claude bu bilgisayarda bulunamadı",
    "no_reviewer": "Codex bu bilgisayarda bulunamadı",
    "boot": "Önceki çalışmanın kaydı okunamadı",
    "needs_input": "Senin kararını bekliyor",
    "paused": "İş duraklatıldı",
    "run_failed": "İş yapılamadı",
    "unfinished": "İş yarım kaldı",
    "check_failed": "Bir kontrol geçmedi",
    "check_not_run": "Kontrol çalıştırılamadı",
    "not_delivered": "İş teslim edilemedi",
    "destination_exists": "Teslim klasörü zaten var",
    "stopped": "İş durduruldu",
    "not_waiting": "Bu işin bekleyen bir sonucu yok",
    "plan_invalid": "Plan gerçek çalıştırmaya uymuyor",
    "stuck_twice": "İkinci kez takıldı, iş durdu",
    "brief_changed": "İşin metni onayından sonra değişti; yeniden ekle ve onayla",
    "sessions_used_up": "Oturumlar bitti; yeniden ekle: küçük adım ya da çok oturum",
    "time_used_up": "Süre bitti; yeniden ekle: daha küçük adım ya da çok süre",
}
LIVE_OTHER = "Beklenmeyen bir nedenle durdu"
RESUME_WHY = {  # what resume_trial and cut_runs can answer beside the words a start can end with; for the row (VZRESUME1)
    "not_cut": "Bu iş artık kaldığı yerden sürdürülemez",
    "once": "Bu iş zaten bir kez sürdürüldü; servis yeniden başlayınca yeniden dene",
    "cut_failed": "Yarım kalan işler okunamadı; yeniden bas",
    "resume_failed": "İş kaldığı yerden sürdürülemedi",
    "at_pause": "Bu iş takıldığı adımda bekliyor; bir daha dene ya da durdur",
    "stuck_twice": LIVE_WHY["stuck_twice"],
    "brief_changed": LIVE_WHY["brief_changed"],
    "ledger_refused": "Kayıt bu adımı kabul etmedi; yeniden bas",
    "no_reviewer": LIVE_WHY["no_reviewer"],
    "trial_taken": "Başka bir iş gerçek çalıştırma için sırada; bitince yeniden bas",
    "lease_held": "Önceki çalışmanın kapandığı kesin değil; en çok 30 dakika sonra yeniden bas",
    "io": "Çalıştırma izni yazılamadı; yeniden bas",
    "bad_argument": "İstek geçersiz",
}
# PROJPAUSE2: what the child says when it refuses "stop" or "again" for a paused job, word for word as work_proc
# writes it, plus its two ends "busy" and "unknown_run"; for the two clicks (VZPACK1). Behind "approval refused"
# the child adds ": <why>".
PAUSED_WHY = {
    "the run is not paused": "Bu iş artık duraklatılmış değil",
    "the stop marks cannot be read": "Durdurma kayıtları okunamadı; yeniden bas",
    "the operator stopped it": "Bu işi sen durdurdun",
    "not one stuck slice": "Takılan tek bir adım yok, bu iş yeniden denenemez",
    "it was tried again already": "Bu adım zaten bir kez daha deneniyor",
    "it is stuck for the second time": "Bu adım ikinci kez takıldı, bir daha denenmez",
    "the finding cannot be read": "Adımın neden takıldığı okunamadı",
    "the slice cannot be tried again": "Bu adım yeniden denenemez",
    "approval refused": "Planın onayı artık geçerli değil",
    "the time of the job ran out": "İşin süresi doldu",
    "the brief is not ready": "İşin tanımı hazır değil",
    "the budget is spent": "İşin bütçesi bitti",
    "the inbox cannot be read": "Yazdığın düzeltme okunamadı; yeniden bas",
    "the sentence says nothing new": "Yazdığın cümle yeni bir şey söylemiyor; nedeni yaz ve yeniden bas",
    "the ledger refused the move": "Kayıt bu adımı kabul etmedi; yeniden bas",
    "busy": RESUME_WHY["lease_held"],
    "unknown_run": "Bu iş kayıtta yok",
}
# VXMARK1: the part of a live job that was at work, as jarvis.work_live_ports leaves it in the work folder
LIVE_STEPS = {"write": "Yazma", "test": "Test", "review": "İnceleme", "delivery": "Teslim"}
_STEP_OF = {"not_delivered": "delivery", "destination_exists": "delivery", "unavailable": "delivery",
            "input": "delivery", "approval": "delivery", "brief": "delivery", "repo": "delivery",  # of the finish only
            "check_failed": "test", "check_not_run": "test"}  # these words name their own step
_IN_STEP = frozenset({"run_failed", "unfinished", "needs_input", "paused", "stopped"})  # these end in the step that was at work
_ROOT_NAMES = (("work_root_in_code", "kayıt klasörü JARVIS koduyla iç içe"),  # the longer word first
               ("delivery_root_in_code", "teslim klasörü JARVIS koduyla iç içe"),
               ("stage_root", "yazma klasörü"), ("work_root", "kayıt klasörü"), ("delivery_root", "teslim klasörü"),
               ("project_parent", "teslim klasörü"), ("folders_overlap", "klasörler iç içe"))
LIVE_UNKNOWN = "Teslim belirsiz"
DELIVERY = "-teslim-"
_DELIVERY = re.compile(r'[^\\/:*?"<>|]{1,120}' + DELIVERY + _INTAKE_FACTS["run"].pattern)


def step_path(work, run_id):
    """Where the live child of run_id says which step is at work: one word of LIVE_STEPS."""
    return Path(work) / "projects" / f"step-{run_id}.txt"


def read_step(work, run_id):
    """That word, checked at byte level; None for everything else."""
    try:
        with open(step_path(work, run_id), "rb") as f:
            word = f.read(17).decode("ascii")
    except (OSError, TypeError, ValueError):
        return None
    return word if word in LIVE_STEPS else None


# What the row of a running live job says; "" (the row stays plain) for every other word.
STAGE_WORDS = {"write": "yazılıyor", "test": "test ediliyor", "review": "inceleniyor", "delivery": "teslim ediliyor"}
STAGE_EVERY = 1.0  # seconds between two looks at the step record
_PART = re.compile(r"([1-9][0-9]?)/([1-9][0-9]?)")


def part_path(work, run_id):
    """Where the live child of run_id says which part of a job of more than one part is at work: "2/5"."""
    return Path(work) / "projects" / f"part-{run_id}.txt"


def read_part(work, run_id):
    """That text, checked at byte level; None for everything else."""
    try:
        with open(part_path(work, run_id), "rb") as f:
            got = _PART.fullmatch(f.read(17).decode("ascii"))
    except (OSError, TypeError, ValueError):
        return None
    return got[0] if got and int(got[1]) <= int(got[2]) and got[2] != "1" else None


def stage_words(step, part=None):
    """The words for a step of LIVE_STEPS and a text of read_part; the delivery is of the whole job."""
    words = STAGE_WORDS.get(step, "") if type(step) is str else ""
    return f"{part}. parça {words}" if words and step != "delivery" and type(part) is str else words


def _folder_words(name):
    """The name of a delivery folder, short enough for a row."""
    head, _, run = name.rpartition(DELIVERY)
    return f"{head if len(head) <= 40 else head[:39] + ELLIPSIS}{DELIVERY}{run}"


def reviewer_present():
    """True when this computer has the reviewer program a real run needs. Starts nothing."""
    from jarvis import trusted_exec  # here and not jarvis.codex: that one would load jarvis.intent into the service
    return trusted_exec.resolve_trusted_executable("codex") is not None


REJECTED = "Sonucu kabul etmedin"
_REJECTED = re.compile(r"""rejected: example ([1-9][0-9]?)\b(?: '((?:[^'\\]|\\.)*)| "((?:[^"\\]|\\.)*))?""")
SAID_CAP = 80  # characters of the example in his row


def _said_no(said):
    """The row of a rejection: the number of the example and its words, cut to one line. The child writes the words
    the way Python shows a text, and its report may end in the middle of them."""
    words = said[2] or said[3] or ""
    words = " ".join(re.sub(r"\\(.)", lambda c: " " if c[1] in "nrt" else c[1], words).split())
    if not words:
        return f"{REJECTED}: {said[1]}. örnek"
    whole = said.string[said.end():said.end() + 1] in ("'", '"')  # the last sign of a whole one is its closing quote
    if len(words) > SAID_CAP or not whole:
        words = words[:SAID_CAP - 1].rstrip(" \\") + ELLIPSIS
    return f"{REJECTED}: {said[1]}. örnek “{words}”"


def live_why(reason, step=None):
    """The short Turkish sentence for a reason of the live chain; None for every other reason (the row stays plain).
    step: the word of LIVE_STEPS that was at work; the sentence then begins with it."""
    if type(reason) is not str or not reason.startswith(LIVE):
        return None
    word, _, more = reason[len(LIVE):].partition(": ")
    if word == "delivery_unknown":  # the one word that names a folder; nothing is tried again by itself
        if not _DELIVERY.fullmatch(more) or not more.isprintable():
            return LIVE_UNKNOWN
        return f"{LIVE_UNKNOWN}: {_folder_words(more)}"
    if word == "root_invalid" and (which := next((n for w, n in _ROOT_NAMES if more.startswith(w)), None)):
        return f"Klasör uygun değil: {which}"
    if word == "needs_input" and (said := _REJECTED.match(more)):
        return _said_no(said)
    why, known = LIVE_WHY.get(word, LIVE_OTHER), LIVE_STEPS.get(_STEP_OF.get(word))
    if known is None and (word in _IN_STEP or word not in LIVE_WHY) and type(step) is str:
        known = LIVE_STEPS.get(step)
    return why if known is None else f"{known} adımında: {why}"


def read_card_text(path):
    """The contract text for a plan card as {"end", "run", "plan_hash", "text"}, checked at byte level; else None."""
    got = _report_json(path, CARD_TEXT_CAP)
    if type(got) is not dict or set(got) != {"end", "run", "plan_hash", "text"} or got["end"] != "text":
        return None
    if any(type(got[k]) is not str or not _INTAKE_FACTS[k].fullmatch(got[k]) for k in ("run", "plan_hash")):
        return None
    return got if type(got["text"]) is str and got["text"].strip() else None


def row_dialog(db, folder, item_id, boot, start_child, wait_s):
    """The dialog of one Kalanlar row, each turn in a child of start_child; None when its work folder cannot be made."""
    try:
        work = Path(folder) / "work_dialog"
        work.mkdir(parents=True, exist_ok=True)
        command = [sys.executable, "-I", "-c", DIALOG_CODE, "--item", item_id, "--folder", str(folder)]
        return contract_dialog.ContractDialog(db, work, boot, command, timeout_s=wait_s, launch=start_child)
    except (OSError, TypeError, ValueError):
        return None


def saved_brief_hash(path):
    """The hash of the brief in a saved file, checked at byte level (a child wrote it); None when it holds no brief."""
    got = _report_json(path, BRIEF_CAP)
    try:
        return clarify.brief_hash(clarify.fill_brief(clarify.ProjectBrief(), got)) if type(got) is dict else None
    except (TypeError, ValueError):
        return None


def brief_goal(path):
    """The goal of the saved brief in one short line, for the row of a run that a restart cut; None when it cannot be read."""
    got = _report_json(path, BRIEF_CAP)
    try:
        goal = clarify.fill_brief(clarify.ProjectBrief(), got).goal if type(got) is dict else None
        return " ".join(goal.split())[:80] or None
    except (AttributeError, OSError, TypeError, ValueError):
        return None


def stuck_words(stuck):
    """The three checked values of a report's "stuck", in the fixed words of the card."""
    return work_card.stuck_words(*stuck)


def brief_folder(path):
    """The project folder a saved brief names, or None. Only for what a row says: the child of a real run
    looks at the folder of the approved plan itself."""
    got = _report_json(path, BRIEF_CAP)
    try:
        folder = clarify.fill_brief(clarify.ProjectBrief(), got).target_location if type(got) is dict else None
        return folder if app_home.plain_local(folder) else None
    except (AttributeError, OSError, TypeError, ValueError):
        return None


# AC7ACCEPT2: a finished run that waits for his yes, or only for its delivery.
ACCEPT_DIR = "work_accept"
_ITEM_OF = re.compile("item-([0-9a-f]{16})")
WAITING_CAP, WAITING_BYTES = 8, 16 * 1024  # runs in one report, bytes of it
PAGE, PAGE_CAP = "OZET.txt", 64 * 1024  # the summary page of a delivery, as work_deliver writes it
_WAITING_FACTS = {"run": _INTAKE_FACTS["run"], "state": re.compile("accepting|integrating"),
                  "plan_hash": _INTAKE_FACTS["plan_hash"], "brief_hash": _INTAKE_FACTS["plan_hash"],
                  "commit": re.compile("[0-9a-f]{40}|[0-9a-f]{64}"), "plan_size": _INTAKE_FACTS["plan_size"]}


def answers_path(state, run_id):
    """The one file his answers for this run are kept in: the name accept_store gives it."""
    return Path(state) / ACCEPT_DIR / f"{hashlib.sha256(run_id.encode('ascii')).hexdigest()}.json"


def read_waiting_report(path):
    """What the ledger child says of each run that waits, by run id, checked at byte level; None for any other report.
    An entry that is not well formed is left out: it hides no other run."""
    got = _report_json(path, WAITING_BYTES)
    if type(got) is not dict or set(got) != {"end", "runs"} or got["end"] != "done" \
            or type(got["runs"]) is not list or len(got["runs"]) > WAITING_CAP:
        return None
    known = {}
    for run in got["runs"]:
        if type(run) is not dict or set(run) != {*_WAITING_FACTS, "numbers"} or not _numbers_ok(run["numbers"]) \
                or any(type(run[k]) is not str or not rule.fullmatch(run[k]) for k, rule in _WAITING_FACTS.items()) \
                or run["state"] == "accepting" and not run["numbers"] or run["run"] in known:
            continue
        known[run["run"]] = run
    return known


def accept_pending(facts, path):
    """The result of one run as the accept card asks for it: the words are those of his own saved brief, and only
    when that is the brief the ledger holds. None for every other file."""
    got = _report_json(path, BRIEF_CAP)
    try:
        brief = clarify.fill_brief(clarify.ProjectBrief(), got)
        if type(got) is not dict or not app_home.plain_local(brief.target_location):
            return None
        brief = dataclasses.replace(brief, target_location=os.path.realpath(brief.target_location))
        read = work_contract.contract(brief)
        if type(read) is not work_contract.Contract or read.digest != facts["brief_hash"] \
                or [item.number for item in read.items if item.manual] != facts["numbers"]:
            return None
    except (AttributeError, OSError, TypeError, ValueError):
        return None
    return accept_card.Pending(facts["run"], facts["plan_hash"], facts["brief_hash"], facts["commit"], brief,
                               tuple(facts["numbers"]))


class Accepts:
    """The results that wait for his acceptance: the next card of each, and his taps on disk before anything goes on.
    It holds no approval: the card flow has checked the tap, and the child reads the store again by itself."""

    def __init__(self, state):
        self._state, self._folder = Path(state), Path(state) / ACCEPT_DIR
        self._lock, self._waits = threading.Lock(), {}  # run id -> (Pending with every number, numbers on its card)
        self._approve = accept_card.accept_action(self._asked, self._record)

    def next_card(self, facts):
        """The next card of this result, None when he has answered everything, or a typed refusal."""
        run = facts["run"]
        whole = accept_pending(facts, self._state / "work_briefs" / f"{_ITEM_OF.match(run)[1]}.json")
        if whole is None:
            return Refused("brief_changed")
        with self._lock:
            try:
                self._folder.mkdir(parents=True, exist_ok=True)
            except OSError:
                return Refused("io")
            said = accept_store.collected(self._folder, run, whole.plan_hash, whole.brief_hash, whole.commit)
            rest = accept_store.missing(whole, said)
            if type(rest) is not accept_store.Missing:
                return Refused(rest.code)
            if said is not None and said.rejected:  # one no is enough: nothing more is asked
                self._waits.pop(run, None)
                return None
            if rest.too_long:
                return Refused("too_long")
            if not rest.cards:
                self._waits.pop(run, None)
                return None
            asked = dataclasses.replace(whole, numbers=rest.cards[0])
            card = accept_card.ask_card(asked)
            if type(card) is not accept_card.AskCard:
                return Refused(card.code)
            self._waits[run] = asked
            return card

    def _asked(self, run):
        with self._lock:
            return self._waits.get(run)

    def _record(self, answer):
        return accept_store.record(self._folder, answer)

    def approve(self, run, ref_hash):
        """The action of the card flow: True only when his yes is on disk."""
        return self._approve(run, ref_hash) is True

    def reject(self, run, ref_hash):
        """His no: the sentence that names the example, once it is on disk; else None."""
        asked, answer = self._asked(run), accept_card.rejection(self._asked, run, ref_hash)
        if type(answer) is not accept_card.Answer or self._record(answer) is not True:
            return None
        texts = {item.number: item.text for item in work_contract.contract(asked.brief).items}
        names = ", ".join(f"{n}. örnek “{' '.join(texts[n].split())[:200]}”" for n in answer.rejected)
        return f"{REJECTED}: {names}"


def keep_page(delivery_root, name, run_id, out_root):
    """Copy the summary page of a finished delivery to the folder "Aç" reads; the file name there, else None."""
    if type(run_id) is not str or type(name) is not str or not _DELIVERY.fullmatch(name) or not name.endswith(DELIVERY + run_id):
        return None
    part = None
    try:
        folder = Path(delivery_root) / name
        page = folder / PAGE
        if any(_linked(place) for place in (folder, page)) or not page.is_file():
            return None
        with open(page, "rb") as f:
            info = os.fstat(f.fileno())  # of the open file: what is checked is what is read
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or _linked(folder) \
                    or not os.path.samestat(info, os.lstat(page)):
                return None  # another name of the file: its text can be that of any file
            raw = f.read(PAGE_CAP + 1)
        if not raw.strip() or len(raw) > PAGE_CAP:
            return None
        raw.decode("utf-8")
        kept = Path(out_root) / f"teslim-{run_id}.md"
        if not _straight(kept.parent):  # out_root() judged it once, at the start of the service
            return None
        kept.parent.mkdir(parents=True, exist_ok=True)
        new = kept.with_name(f"{kept.name}.{secrets.token_hex(4)}.part")
        with open(new, "xb") as f:
            part = new
            # Again, with the file open: Windows renames no folder with an open file in it.
            if not _straight(kept.parent) or not os.path.samestat(os.fstat(f.fileno()), os.lstat(part)):
                return None
            f.write(raw)
        os.replace(part, kept)
    except (OSError, TypeError, ValueError):
        return None
    finally:
        if part is not None:
            with contextlib.suppress(OSError):
                part.unlink(missing_ok=True)
    return kept.name


def _linked(path):
    return path.is_symlink() or path.is_junction()


def _straight(folder):
    """No part of the path to folder, as far as it is there, is a link; an OSError when nobody can say."""
    for place in (*reversed(folder.parents), folder):
        try:
            os.lstat(place)
        except FileNotFoundError:
            return True  # nothing below it either
        if _linked(place):
            return False
    return True


def start_mark(item_id, work, brief_hash):
    """What one "evet" belongs to: the row, its text and the brief that was shown; None when one of them is missing."""
    if any(type(part) is not str for part in (item_id, work, brief_hash)):
        return None
    return item_id, hashlib.sha256(work.encode("utf-8", "surrogatepass")).hexdigest(), brief_hash


def read_intake_report(path):
    """The intake child's {"end", ...facts}, checked at byte level like read_work_report; else None.
    Only an end that is not good may say "refusals", the codes that tell why there is no plan."""
    got = _report_json(path)
    if type(got) is not dict or type(got.get("end")) is not str or got["end"] not in INTAKE_ENDS:
        return None
    facts = set(got) - {"end"}
    if got["end"] in INTAKE_KEYS:
        more = INTAKE_MORE if got["end"] == "approved" and facts & INTAKE_MORE else frozenset()
        if facts != INTAKE_KEYS[got["end"]] | more:
            return None
    elif "refusals" in facts:
        codes = got["refusals"]
        if type(codes) is not list or not 0 < len(codes) <= REFUSALS_CAP \
                or not all(type(c) is str and _REFUSAL.fullmatch(c) for c in codes) or len(set(codes)) != len(codes):
            return None
        facts.remove("refusals")
    if not facts <= set(_INTAKE_FACTS) or got["end"] not in INTAKE_KEYS and facts & INTAKE_MORE:
        return None
    if any(type(got[k]) is not str or not _INTAKE_FACTS[k].fullmatch(got[k]) for k in facts):
        return None
    return got


def _take(path):
    """The report, read once. Its file goes, unless it names a cause: that one stays for the operator."""
    report, cause = _split_cause(_report_json(path))
    got = _checked_report(report)
    if got is None or not cause:
        try:
            Path(path).unlink(missing_ok=True)
        except OSError:
            pass
    return got


def _close(proc):
    try:
        proc.close()  # closing the job object kills the child tree
        return True
    except Exception:  # noqa: BLE001
        return False


def _alive(proc):
    try:
        return proc.alive() is True
    except Exception:  # noqa: BLE001
        return False


def _utcnow():
    return datetime.now(timezone.utc)


def snapshot_path(reports, job_id):
    """AC3RUNS1: where the child of job_id writes its snapshot, next to its report <job_id>.json."""
    try:
        return Path(reports) / f"{job_id}.snap.json" if _RUN_ID.fullmatch(job_id) else Refused("bad job id")
    except TypeError:
        return Refused("bad argument")


_PAUSED_NO = {"the run is not paused": "not_paused", "it is stuck for the second time": "stuck_twice",
              "the ledger refused the move": "ledger_refused"}


def _paused_no(got, other):
    """The refusal word for the report of a "stop" or "again" child; other when it says nothing this service knows."""
    if type(got) is not dict:
        return other
    if got["end"] in ("busy", "unknown_run"):
        return "lease_held" if got["end"] == "busy" else "unknown_run"
    why = str(got.get("reason")).partition(":")[0]  # "approval refused: <why>"
    return _PAUSED_NO.get(why) or (why if why in PAUSED_WHY else other)


class WorkRuns:
    """JOBPROC1: start, watch, stop and recover work-runs, each in its own job-object child.

    The child's exit and its one report line come back. AC3RUNS1: child text reaches a window only
    as a detail() row, which the injected redactor has passed; correct() leaves data for the child's
    next task in <state>/work_runs, approves nothing and never opens the ledger."""

    cut = ()  # DAYKEEP1: the runs that the sweep of this start closed while they ran

    def __init__(self, sources, root, state, boot, *, code=WORK_CODE, launch=None, available=None,
                 clock=time.monotonic, wait=WORK_WAIT, poll=0.05, redact=None, now=_utcnow,
                 detail_age=DETAIL_AGE, usage=None, live=None, start_now=_utcnow):
        # AC2WIRE2: the queue's own (status file, ledger file); a child without them never has quota
        self._usage = () if usage is None else ("--usage-status", str(usage[0]), "--usage-ledger", str(usage[1]))
        self._redact, self._now, self._detail_age, self._start_now = redact, now, detail_age, start_now
        self._sources, self._code, self._launch, self._available = sources, code, launch, available
        self._clock, self._wait, self._poll, self._boot = clock, wait, poll, boot
        self._lock, self._halt, self._live, self._closed, self._bad = threading.Lock(), threading.Event(), {}, False, None
        self._watchers = []  # (run id, thread) of each watcher that may still write its job's end
        self._starting = None  # the run id whose start() holds _lock
        self._ended = None  # AC7ACCEPT2: who is told of each end
        self._first = ()  # the runs whose child ended last, latest first: a waiting report tells of them first
        self._marked = set()  # run ids whose ended job left a trial mark that could not be removed
        # The run id whose resume_trial() is on its way, (run id,) for a plain resume(): that one has no mark of its
        # own, so it keeps no mark from its end. No other job starts meanwhile.
        self._resuming, self._dropped = None, False  # _dropped: drop_trial came while resume_trial was at work
        self._resumed = set()  # run ids that went on in this service, or may have: each goes on once
        self._again = set()  # run ids whose one more round may have been taken: nobody knows how that child ended
        self._asking = threading.Lock()  # one question for the cut runs at a time: they share a report file
        # E3FACTS1: a lock of their own, for the ladder must never wait for a start(); _lock may be held around it
        self._facts_lock, self._facts, self._quiet = threading.Lock(), {}, set()
        self._unclosed = False  # a child's close failed; it stays set, for a second close of that child says nothing
        try:
            self._db, self._leases = Path(root).joinpath(*WORK_DB), Path(root) / "build" / "work_leases"
            self._state = Path(state)
            self._reports = self._state / "work_runs"
            # AC2LIVEWIRE1: (stage, work, delivery) roots; without them no child ever opens a live program
            roots = () if live is None else tuple(zip(LIVE_FLAGS, map(os.fspath, live), strict=True))
            self._roots = tuple(itertools.chain.from_iterable(roots))
            self._work_root = dict(roots).get("--work-root")
            self._delivery_root = dict(roots).get("--delivery-root")
            self._paused = {}  # run id of a job that stands -> its last card; only of this run of the service
        except (TypeError, ValueError):
            self._bad = "bad argument"
        if self._bad is None and (type(boot) is not str or not _BOOT.fullmatch(boot) or type(code) is not str
                                  or not callable(clock)):
            self._bad = "bad argument"
        if self._bad is None and (not isinstance(sources, Sources)
                                  or sources.register("work_run", self._stopper) is not None):
            self._bad = "no_jobs"

    def _stopper(self, *_a, **_k):
        return js.PENDING  # the mark is written; the child reads it at its next step boundary

    def _ready(self):
        try:
            return (self._available or owned_process.ownership_is_available)() is True
        except Exception:  # noqa: BLE001
            return False

    def _shut(self, proc):
        """Close a child; a failed close is kept for close_all."""
        ok = _close(proc)
        if not ok:
            self._unclosed = True
        return ok

    @contextlib.contextmanager
    def _launching(self, run_id):
        """Under _lock: close_all names run_id while its start() is still in here."""
        self._starting = run_id
        try:
            yield
        finally:
            self._starting = None

    def _spawn(self, mode, report, extra=()):
        argv = [sys.executable, "-I", "-c", self._code, "--mode", mode, "--db", str(self._db),
                "--state", str(self._state), "--lease-dir", str(self._leases), "--boot", self._boot,
                "--report", str(report), *extra]
        try:
            self._reports.mkdir(parents=True, exist_ok=True)
            proc = (self._launch or owned_process.launch_owned)(argv)
        except Exception:  # noqa: BLE001
            return Refused("spawn_failed")
        if not callable(getattr(proc, "alive", None)) or not callable(getattr(proc, "close", None)):
            self._shut(proc)
            return Refused("spawn_failed")
        return proc

    def _end_mark(self, run_id):
        """The trial mark ends with its job. One that cannot be removed, also at a second try, is kept in mind: start asks."""
        if end_trial(self._state, run_id, self._boot) or end_trial(self._state, run_id, self._boot):
            self._marked.discard(run_id)
            return True
        self._marked.add(run_id)
        return False

    def _tell_end(self, run_id, report):
        """The host hears that a place is free: a run ended (its report) or the slot was given back (None)."""
        if self._ended is not None:
            try:
                self._ended(run_id, report)
            except Exception:  # noqa: BLE001 - the end is recorded; only its card or row is missing
                _log.warning("the end of a run was not shown")

    def _give_back(self, run_id, job=None, claims=None, wrote=False):
        """The ONE place that frees the slot _resuming, after any use and after an error; the host hears it once.

        job: the job the use started; its own end tells then, so nothing is said here unless it ended already, while
        the slot was still taken. claims: the set that lets go of the run. wrote: the mark is of this use and ends
        with it when no job began."""
        began = type(job) is str
        with self._lock:
            self._resuming = None
            if claims is not None:
                claims.discard(run_id)
            if (wrote or self._dropped) and not began:
                self._not_begun(run_id)
            self._dropped = False  # it was of this use
            tells = not began or run_id not in self._live
        if tells:
            self._tell_end(run_id, None)

    def _not_begun(self, run_id):
        """Under _lock: a start in which no job began ends its mark too, but never that of a live run, or of one
        that is being resumed: resume_trial ends its own."""
        if run_id not in self._live and run_id != self._resuming:
            self._end_mark(run_id)

    def waiting_args(self):
        """The arguments of the child that reads from the ledger which runs wait for his yes or their delivery."""
        first = self._first  # its cap must not leave out the run that is asked about
        return ("--mode", "waiting", "--db", str(self._db), "--state", str(self._state),
                "--lease-dir", str(self._leases), "--boot", self._boot, *(("--first", ",".join(first)) if first else ()))

    def on_end(self, call):
        """call(run id, report or None) after each child of a run, once the run may be started again."""
        self._ended = call

    def delivered_page(self, run_id, got, out_root):
        """The file name of the summary page in out_root when this end delivered the run, else None."""
        if not self.live or got is None or got["end"] != "done" or "delivery" not in got:
            return None
        return keep_page(self._roots[self._roots.index("--delivery-root") + 1], got["delivery"], run_id, out_root)

    def start(self, run_id, shown=None, answered=False):
        """Start run_id in its own child: the job id, or a typed refusal (one live child per run id). shown: the row's title.
        answered: he has said on the accept cards all that this run asked; the child reads it from the store."""
        return self._start(run_id, shown, None, answered)

    def finish(self, run_id, shown=None, answered=False):
        """The service's own going on with a run whose result waits, without a click: no trial mark and no size gate. Its
        child (--finish-only) takes no slice and asks the ledger and the stop marks itself."""
        return self._start(run_id, shown, None, answered, only=True) if self.live else Refused("closed")

    def _start(self, run_id, shown, resuming, answered=False, only=False):
        """start(), or with ``resuming`` the last step of the resume_trial() of that run, which alone may pass it, or
        with ``only`` finish(), which never ends the mark of his own click."""
        if type(run_id) is not str or not _RUN_ID.fullmatch(run_id):
            return Refused("bad run id")
        if self._bad is not None and self._bad != "no_jobs":
            return Refused(self._bad)
        if self._bad is not None or not self._ready():
            with self._lock:
                only or self._not_begun(run_id)
            return Refused("not_available" if self._bad is None else self._bad)
        with self._lock, self._launching(run_id):
            if self._closed:
                only or self._not_begun(run_id)
                return Refused("closed")
            if run_id in self._live or self._resuming != resuming or only and self._live:
                return Refused("busy")
            if only:
                try:
                    mark = _trial(self._state)
                except (OSError, TypeError, ValueError):
                    return Refused("io")
                if mark is not None and mark["boot"] == self._boot and mark["run"] not in self._marked:
                    return Refused("trial_taken")  # his own click is on its way: it goes first
            try:
                job_id = self._sources.begin("work_run", run_id, stoppable=True, shown=shown)
            except Exception:  # noqa: BLE001 - as a begin that gives no job id
                job_id = None
            if type(job_id) is not str:
                only or self._not_begun(run_id)
                return Refused("no_jobs")
            if self._roots and run_id in self._marked and not self._end_mark(run_id):
                self._sources.end(job_id, False, live_why(LIVE + "trial_left"))  # the old mark would open this job
                return Refused("spawn_failed")  # a word with a text at every caller; the row says why
            if self._roots:
                with contextlib.suppress(OSError):  # the word of an earlier job of this run is not the one of this job
                    step_path(self._work_root, run_id).unlink(missing_ok=True)
                with contextlib.suppress(OSError):
                    part_path(self._work_root, run_id).unlink(missing_ok=True)
                self._paused.pop(run_id, None)
            if self._roots and resuming is None and _start_trial(self._state, run_id, self._boot, self._start_now) is not None:
                self._end_mark(run_id)  # with the click's moment it would start with its time half gone: a new click is better
                self._sources.end(job_id, False)
                return Refused("spawn_failed")
            report = self._reports / f"{job_id}.json"
            # the folder correct() writes to and the file detail() reads; work_proc refuses any other pair
            proc = self._spawn("run", report, ("--run", run_id, "--job", job_id, "--inbox", str(self._reports),
                                               "--snapshot", str(snapshot_path(self._reports, job_id)), *self._usage,
                                               *(("--answers", str(answers_path(self._state, run_id))) if answered else ()),
                                               *(("--finish-only", "1") if only else ()), *self._roots))
            if type(proc) is Refused:
                self._end_mark(run_id)
                self._sources.end(job_id, False)
                return proc
            self._live[run_id] = (job_id, proc)
            try:
                thread = threading.Thread(target=self._watch, args=(run_id, job_id, proc, report, shown), daemon=True)
                thread.start()
                self._watchers = [w for w in self._watchers if w[1].is_alive()] + [(run_id, thread)]
            except Exception:  # noqa: BLE001
                self._shut(proc)
                self._live.pop(run_id, None)
                self._end_mark(run_id)
                self._sources.end(job_id, False)
                return Refused("spawn_failed")
        return job_id

    def _learn(self, run_id, shown, got, job_ids):
        """Keep what a report says of run_id. job_ids: its ended jobs, which are not told while the run waits."""
        waits = _read_waits(got["waits"], (run_id,)) if "waits" in got else {}
        with self._facts_lock:
            old = self._facts.get(run_id)
            word, at = waits.get(run_id, ("", 0))
            name = title(shown if type(shown) is str and shown else run_id, "work_run")
            if word:
                self._facts[run_id] = RunFact(run_id, name, word, at)
                self._quiet.update(job_ids)
            elif got["end"] in ("done", "failed"):  # any other end says nothing about the wait
                # also with no earlier fact: the wait may be known only to the ladder, from before a restart
                self._facts.pop(run_id, None)  # the newest end is the last entry
                self._facts[run_id] = RunFact(run_id, name, "over", 0) if old is None else dataclasses.replace(old, word="over")
                ended = [key for key, fact in self._facts.items() if fact.word == "over"]
                for key in ended[:max(0, len(ended) - OVER_CAP)]:
                    del self._facts[key]  # bounded: the oldest ended runs are forgotten first

    def attention(self):
        """For the alert ladder: (WorkRun rows, ids that wait for his acceptance, ids of the jobs not to tell).

        A run whose state is unknown is a None row: the ladder names it and raises nothing for it."""
        from jarvis.work_ledger import RunState, WorkRun
        with self._facts_lock:
            facts, quiet = tuple(self._facts.values()), frozenset(self._quiet)
        rows = []
        for fact in facts:
            if fact.word == _UNKNOWN_WAIT:
                rows.append(None)
                continue
            at = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=fact.at_ms)
            resume = RunState.BUILDING if fact.word in ("blocked", "decision") else None
            rows.append(WorkRun(fact.run_id, RunState[_WAIT_STATES[fact.word]], at, at, resume_state=resume))
        return tuple(rows), tuple(f.run_id for f in facts if f.word == "acceptance"), quiet

    def facts(self):
        """The RunFact of each run that waits, or ended without a wait since the start of the service (the last
        OVER_CAP of those)."""
        with self._facts_lock:
            return tuple(self._facts.values())

    def _watch(self, run_id, job_id, proc, report, shown=None):
        told, due = "", None
        try:
            while proc.alive() is True and not self._halt.is_set():
                if self._roots and (due is None or self._clock() >= due):
                    told, due = self._tell_stage(run_id, job_id, told), self._clock() + STAGE_EVERY
                self._halt.wait(self._poll)
        except Exception:  # noqa: BLE001
            pass
        self._shut(proc)
        got = _take(report)
        self._end_mark(run_id)  # the mark ends with its job, also when the child died
        card = self._card(run_id, job_id) if got is not None and "stuck" in got else None
        try:
            snapshot_path(self._reports, job_id).unlink(missing_ok=True)
        except OSError:
            pass
        with self._lock:  # the run is busy until its end is recorded: a new start is then always the later job
            why, where = self._why(run_id, got), self._where(run_id, got)
            if type(card) is dict and card["blocked"]:  # the latest DETAIL_CAP; without a cause it is a card from before the end
                self._paused = dict([*self._paused.items(), (run_id, card)][-DETAIL_CAP:])
            try:
                # Before the end: whoever sees the ended job then also finds its wait. A child that left no
                # report, or a damaged one, told nobody of a wait: that is unknown, not over.
                self._learn(run_id, shown, {"end": "failed", "waits": [[run_id, _UNKNOWN_WAIT, 0]]}
                            if got is None else got, (job_id,))
                self._sources.end(job_id, got is not None and got["end"] == "done", *(() if why is None else (why,)),
                                  **({} if where is None else {"where": where}))
            finally:
                self._live.pop(run_id, None)
                self._first = (run_id, *(run for run in self._first if run != run_id))[:WAITING_CAP]
        self._tell_end(run_id, got)

    def _why(self, run_id, got):
        """What the row says about an end; a live job that did not finish never ends without a sentence."""
        reason = None if got is None else LIVE + got["end"] if got["end"] in ("not_waiting", "stopped") else got.get("reason")
        if not self._roots or got is not None and got["end"] == "done":
            return live_why(reason)
        step = read_step(self._work_root, run_id)
        why = live_why(reason, step) or live_why(LIVE + "-", step)
        return why if got is None or "stuck" not in got else f"{why} ({work_card.stuck_words(*got['stuck'])})"

    def _where(self, run_id, got):
        """Where the result of a live job lies: the name of its own folder in the delivery root, or None."""
        name = None if got is None or got["end"] != "done" else got.get("delivery")
        if name is None or not _DELIVERY.fullmatch(name) or not name.endswith(DELIVERY + run_id):
            return None
        try:
            path = os.path.join(os.path.realpath(self._delivery_root), name)
            if os.path.realpath(path) != path or not os.path.isdir(path):  # a link leads elsewhere
                return None
        except (OSError, TypeError, ValueError):
            return None
        return f"Teslim: {_folder_words(name)}"

    def _tell_stage(self, run_id, job_id, told):
        """Give the row the words of the step at work; the words it has now."""
        seen, again = ((read_step(self._work_root, run_id), read_part(self._work_root, run_id)) for _ in range(2))
        if seen != again:  # the child was between two slices: the next look tells it
            return told
        words = stage_words(*seen)
        if words != told:
            self._sources.tell(job_id, words)
        return words

    def _card(self, run_id, job_id):
        """The last card the child of a job left, checked and redacted, or None."""
        if not callable(self._redact):
            return None
        try:
            return work_card.read_snapshot(snapshot_path(self._reports, job_id), run_id=run_id, job_id=job_id,
                                           now=self._now(), max_age_s=self._detail_age, redact=self._redact)
        except Exception:  # noqa: BLE001 - the clock is injected
            return None

    @property
    def live(self):
        """True when this service has the three folders of a real run."""
        return self._bad is None and bool(self._roots)

    def open_trial(self, run_id, plan_hash, size, at=None):
        """The click: the mark for this one job, or a typed refusal. One live job at a time; a second click on the
        same run is "busy" from the moment its child lives. at: the moment of the click as write_trial takes it."""
        if not self.live:
            return Refused("closed")
        with self._lock:
            if self._closed:
                return Refused("closed")
            if self._live or self._resuming is not None:
                return Refused("busy")
            no = write_trial(self._state, self._boot, run_id, plan_hash, size, at)
            if no is None:
                self._marked.discard(run_id)  # an old mark that could not be removed was replaced by this one
            return no

    def drop_trial(self, run_id):
        """The mark of a job that will not start any more; one that cannot be removed closes the next start."""
        with self._lock:
            if run_id == self._resuming:
                self._dropped = True  # resume_trial ends the mark when it starts no job
                return True
            if run_id in self._live:
                return True
            gone = self._end_mark(run_id)
        if gone:
            self._tell_end(run_id, None)  # no child ends here, and another run may wait for this mark
        return gone

    def cut_runs(self):
        """Which runs that a restart cut can go on now, newest last: [{"run", "plan_hash", "size"}], or a Refused.

        A child reads the ledger and writes nothing; this waits for it, at most WORK_WAIT. It starts no job. A run
        that already went on in this service is not named again."""
        got = self._cut_facts()
        if type(got) is Refused:
            return got
        with self._lock:
            return [one for one in got if one["run"] not in self._resumed and one["run"] not in self._live]

    def _cut_facts(self):
        if self._bad is not None:
            return Refused(self._bad)
        try:
            if not self._db.is_file():
                return []  # no ledger yet: nothing was cut
        except OSError:
            return Refused("no_db")
        if not self._ready():
            return Refused("not_available")
        with self._asking:
            if self._closed:
                return Refused("closed")
            got = self._ask("cut", self._reports / f"cut-{self._boot}.json")
        if type(got) is Refused:
            return got
        return got["cut"] if got is not None and got["end"] == "done" and "cut" in got else Refused("cut_failed")

    def resume_trial(self, run_id, at=None, shown=None):
        """The click on a run that a restart cut: it goes on once, with a NEW mark. The job id, or a typed refusal.

        Only a click calls this, no boot and no timer. The rules are those of open_trial (three folders, a
        reviewer, no other live job) and the child's: a build a restart cut, whose approval still holds. The run
        is claimed before the first step, so a second click is "busy", and "once" when it already went on in this
        service. The claim ends only when it is sure that the run did not go on; without a job the mark that this
        very call wrote ends too, and only that one: the mark of an open_trial() stays for its start.
        It waits for two short children, each at most WORK_WAIT, so never call it on a window's thread.
        at: the moment of the click as write_trial takes it. The budget of the run counts on (run_usage)."""
        if type(run_id) is not str or not _INTAKE_FACTS["run"].fullmatch(run_id):
            return Refused("bad run id")
        if not self.live:
            return Refused("closed")
        with self._lock:
            if self._closed:
                return Refused("closed")
            if self._live or self._resuming is not None:
                return Refused("busy")
            if run_id in self._resumed:
                return Refused("once")
            self._resuming, self._dropped = run_id, False
            self._resumed.add(run_id)
        sure, wrote, job = True, False, None  # sure: the run did not go on; wrote: the mark is of this call
        try:
            if not reviewer_present():
                return Refused("no_reviewer")
            facts = self._cut_facts()
            if type(facts) is Refused:
                return facts
            facts = next((one for one in facts if one["run"] == run_id), None)
            if facts is None:
                return Refused("not_cut")
            with self._lock:
                no = Refused("closed") if self._closed else write_trial(
                    self._state, self._boot, run_id, facts["plan_hash"], facts["size"], at)
                if no is not None:
                    return no
                wrote = True
                self._marked.discard(run_id)  # as in open_trial
            sure = False
            got = self._resume_child(run_id)
            sure = type(got) is Refused or (got is not None and got["end"] != "done")
            if sure or got is None or got["runs"] != [run_id]:
                end, why = (got["end"], got.get("reason")) if type(got) is dict else (None, None)
                return Refused("lease_held" if end == "busy" else
                               "at_pause" if why == "it waits at a stuck slice" else
                               "stuck_twice" if why == "it is stuck for the second time" else
                               "brief_changed" if why == "brief_changed" else  # he has to add and approve it again
                               "ledger_refused" if why == "the ledger refused the move" else "resume_failed")
            job = self._start(run_id, shown, run_id)
            return job
        except Exception:  # noqa: BLE001 - nobody knows how far it came: the claim stays
            return Refused("resume_failed")
        finally:
            self._give_back(run_id, job, self._resumed if sure else None, wrote)

    def stop_paused(self, run_id):
        """His "durdur" on a run that stands at a stuck step: one child ends it. The run id, or a typed refusal.

        It may run beside another live job, and after "stop_failed" it may be asked again: the child ends only a
        run that still stands. It waits for a child as resume_trial does, so never on a window's thread."""
        if type(run_id) is not str or not _INTAKE_FACTS["run"].fullmatch(run_id):
            return Refused("bad run id")
        if not self.live:
            return Refused("closed")
        with self._lock:
            if self._closed:
                return Refused("closed")
            if run_id in self._live or self._resuming is not None:
                return Refused("busy")
            self._resuming = (run_id,)
        try:
            got = self._ask("stop", self._reports / f"stop-{run_id}-{self._boot}.json", ("--run", run_id))
        except Exception:  # noqa: BLE001 - nobody knows how far it came
            got = None
        finally:
            self._give_back(run_id)
        if type(got) is Refused:
            return got
        if got is None or got["end"] != "done" or got["runs"] != [run_id]:
            return Refused(_paused_no(got, "stop_failed"))
        with self._lock:
            self._paused.pop(run_id, None)
        return run_id

    def again_paused(self, run_id, plan_hash, size, at=None, text=None, shown=None):
        """His "bir daha dene" on a run that stands at a stuck step: exactly one more round of that step.

        The job id, or a typed refusal. Built like resume_trial: the claim comes first, then his sentence (data for
        the child, in the inbox), then a NEW mark, and only then the child that spends the round. That a step gets
        one round only is the ledger's rule, not this set: "once" says that nobody knows how an earlier try ended.
        A sentence the child surely did not take is closed again, so it does not stand in the way of the next one.
        It waits for a child, so never call it on a window's thread. at: the moment of his answer."""
        if type(run_id) is not str or not _INTAKE_FACTS["run"].fullmatch(run_id):
            return Refused("bad run id")
        if not self.live:
            return Refused("closed")
        with self._lock:
            if self._closed:
                return Refused("closed")
            if self._live or self._resuming is not None:
                return Refused("busy")
            if run_id in self._again:
                return Refused("once")
            self._resuming, self._dropped = run_id, False
            self._again.add(run_id)
        sure, wrote, noted, job = True, False, None, None
        try:
            if not reviewer_present():
                return Refused("no_reviewer")
            if text is not None:
                ident = f"again-{secrets.token_hex(8)}"  # the same words twice are two answers
                no = work_inbox.append(self._reports, run_id, ident, text)
                if no is not None:
                    return Refused(no.reason)
                noted = ident
            with self._lock:
                no = Refused("closed") if self._closed else write_trial(
                    self._state, self._boot, run_id, plan_hash, size, at)
                if no is not None:
                    return no
                wrote = True
                self._marked.discard(run_id)  # as in open_trial
            sure = False
            got = self._ask("again", self._reports / f"again-{run_id}-{self._boot}.json", ("--run", run_id))
            sure = type(got) is Refused or (got is not None and got["end"] != "done")
            if sure or got is None or got["runs"] != [run_id]:
                return got if type(got) is Refused else Refused(_paused_no(got, "resume_failed"))
            job = self._start(run_id, shown, run_id)
            return job
        except Exception:  # noqa: BLE001 - nobody knows how far it came: the claim stays
            return Refused("resume_failed")
        finally:
            if sure and noted is not None:
                work_inbox.ack(self._reports, run_id, noted)
            self._give_back(run_id, job, self._again if sure or type(job) is str else None, wrote)

    def lives(self, run_id):
        """Has this work-run a live child now?"""
        with self._lock:
            return run_id in self._live

    def live_count(self):
        """How many work-runs have a live child now; one counts from the moment start() returned its id."""
        with self._lock:
            return len(self._live)

    def detail(self):
        """At most DETAIL_CAP job_detail rows, newest run first, or a typed refusal.

        A live run without a good, fresh snapshot of its own simply has no row."""
        if self._bad is not None:
            return Refused(self._bad)
        if not callable(self._redact):
            return Refused("no_redactor")
        try:
            now = self._now()
        except Exception:  # noqa: BLE001
            return Refused("clock_error")
        rows = []
        with self._lock:
            for run_id, (job_id, proc) in reversed(self._live.items()):
                if len(rows) >= DETAIL_CAP:
                    break
                if not _alive(proc):
                    continue
                row = work_card.read_snapshot(snapshot_path(self._reports, job_id), run_id=run_id, job_id=job_id,
                                              now=now, max_age_s=self._detail_age, redact=self._redact)
                if type(row) is dict:
                    rows.append(row)
            rows += [dict(row) for row in reversed(self._paused.values())][:DETAIL_CAP - len(rows)]
        return rows

    def correct(self, job_id, correction_id, text):
        """Leave text for the next task of the live run behind job_id: None once stored, or a typed refusal.

        After "io" retry with the same id and text (work_inbox)."""
        if self._bad is not None:
            return Refused(self._bad)
        if type(job_id) is not str:
            return Refused("bad job id")
        with self._lock:  # held over the write: _watch cannot end the run in between
            if self._closed:
                return Refused("closed")
            run_id, proc = next(((r, p) for r, (j, p) in self._live.items() if j == job_id), (None, None))
            if run_id is None:
                return Refused("not_owned")
            state = next((j.state for j in self._sources.jobs() if j.id == job_id), None)
            if state not in ("running", "stop_failed") or not _alive(proc):  # the same rule as correction_target
                return Refused("not_running")
            got = work_inbox.append(self._reports, run_id, correction_id, text)
        return None if got is None else Refused(got.reason)

    def _ask(self, mode, report, extra=()):
        """One short child, waited for: its report, Refused when none started, None when nobody knows how it ended."""
        _take(report)
        proc = self._spawn(mode, report, extra)
        if type(proc) is Refused:
            return proc
        finished = False
        try:
            start = self._clock()
            while proc.alive() is True:
                if self._halt.is_set() or self._clock() >= start + self._wait:
                    break
                self._halt.wait(self._poll)
            else:
                finished = True
        except Exception:  # noqa: BLE001
            finished = False
        finally:
            self._shut(proc)
        return _take(report) if finished else None

    def _resume_child(self, run_id):
        return self._ask("resume", self._reports / f"resume-{run_id}-{self._boot}.json", ("--run", run_id))

    def recover(self):
        """Once at start: a child runs recover_project_runs. The interrupted run ids, or a typed refusal."""
        if self._bad is not None:
            return Refused(self._bad)
        try:
            if not self._db.is_file():
                return []  # no ledger yet: nothing to recover and no child
        except OSError:
            return Refused("no_db")
        if not self._ready():
            return Refused("not_available")
        got = self._ask("recover", self._reports / f"recover-{self._boot}.json")
        if type(got) is Refused:
            return got
        if got is None or got["end"] != "done":
            return Refused("recover_failed")
        self._sources.run_titles = {run: self._goal(run) for run in got["runs"] if type(run) is str}
        if type(self._sources.recovered_work(got["runs"])) is Refused:
            return Refused("recover_record_failed")  # K95: the unknown_outcome rows must not vanish silently
        waits = {}
        if "waits" in got:
            waits, jobs = _read_waits(got["waits"], tuple(got["runs"])), self._sources.jobs()
            for run_id, (word, at) in waits.items():
                key = _new_id("work_run", run_id).rpartition("-")[0]
                self._learn(run_id, None, {"end": "done", "waits": [[run_id, word, at]]},
                            [job.id for job in jobs if job.id.rpartition("-")[0] == key])
        self.cut = tuple(run for run in got["runs"]  # a run that waited for him has its own row
                         if type(run) is str and waits.get(run, (_UNKNOWN_WAIT, 0))[0] == _UNKNOWN_WAIT)
        return list(got["runs"])

    def _goal(self, run):
        """The title of the run's brief; "İş" when it cannot be read or the run has none."""
        key = run[5:21]
        return _BRIEF_KEY.fullmatch(key) and brief_goal(self._state / "work_briefs" / f"{key}.json") or "İş"

    def own_rows(self, has_row):
        """has_row(run job prefix) -> True while the run has its own row (Sources.own_row); it must take no lock."""
        self._sources.own_row = has_row

    def resume(self, run_id):
        """PROJRESUME1: one child puts a build that a restart cut back to BUILDING; resume_trial is the click.

        The run id, or a Refused. The child decides: it refuses a run that is not a cut build and one whose
        approval no longer holds. No job is made and nothing is driven here."""
        if type(run_id) is not str or not _RUN_ID.fullmatch(run_id):
            return Refused("bad run id")
        if self._bad is not None:
            return Refused(self._bad)
        try:
            if not self._db.is_file():
                return Refused("no_db")
        except OSError:
            return Refused("no_db")
        if not self._ready():
            return Refused("not_available")
        with self._lock:
            if self._closed:
                return Refused("closed")
            if run_id in self._live:
                return Refused("busy")  # its run child is alive: the run is not cut
            if self._resuming is not None:
                return Refused("busy")  # they would share a report file
            self._resuming = (run_id,)
        try:
            got = self._resume_child(run_id)
        finally:
            self._give_back(run_id)
        if type(got) is Refused:
            return got
        if got is None or got["end"] != "done" or got["runs"] != [run_id]:
            return Refused("resume_failed")
        return run_id

    def close_all(self, timeout=CLOSE_TIMEOUT):
        """Service stop: closing each job object kills its child; at most timeout seconds in all for the lock and the
        watchers, whose last step writes the day journal. True when every close went through and every watcher
        ended; Refused("still_running: <run ids>") when one did not or a start() is still in its launch (that
        child is closed by its watcher); False for a failed close of any child, also an earlier one.
        A timeout that is no number up to CLOSE_TIMEOUT_CAP counts as the default; a negative one is no wait."""
        if type(timeout) not in (int, float) or not timeout <= CLOSE_TIMEOUT_CAP:  # nan too; before any other step
            timeout = CLOSE_TIMEOUT
        end = time.monotonic() + max(0.0, timeout)
        self._halt.set()
        locked = self._lock.acquire(timeout=max(0.0, end - time.monotonic()))
        self._closed = True  # also without the lock: no later start() passes
        live, watchers = list(self._live.values()), self._watchers  # start() replaces the list, never changes it
        if locked:
            self._lock.release()
        for _job, proc in live:
            self._shut(proc)
        for _run, thread in watchers:
            thread.join(max(0.0, end - time.monotonic()))
        starting = None if locked else self._starting  # read before _watchers: start() fills that one first
        left = [run_id for run_id, thread in (watchers if locked else self._watchers) if thread.is_alive()]
        left = list(dict.fromkeys(left + ([starting] if starting is not None else [])))
        if left:
            return Refused("still_running: " + ", ".join(left))
        return not self._unclosed
