"""VOICECMD2: a pure voice-command dispatcher; decide(route, view) -> one typed action or None.

No I/O, no app or service import, nothing wired (VOICECMD3 wires it after D1/D2).

route: a router_tr.Route (lane, intent, confidence, reason). Only lane "L0" is read; any other lane,
an unknown intent and close_window give None, so the text goes to chat as today.

view: a plain read-only mapping, read and never changed:
    {"jobs": ((job_id: str, title: str, state: str, stoppable: bool), ...),  # registry state name, Job.stoppable
     "topic": str | None}                                   # a new-topic title the caller formed, or absent
A malformed row is skipped; it is never a target and never counted.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class StopJob:
    job_id: str


@dataclass(frozen=True)
class ConveyorControl:
    action: str  # "pause" | "resume"


@dataclass(frozen=True)
class Confirm:
    action: object  # run only after the operator says yes


@dataclass(frozen=True)
class Ask:
    text: str  # a fixed line; never names a job or a topic


@dataclass(frozen=True)
class StatusText:
    text: str


@dataclass(frozen=True)
class TopicOpen:
    title: str


@dataclass(frozen=True)
class DaySummary:
    pass  # marker: the text comes from day_summary.summarize, not here


CONTROL = ConveyorControl  # D1 target (map recommendation: conveyor); VOICECMD3 swaps this one name
ASK_CANCEL = Ask("Hangi işi durdurayım? Durdurulabilir tek bir iş bulamadım.")
ASK_TOPIC = Ask("Yeni konunun adı ne olsun?")
_TARGET_STATES = frozenset({"running"})  # stop_failed and unknown_outcome are never targets, never retried
_STATE_TEXT = {"running": "sürüyor", "scheduled": "zamanlanmış", "stopping": "durduruluyor",
               "stopped": "durduruldu", "stop_failed": "durdurulamadı", "done": "bitti",
               "failed": "başarısız", "unknown_outcome": "sonucu bilinmiyor"}


def _rows(view):
    jobs = view.get("jobs") if hasattr(view, "get") else None
    return [r for r in (jobs or ()) if type(r) is tuple and len(r) == 4
            and all(type(x) is str for x in r[:3]) and type(r[3]) is bool]


def _cancel(view):
    targets = [r[0] for r in _rows(view) if r[2] in _TARGET_STATES and r[3] is True]
    return StopJob(targets[0]) if len(targets) == 1 else ASK_CANCEL


def _status(view):
    rows = _rows(view)
    if not rows:
        return StatusText("Kayıtlı iş yok.")
    counts = {}
    for r in rows:
        label = _STATE_TEXT.get(r[2], "durumu bilinmiyor")
        counts[label] = counts.get(label, 0) + 1
    return StatusText(f"{len(rows)} iş: " + ", ".join(f"{n} {label}" for label, n in counts.items()) + ".")


def _topic(view):
    title = view.get("topic") if hasattr(view, "get") else None
    return TopicOpen(title.strip()) if type(title) is str and title.strip() else ASK_TOPIC


_DISPATCH = {
    "cancel": _cancel,
    "pause": lambda view: CONTROL("pause"),
    "resume": lambda view: Confirm(CONTROL("resume")),  # never acts without a confirm
    "status": _status,
    "new_topic": _topic,
    "day_summary": lambda view: DaySummary(),
}


def decide(route, view):
    """One typed action for an L0 intent this module knows, else None (chat as today)."""
    if getattr(route, "lane", None) != "L0":
        return None
    intent = getattr(route, "intent", None)
    fn = _DISPATCH.get(intent) if type(intent) is str else None
    return None if fn is None else fn(view)
