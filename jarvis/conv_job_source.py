"""Conveyor slices as jobs on the face host (JOBSRCCONV1R).

Wraps the host's job_sources.Sources: jobs() adds the conveyor board's slices
(conv_jobs) with times in milliseconds like every other source. Conveyor jobs
are not stoppable (the conveyor answers stop_slice "not_supported"): no
stopper, no request; stop("conv:<slice>") answers stop_failed("not_stoppable").
The board is read on every jobs() call, which the service's worker makes on
each step, so an idle host shows a changed board within one wake. A slice that
leaves the board leaves the list. A board that is missing, too large or
malformed gives no conveyor jobs. Never raises.
"""

import threading

from jarvis import conv_jobs, job_registry, job_sources, job_stop

PREFIX = "conv:"


def _ms(job):
    """job with started/ended in ms (ended clamped to >= started), or None when make_job refuses."""
    started = job.started * 1000
    ended = None if job.ended is None else max(job.ended * 1000, started)
    made = job_registry.make_job(job.id, job.kind, job.title, job.state, None, False, started, ended)
    return made if type(made) is job_registry.Job else None


class ConvSources(job_sources.Sources):
    """The host's Sources plus the conveyor board's slices; built only by attach()."""

    def _conv_jobs(self):
        try:
            with open(self._conv_board, "rb") as handle:
                raw = handle.read(conv_jobs.BOARD_CAP + 1)
        except (OSError, ValueError, TypeError):
            return []
        with self._conv_lock:
            if self._conv_cache is not None and self._conv_cache[0] == raw:  # same bytes: same jobs
                return list(self._conv_cache[1])
            made = conv_jobs.jobs_from_board(raw)
            jobs = [] if type(made) is not conv_jobs.ConvJobs else [j for j in map(_ms, made.jobs) if j is not None]
            self._conv_cache = (raw, tuple(jobs))
            return jobs

    def jobs(self):
        base = super().jobs()
        try:
            return list(base) + self._conv_jobs()
        except Exception:
            return list(base)

    def stop(self, job_id):
        if type(job_id) is str and job_id.startswith(PREFIX):  # never a request: the conveyor cannot stop a slice
            outcome = job_stop.Outcome(job_id, "stop_failed", "not_stoppable")
            return job_stop.StopResult(job_id, "stop_failed", "not_stoppable", (outcome,))
        return super().stop(job_id)


def attach(inner, board_path):
    """ConvSources sharing inner's state, or inner unchanged when it is not a Sources. Never raises."""
    try:
        if not isinstance(inner, job_sources.Sources):
            return inner
        outer = object.__new__(ConvSources)
        outer.__dict__.update(vars(inner))  # same lock, engine and job dict: one Sources, two names
        outer._conv_lock, outer._conv_board, outer._conv_cache = threading.Lock(), board_path, None
        return outer
    except Exception:
        return inner
