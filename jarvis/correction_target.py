"""Which running work run a text belongs to (AC3TARGET1): attach, ask, or a normal turn.

Only a text that starts with one of PREFIXES can be a correction. With one running
work run it attaches, with several JARVIS asks which one, with none it stays a
normal turn. A run whose stop failed still runs, so it counts. Any other text is a normal turn whatever is running.

A correction is data for the next task. It approves nothing and widens nothing.
Nothing is stored or sent here. No public function raises: a failure is Refused(reason).
"""

import unicodedata
from dataclasses import dataclass
from enum import Enum

from jarvis import job_registry as jr
from jarvis import work_inbox

PREFIXES = ("düzelt", "çalışan işe")  # each followed directly by ":"
Refused = jr.Refused


class Action(Enum):
    NORMAL = "normal"
    ATTACH = "attach"
    ASK = "ask"


@dataclass(frozen=True)
class Decision:
    action: Action
    text: str  # NORMAL: the text as given; otherwise the correction without its prefix
    jobs: tuple[jr.Job, ...] = ()  # ATTACH: the one target; ASK: the candidates, oldest first


def _fold(text):
    """Turkish-aware lower case: İ -> i and I -> ı before lowering; a letter typed as base + accent counts too."""
    return unicodedata.normalize("NFC", text).replace("İ", "i").replace("I", "ı").lower()


def decide(text, jobs):
    """The Decision for text over the job records of job_sources.Sources.jobs(), or Refused.

    An invalid record refuses a correction: skipping it could hide a second running
    job and turn a question into a guess."""
    if type(text) is not str:
        return Refused("bad text")
    head, colon, body = text.partition(":")
    if not colon or _fold(head) not in PREFIXES:
        return Decision(Action.NORMAL, text)
    view = jr.build_view(jobs)
    if isinstance(view, Refused):
        return view
    # view.running also holds jobs that are being stopped: those take no correction
    targets = tuple(j for j in view.running if j.kind == "work_run" and j.state in ("running", "stop_failed"))
    if not targets:
        return Decision(Action.NORMAL, text)
    body = body.strip()
    if not work_inbox._text_ok(body):  # what the inbox would refuse is refused before any question
        return Refused("bad correction")
    return Decision(Action.ATTACH if len(targets) == 1 else Action.ASK, body, targets)
