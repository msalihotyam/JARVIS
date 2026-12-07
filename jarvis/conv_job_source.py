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

import os
import threading
from pathlib import Path
from stat import S_ISREG

from jarvis import conv_jobs, job_registry, job_sources, job_stop
from jarvis.face import board

PREFIX = "conv:"
RUNNING_LIMIT = 16  # the producer's MAX_LANES: more running rows would crowd host jobs out of the 200-row pane


def _read(path):
    """The board bytes, or None for a link / reparse point / non-regular / hardlinked / oversize file (face board reader's checks)."""
    target = board._inside_pano(path, Path(path).parent)
    if target is board.UNKNOWN:
        return None
    info = target.stat()
    if not S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > conv_jobs.BOARD_CAP:
        return None
    with target.open("rb") as stream:
        return stream.read(conv_jobs.BOARD_CAP + 1)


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
            raw = _read(self._conv_board)
        except (OSError, ValueError, TypeError):
            return []
        if raw is None:
            return []
        with self._conv_lock:
            if self._conv_cache is not None and self._conv_cache[0] == raw:  # same bytes: same jobs
                return list(self._conv_cache[1])
            made = conv_jobs.jobs_from_board(raw)
            jobs = [] if type(made) is not conv_jobs.ConvJobs else [j for j in map(_ms, made.jobs) if j is not None]
            running = [j for j in jobs if j.state == "running"][:RUNNING_LIMIT]  # board order, as the producer cuts
            jobs = running + [j for j in jobs if j.state != "running"]
            self._conv_cache = (raw, tuple(jobs))
            return jobs

    def jobs(self):
        base = list(super().jobs())
        try:
            room = max(job_registry.JOB_CAP - len(base), 0)  # host jobs first: the view never refuses for conveyor rows
            return base + self._conv_jobs()[:room]
        except Exception:
            return base

    def stop(self, job_id):
        if type(job_id) is str and job_id.startswith(PREFIX):  # never a request: the conveyor cannot stop a slice
            outcome = job_stop.Outcome(job_id, "stop_failed", "not_stoppable")
            return job_stop.StopResult(job_id, "stop_failed", "not_stoppable", (outcome,))
        return super().stop(job_id)


def attach(inner, board_path):
    """ConvSources sharing inner's state, or inner unchanged when it is not a Sources. Never raises."""
    try:
        if not isinstance(inner, job_sources.Sources) or not isinstance(board_path, (str, os.PathLike)):
            return inner  # an int would be opened as a file descriptor
        outer = object.__new__(ConvSources)
        outer.__dict__.update(vars(inner))  # same lock, engine and job dict: one Sources, two names
        outer._conv_lock, outer._conv_board, outer._conv_cache = threading.Lock(), board_path, None
        return outer
    except Exception:
        return inner
