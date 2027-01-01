"""VOICECMD2: a pure voice-command dispatcher; decide(route, view) -> one typed action or None.

No I/O, no app or service import. VOICECMD3 wires it into the window's typed/spoken text path (D1 conveyor, D2 confirm).

route: a router_tr.Route (lane, intent, confidence, reason). Only lane "L0" is read; any other lane,
an unknown intent and close_window give None, so the text goes to chat. start and correct only ask here (VOICEWIRE1):
the caller shows what it understood and acts only after a confirm. The warm intents (warm_on, warm_off, warm_hold:N)
come only from router_tr's closed list, which stands in its docstring.

view: a plain read-only mapping, read and never changed:
    {"jobs": ((job_id: str, title: str, state: str, stoppable: bool), ...),  # registry state name, Job.stoppable
     "skipped": int,                                        # jobs the caller left out of "jobs"; only 0 is a full list
     "topic": str | None}                                   # a new-topic title the caller formed, or absent
A view that is not a dict or a mappingproxy gives None. A jobs value that is not a list/tuple is no jobs. A malformed row
(a str subclass included) is never a target and never counted. A malformed row, or a "skipped" that is missing, no whole
number or not 0, makes the list incomplete: status then says so, cancel ASKs. Cancel also ASKs when an id repeats.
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


@dataclass(frozen=True)
class Warm:
    action: str  # "on" | "off" | "hold"
    minutes: int = 0  # only of a hold: how long he said he is away


CONTROL = ConveyorControl  # D1 target (map recommendation: conveyor); VOICECMD3 swaps this one name
ASK_CANCEL = Ask("Hangi işi durdurayım? Durdurulabilir tek bir iş bulamadım.")
ASK_TOPIC = Ask("Yeni konunun adı ne olsun?")
ASK_CHANGE = Ask("Hangi konuya geçeyim? Listedeki bir konunun adını yaz.")
ASK_START = Ask("Yeni iş ne olsun? Tek mesajda yaz.")
ASK_CORRECT = Ask("Düzeltme ne olsun? Tek mesajda yaz.")
_MAPPINGS = (dict, type(type.__dict__))  # dict and mappingproxy: no import beyond dataclasses (allow-list)
_TARGET_STATES = frozenset({"running"})  # stop_failed and unknown_outcome are never targets, never retried
# The open states, in the order they are said; ended work is never spoken: the pane cuts it, so no count of it is sure.
_STATE_TEXT = {"running": "sürüyor", "queued": "sırada", "scheduled": "zamanlanmış", "stopping": "durduruluyor"}


def _jobs(view):
    jobs = view.get("jobs")
    return jobs if type(jobs) in (list, tuple) else ()  # CDX F2/F4: never iterate a dict, a bool or an int


def _ok(r):
    return type(r) is tuple and len(r) == 4 and all(type(x) is str for x in r[:3]) and type(r[3]) is bool


def _rows(view):
    return [r for r in _jobs(view) if _ok(r)]


def _partial(view):
    skipped = view.get("skipped")
    return type(skipped) is not int or skipped != 0 or len(_rows(view)) != len(_jobs(view))


def _cancel(view):
    rows = _rows(view)
    ids = [r[0] for r in rows]
    if _partial(view) or len(set(ids)) != len(ids):
        return ASK_CANCEL  # CDX F1 / RB F1: a job not shown or a repeated id -> never guess "the other one"
    targets = [r[0] for r in rows if r[2] in _TARGET_STATES and r[3] is True]
    return Confirm(StopJob(targets[0])) if len(targets) == 1 else ASK_CANCEL  # D2: always confirm first


def _status(view):
    states, least = [r[2] for r in _rows(view)], _partial(view)
    counts = [(states.count(state), label) for state, label in _STATE_TEXT.items() if state in states]
    if not counts:
        return StatusText("Süren iş görünmüyor, ama liste eksik." if least else "Süren iş yok.")
    (first, label), *rest = counts
    said = ", ".join([f"{first} iş {label}", *(f"{n} {text}" for n, text in rest)])
    return StatusText(f"{'en az ' if least else ''}{said}.")


def _topic(view, ask=ASK_TOPIC):
    title = view.get("topic")
    return TopicOpen(title.strip()) if type(title) is str and title.strip() else ask


_DISPATCH = {
    "cancel": _cancel,
    "pause": lambda view: CONTROL("pause"),
    "resume": lambda view: Confirm(CONTROL("resume")),  # never acts without a confirm
    "status": _status,
    "new_topic": _topic,
    "change_topic": lambda view: _topic(view, ASK_CHANGE),  # its own question: only a listed topic answers it
    "start": lambda view: ASK_START,
    "correct": lambda view: ASK_CORRECT,
    "day_summary": lambda view: DaySummary(),
    "warm_on": lambda view: Warm("on"),  # E1WIRE2: only his own word opens the session
    "warm_off": lambda view: Warm("off"),
}
_HOLD = "warm_hold:"  # E1WIRE2: router_tr puts the minutes behind it


def _held(intent):
    minutes = intent[len(_HOLD):]
    if not (1 <= len(minutes) <= 3 and minutes.isascii() and minutes.isdigit()) or minutes[0] == "0":
        return None
    return Warm("hold", int(minutes))


def decide(route, view):
    """One typed action for an L0 intent this module knows, else None (chat as today)."""
    if getattr(route, "lane", None) != "L0":
        return None
    if not isinstance(view, _MAPPINGS):
        return None  # CDX RB F3
    intent = getattr(route, "intent", None)
    if type(intent) is str and intent.startswith(_HOLD):
        return _held(intent)
    fn = _DISPATCH.get(intent) if type(intent) is str else None
    return None if fn is None else fn(view)
