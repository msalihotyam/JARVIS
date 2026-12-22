"""VOICEJOB1: pure records for spoken "start" and "correct". Nothing is wired (VOICEWIRE1 does that).

start(text) and correct(job, text) only describe what the operator asked for: nothing is run,
stopped, approved or written. job is one job_registry.Job, or a tuple of candidate Jobs.
No public function raises.
"""

from dataclasses import dataclass

from jarvis import job_registry as jr
from jarvis import talk_remaining as tr

MAX_TEXT = tr.LIMITS["work"][1]  # the Kalanlar work cell; a longer text is refused, never cut


@dataclass(frozen=True)
class Refused:
    reason: str


@dataclass(frozen=True)
class Ask:
    text: str  # a fixed line; never names a job


@dataclass(frozen=True)
class Proposal:
    text: str
    job_id: str | None  # the job being corrected; None for a new start


ASK_WHICH = Ask("Hangi işi düzelteyim? Birden fazla iş sürüyor.")


def _text(value):
    if type(value) is not str:
        return Refused("bad text")
    value = tr.clean(value)
    if not value:
        return Refused("empty text")
    if len(value) > MAX_TEXT:
        return Refused("text too long")
    if tr._SURROGATE.search(value):
        return Refused("bad text")
    return value


def start(text):
    """A Proposal for new work, or Refused."""
    text = _text(text)
    return text if type(text) is Refused else Proposal(text, None)


def correct(job, text):
    """A Proposal linked to the one running, stoppable job; Ask if there are several; else Refused."""
    text = _text(text)
    if type(text) is Refused:
        return text
    jobs = job if type(job) is tuple else (job,)
    # one malformed candidate refuses the call: skipping it could turn "which one?" into a wrong target
    if any(jr._job_refusal(j) for j in jobs):
        return Refused("bad job")
    targets = [j.id for j in jobs if j.state == "running" and j.stoppable]
    if not targets:
        return Refused("no running job")
    return ASK_WHICH if len(targets) > 1 else Proposal(text, targets[0])
