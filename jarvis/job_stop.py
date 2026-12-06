"""Job stop engine (JOBSTOP1, C2/C3).

stop(root): first the durable mark on the root (JOBREG1 StopMarkStore), then
every job and pending continuation under it, depth-first (children before
their parent), through stoppers injected per kind, each under a time limit.
start() under a marked root is refused. The result is honest: only a
confirmed stop is "stopped". Stopping deletes no output and undoes nothing:
this module touches no file except through the injected mark store.
The service process owns one engine; local and remote windows reach the same
stop(). No network, no model call, nothing sent. No public function raises.
"""

import math
import threading
import time
from dataclasses import dataclass

from jarvis import job_registry as jr

DEFAULT_LIMIT = 5.0
LIMIT_MIN = 0.1
LIMIT_MAX = 60.0
CONFIRMED = "stopped"  # a stopper / cancel returns this when the work has really ended
PENDING = "stopping"  # ...or this when the stop was accepted but not yet confirmed
_POLL = 0.01


@dataclass(frozen=True)
class Refused:
    reason: str


@dataclass(frozen=True)
class Outcome:
    id: str  # job id or continuation id
    state: str  # stopped | stopping | stop_failed
    reason: str | None


@dataclass(frozen=True)
class StopResult:
    root: str
    state: str  # stopped | stopping | stop_failed
    reason: str | None  # the first failure reason, depth-first
    items: tuple  # Outcome per processed job / continuation, in stop order


def _limit_ok(value):
    return type(value) is float and math.isfinite(value) and LIMIT_MIN <= value <= LIMIT_MAX


def make_engine(store, limit=DEFAULT_LIMIT, clock=time.monotonic):
    """A StopEngine over store with the marks it already holds, or Refused."""
    if not _limit_ok(limit):
        return Refused("bad limit")
    try:  # a hostile store may raise from attribute access itself, not only from load()
        if not callable(clock) or not callable(getattr(store, "append", None)):
            return Refused("bad argument")
        marks = store.load()
    except Exception:
        marks = None
    if type(marks) is not set or not all(jr._id_ok(m) for m in marks):
        return Refused("marks_unreadable")
    return StopEngine(store, limit, clock, marks)


class _Flight:
    def __init__(self):
        self.done = threading.Event()
        self.result = None


class StopEngine:
    """Build with make_engine(). One lock orders start() against the mark in stop()."""

    def __init__(self, store, limit, clock, marks):
        self._store = store
        self._limit = limit
        self._clock = clock
        self._marks = set(marks)
        self._lock = threading.Lock()
        self._stoppers = {}  # kind -> callable(job)
        self._jobs = {}  # id -> [Job, root id, state]
        self._conts = {}  # id -> [job id, cancel(), state, root id]
        self._flights = {}  # root id -> _Flight while a stop runs

    def register(self, kind, stopper):
        """Register the stopper for kind (replaces an earlier one); None or Refused."""
        if type(kind) is not str or kind not in jr.KINDS:
            return Refused("unknown kind")
        if not callable(stopper):
            return Refused("not callable")
        with self._lock:
            self._stoppers[kind] = stopper
        return None

    def start(self, job):
        """Register a running job; Refused("stopped_root") under a marked root."""
        refusal = jr._job_refusal(job)  # also "not a job" for a non-Job
        if refusal:
            return Refused(refusal.reason)
        if job.state != "running":
            return Refused("not running")
        with self._lock:
            if job.id in self._jobs or job.id in self._conts:
                return Refused("duplicate id")
            if job.id in self._marks:  # a marked id never comes back, also not as a child: stop(id) must keep meaning that root
                return Refused("stopped_root")
            if job.parent is None:
                root = job.id
            elif job.parent in self._jobs:
                root = self._jobs[job.parent][1]
            else:  # a finished parent that was a stopped root is still a stopped root
                return Refused("stopped_root" if job.parent in self._marks else "unknown parent")
            if root != job.id and self._under(job.id):  # a finished root id that still owns work: reuse would hide it from stop(id)
                return Refused("duplicate id")
            if root in self._marks:
                return Refused("stopped_root")
            if len(self._jobs) + len(self._conts) >= jr.JOB_CAP:
                return Refused("too many jobs")
            self._jobs[job.id] = [job, root, "running"]
        return None

    def add_continuation(self, cont_id, job_id, cancel):
        """Register a pending continuation (retry, scheduled step) of a running job; None or Refused."""
        if not jr._id_ok(cont_id):
            return Refused("bad id")
        if not callable(cancel):
            return Refused("not callable")
        with self._lock:
            if cont_id in self._jobs or cont_id in self._conts or self._under(cont_id):  # a finished root id that still owns work, as in start()
                return Refused("duplicate id")
            if cont_id in self._marks:
                return Refused("stopped_root")
            entry = self._jobs.get(job_id) if jr._id_ok(job_id) else None
            if entry is None:
                return Refused("stopped_root" if jr._id_ok(job_id) and job_id in self._marks else "unknown job")
            if entry[1] in self._marks:
                return Refused("stopped_root")
            if len(self._jobs) + len(self._conts) >= jr.JOB_CAP:
                return Refused("too many jobs")
            self._conts[cont_id] = [job_id, cancel, "scheduled", entry[1]]  # the root outlives finish() of the owner
        return None

    def finish(self, item_id):
        """Forget a job or continuation that ended on its own; None or Refused."""
        with self._lock:
            if type(item_id) is str and self._jobs.pop(item_id, None) is not None:
                return None
            if type(item_id) is str and self._conts.pop(item_id, None) is not None:
                return None
        return Refused("unknown job")

    def states(self):
        """{id: state} of every registered job and continuation."""
        with self._lock:
            out = {i: e[2] for i, e in self._jobs.items()}
            out.update((i, e[2]) for i, e in self._conts.items())
        return out

    def stop(self, job_id):
        """Mark job_id's root, then stop everything under it: a StopResult, or Refused for a bad id."""
        if not jr._id_ok(job_id):
            return Refused("bad id")
        with self._lock:
            entry = self._jobs.get(job_id)
            root = entry[1] if entry else job_id
            if entry is None and root not in self._marks and not self._under(root):  # a finished root id still reaches its live subtree
                return Refused("unknown job")
            flight = self._flights.get(root)
            owner = flight is None
            if owner:
                flight = self._flights[root] = _Flight()
        if not owner:  # a second window: same stop, same result, no second mark
            flight.done.wait()
            return flight.result
        result = StopResult(root, "stop_failed", "engine_error", ())
        try:
            result = self._run(root)
        except Exception:
            pass  # nosec B110 - result already says stop_failed("engine_error")
        with self._lock:
            flight.result = result
            del self._flights[root]
        flight.done.set()
        return result

    def _run(self, root):
        with self._lock:  # the mark and the snapshot under one lock: no start() slips between them
            if root not in self._marks:
                try:
                    wrote = self._store.append(root)
                except Exception:
                    wrote = Refused("io")
                if wrote is not None:
                    return StopResult(root, "stop_failed", "mark_write_failed", ())
                self._marks.add(root)
            plan = self._plan(root)
        items = []
        for item_id, entry, fn, args, reason in plan:
            state, why = ("stop_failed", reason) if fn is None else self._call(fn, args)
            with self._lock:  # the planned entry itself: an id finished and reused meanwhile keeps its own state
                entry[2] = state
            items.append(Outcome(item_id, state, why))
        failed = [o.reason for o in items if o.state == "stop_failed"]
        if failed:
            return StopResult(root, "stop_failed", failed[0], tuple(items))
        state = "stopping" if any(o.state == "stopping" for o in items) else "stopped"
        return StopResult(root, state, None, tuple(items))

    def _under(self, root):
        """True when a registered job or continuation belongs to root. Caller holds the lock."""
        return any(e[1] == root for e in self._jobs.values()) or any(e[3] == root for e in self._conts.values())

    def _plan(self, root):
        """Depth-first, per job: its continuations, its children, then the job. Caller holds the lock.

        Every registered job and continuation of root is planned, also when finish() removed an ancestor
        or owner: first continuations whose owner ended, then each orphaned subtree, then the root's own
        tree, then what only a reused-id cycle holds; the root job itself is stopped last."""
        none = (None, None)
        kids, conts, leftover = {}, {}, []
        for i, (job, r, _) in self._jobs.items():
            if r == root and job.parent is not None:
                kids.setdefault(job.parent, []).append(i)
        for i, (owner, _, _, r) in self._conts.items():
            if r == root and self._jobs.get(owner, none)[1] == root:
                conts.setdefault(owner, []).append(i)
            elif r == root:  # its owner ended (finish) before the stop
                leftover.append(i)
        mine = [i for i, e in self._jobs.items() if e[1] == root]
        tops = [i for i in mine if self._jobs[i][0].parent is not None and self._jobs.get(self._jobs[i][0].parent, none)[1] != root]
        top_root = root if self._jobs.get(root, none)[1] == root and self._jobs[root][0].parent is None else None
        plan, seen = [], set()
        for i in leftover:
            self._plan_cont(i, plan)
        for start in tops + mine:
            stack = [(start, "visit")]
            while stack:  # iterative: a 10 000 deep chain must not hit the recursion limit
                item_id, tag = stack.pop()
                if tag == "visit":
                    if item_id in seen:  # reached already, or a parent cycle made by a reused id
                        continue
                    seen.add(item_id)
                    stack.append((item_id, "job"))
                    stack.extend((k, "visit") for k in reversed(kids.get(item_id, ())))
                    stack.extend((c, "cont") for c in reversed(conts.get(item_id, ())))
                elif tag == "cont":
                    self._plan_cont(item_id, plan)
                elif item_id != top_root:
                    self._plan_job(item_id, plan)
        if top_root is not None:
            self._plan_job(top_root, plan)  # after every descendant, also an orphaned one
        return plan

    def _plan_cont(self, item_id, plan):
        entry = self._conts[item_id]
        if entry[2] != "stopped":
            plan.append((item_id, entry, entry[1], (), None))

    def _plan_job(self, item_id, plan):
        entry = self._jobs[item_id]
        job = entry[0]
        if entry[2] == "stopped":
            return
        fn = self._stoppers.get(job.kind) if job.stoppable else None
        reason = "no_stopper" if job.stoppable else "not_stoppable"
        plan.append((item_id, entry, fn, (job,), reason))

    def _call(self, fn, args):
        """(state, reason) of one stopper run in its own thread; abandoned after the limit."""
        box = []
        done = threading.Event()

        def run():
            try:
                box.append(fn(*args))
            except Exception:
                box.append(_RAISED)
            finally:
                done.set()

        threading.Thread(target=run, name="job-stop", daemon=True).start()
        began = self._clock()
        while not done.wait(_POLL):
            if not 0 <= self._clock() - began < self._limit:  # nan or a clock running backwards times out too
                return "stop_failed", "timeout"
        return _answer(box[0] if box else _RAISED)


_RAISED = object()


def _answer(value):
    if value is _RAISED:
        return "stop_failed", "stopper_error"
    if isinstance(value, (Refused, jr.Refused)):
        return "stop_failed", "refused"
    if type(value) is str and value == CONFIRMED:
        return "stopped", None
    if type(value) is str and value == PENDING:
        return "stopping", None
    return "stop_failed", "unknown_answer"  # unknown is never shown as stopped
