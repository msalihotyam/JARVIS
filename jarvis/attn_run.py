"""One pass of the attention ladder: facts -> events -> ledger -> plan -> outputs (E3RUN1).

``tick`` joins attn_events, attn_ledger, attn_focus, attn_plan, attn_tiers and
attn_tg. It has no clock, no timer and no default path: the caller gives the
time, the ledger file, the facts and the outputs. Mode "shadow" is the default:
every step is recorded and no output is called. Only "live" calls them; any other word
is "shadow". Every time of
the ladder is a constant of attn_plan. A step is claimed in the ledger before
its output is called, so no step happens twice, also after a restart.

One pass at a time: a second one on the same ledger does nothing and says "busy".
The first pass that tells an important alert writes its route down; the alert is
finished when each step of that route is recorded or given up. It counts on the day
of its first recorded step only, also when that claim was given back later; a route
without a recorded step competes for the places of the day of each pass. A step
that surely did not happen is given up after TRIES, and one whose output is not
configured at once, so nothing is sent hours later when that output comes back.
An open important alert is closed as over, which is not seen, when today's facts
surely say that it no longer holds; a fact that is missing or unreadable closes
nothing. If the ledger refuses the close, the alert gets no step in that pass.
A step that was given up holds no place, and a text that is refused for Telegram
takes none; one that was claimed before keeps its place, so it can still be sent
when the refusal ends. An open alert that nothing but such steps is left for is
named in the problems of every pass until it is seen.
A claim that could not be given back is kept in memory and given back first thing
in the next pass; after a restart it stands, so the step is not done.

The ledger of the silent trial says "told" for alerts nobody heard: a mode that
sends must start with another ledger file. So its first pass meets every old alert
that is still open. ``Outputs.at_once`` bounds that (the service gives AT_ONCE): when
more alerts than this would begin on the phone in one live pass, only the newest urgent
one is sent, and nothing if none is urgent; the others are recorded as a line in the
summary before anything is sent, and never go to the phone one by one (``held_back``).
The limit of the day and the wait before a retry hold as in any other pass.

Call again at ``Result.wake_at``, when a fact is new, when an alert was seen and
when attn_focus.read_focus answers another state than ``Result.focus``.
"""
from __future__ import annotations

import contextlib
import json
import math
import os
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any, cast

from jarvis import attn_events, attn_focus, attn_ledger, attn_plan, attn_tg, attn_tiers

MODES: tuple[str, ...] = ("shadow", "live")
OLD_S = 86400  # an info event older than this is not raised: the first pass would tell every old job
RETRY_S = attn_plan.TELEGRAM_EVERY_S  # a step that surely did not happen is tried again after this
TRIES = 3  # a step that surely did not happen this often is given up
AT_ONCE = 3  # for Outputs.at_once: so many alerts may begin on the phone in one pass; of more, one urgent one
_NOT_DORA = ("quota_warning", "quota_limit")  # about the subscription, never about a Dora job
_RUN_KINDS = ("run_blocked", "run_decision")
GROUPS_CAP = 1_000_000  # bytes of attention_groups.json; a larger file is not read and not written
_ROUTE = ("ring", "toast", "telegram")  # what one important alert gets at the PC
_TAKEN = ("already_raised", "already_claimed", "already_seen", "already_over", "already_replaced",
          "already_planned", "already_given_up")
_Pending = list[tuple[str, str, int, int]]  # (alert id, step, n, when it was claimed)
_PENDING: dict[str, _Pending] = {}  # by ledger: claims to give back that the ledger refused to take back
_GROUPS_CUT: dict[str, bool] = {}  # by file of groups that was cut to GROUPS_CAP: was that named
_GROUPS_KEPT: dict[str, dict[str, list[str]] | None] = {}  # by file load_groups could not read: its rows, None = not read yet
_GROUPS_LOST: dict[str, bool] = {}  # by file of groups that load_groups could not read: was that named

REASONS = {
    "bad_time": "time must be integer epoch seconds",
    "bad_facts": "facts must be Facts",
    "bad_outputs": "outputs must be Outputs",
    "busy": "another pass is running, nothing was done",
    "ledger": "the attention ledger could not be read, no step was done",
    "plan": "the steps could not be planned",
    "internal": "the pass stopped, steps may have happened",
}


@dataclass(frozen=True)
class Facts:
    """What the caller read just now. A part it could not read is None and is reported."""
    jobs: object  # list of job_registry.Job
    runs: object  # list of work_ledger.WorkRun
    waiting: object  # ids of the ACCEPTING runs with an example only Salih can check
    usage_pct: object  # the board.Board fields of these names
    reset_at: object
    stale: object


@dataclass(frozen=True)
class Notice:
    """What ring, toast and summary get; the text is a fixed sentence of attn_tiers."""
    alert_id: str
    tier: str
    text: str
    sound: bool


@dataclass(frozen=True)
class Outputs:
    """ring, toast and summary take a Notice: True = it happened, False = it surely did not."""
    ring: object
    toast: object
    summary: object
    chat_id: object  # these three as in attn_tg.send_alert
    redact: object
    send: object
    at_once: int | None = None  # see _bounded; None = no bound


@dataclass(frozen=True)
class Done:
    alert_id: str
    channel: str
    sound: bool
    state: str  # shadow, sent, not_sent (surely, tried again up to TRIES) or unknown (not tried again)


@dataclass(frozen=True)
class Result:
    mode: str
    focus: str
    raised: tuple[str, ...]  # alert ids that are new in the ledger
    steps: tuple[Done, ...]
    wake_at: int | None
    problems: tuple[str, ...]  # "<part>:<fixed code>"; the caller must show them


@dataclass(frozen=True)
class Refusal:
    reason: str
    detail: str = ""  # reason code of the module that refused, never input

    @property
    def message(self) -> str:
        return REASONS.get(self.reason, REASONS["internal"])


class _Refuse(Exception):
    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(reason)
        self.reason, self.detail = reason, detail


def _record(write: Any, path: object, clock: attn_ledger.Clock, key: str, *rest: object, at: object = None) -> object:
    """The one way a pass writes into the ledger: dated by the Clock of the pass.
    A raise has the event's own time (at), and the Clock holds it in order."""
    return write(path, key, *rest, clock.now if at is None else at, clock=clock)


class _Claims:
    """The one claim store: of an event when ``step`` is empty, else of one step of an alert."""

    def __init__(self, path: object, clock: attn_ledger.Clock, tier: str = "", step: str = "", n: int = 0,
                 pending: _Pending | None = None, at: int = 0) -> None:
        self._path, self._clock, self._tier, self._step, self._n = path, clock, tier, step, n
        self._at = at  # when the event began, or when the step was claimed
        self._pending = pending
        self.reason = ""  # why the last claim or release was refused

    def claim(self, key: str) -> bool:
        if self._step:
            got = _record(attn_ledger.claim_step, self._path, self._clock, key, self._step, self._n)
        else:
            got = _record(attn_ledger.raise_alert, self._path, self._clock, key, self._tier, at=self._at)
        if self._ok(got):
            self._at = self._clock.at
            return True
        if self.reason in _TAKEN:
            return False
        raise RuntimeError("claim_failed")  # it may be recorded: nobody may act on it

    def release(self, key: str) -> bool:
        if not self._step:
            return False
        if self._ok(_record(attn_ledger.release_step, self._path, self._clock, key, self._step, self._n, self._at)):
            return True
        if self._pending is not None and self.reason != "not_claimed":
            self._pending.append((key, self._step, self._n, self._at))
        return False

    def _ok(self, got: object) -> bool:
        self.reason = "" if got is True else str(getattr(got, "reason", "unknown"))
        return got is True


def tick(ledger_path: object, now: object, facts: object, focus_calls: object, outputs: object,
         dora: object, mode: object = "shadow") -> Result | Refusal:
    """Raise what is new, then do every step that is due at ``now``; a callable is asked for it under the lock.

    ``dora(alert_id)`` answers False only when the alert is surely not about
    Dora; anything else counts as Dora. A mode that is not in MODES is shadow.
    """
    try:
        return _tick(ledger_path, now, facts, focus_calls, outputs, dora,
                     mode if type(mode) is str and mode in MODES else "shadow")
    except _Refuse as stop:
        return Refusal(stop.reason, stop.detail)
    except Exception:  # hostile objects included
        return Refusal("internal")


def _tick(path: object, now: object, facts: object, focus_calls: object, outputs: object,
          dora: object, mode: str) -> Result:
    if type(facts) is not Facts:
        raise _Refuse("bad_facts")
    if type(outputs) is not Outputs:
        raise _Refuse("bad_outputs")
    with attn_ledger.pass_lock(path) as held:
        if isinstance(held, attn_ledger.Refused):
            raise _Refuse("busy") if held.reason == "busy" else _Refuse("ledger", held.reason)
        now = cast(Any, now)() if callable(now) else now
        if type(now) is not int or not 0 < now <= attn_plan.MAX_TIME:
            raise _Refuse("bad_time")
        return _pass(path, now, facts, focus_calls, outputs, dora, mode, _PENDING.setdefault(held, []))


def _pass(path: object, now: int, facts: Facts, focus_calls: object, outputs: Outputs,
          dora: object, mode: str, pending: _Pending) -> Result:
    problems: list[str] = []
    waits: list[int] = []
    began = attn_ledger.last_at(path)
    if isinstance(began, attn_ledger.Refused):
        raise _Refuse("ledger", began.reason)
    clock = attn_ledger.Clock(now, began)
    settled = _settle(path, clock, pending, problems, waits)
    known = _load(path)
    over = _close(path, clock, facts, known, problems, waits)
    raised = _raise(path, clock, _events(facts, now, known, problems, waits), problems, waits)
    alerts = _load(path)
    problems += [f"{step}:given_up" for key, step in settled if key in alerts and _given_up(alerts[key], step)]
    del pending[:len(settled)]  # only now: a pass that stopped before this line names them the next time
    seen_as = attn_focus.read_focus(cast(Any, focus_calls))  # never raises
    focus = seen_as.state
    if focus == attn_plan.UNKNOWN:
        problems.append(f"focus:{seen_as.reason}")
    words, rows = _rows({key: alert for key, alert in alerts.items() if key not in over}, clock, dora, outputs,
                        problems)
    plan = attn_plan.plan(rows, focus, now, _told_today(alerts, now))
    if isinstance(plan, attn_plan.Refusal):
        raise _Refuse("plan", plan.reason)
    problems += [f"plan:{row.reason}" for row in plan.refused]
    if plan.wake_at is not None:
        waits.append(plan.wake_at)
    steps = plan.steps
    if mode == "live" and outputs.at_once is not None:
        steps = _bounded(steps, alerts, words, now, outputs, outputs.at_once)

    done: list[Done] = []
    routed: dict[str, bool] = {}  # important alerts that begin in this pass: is the route on disk
    for step in steps:
        alert, channel = alerts[step.alert_id], step.channel
        if alert.tier == "B" and not _route(alert):
            if alert.key not in routed:
                routed[alert.key] = _write_route(path, clock, alert.key, steps, problems, waits)
            if not routed[alert.key]:
                continue
        if _given_up(alert, channel):
            if not (alert.steps and _absent(channel, outputs)):  # else it was named when it was given up
                problems.append(f"{channel}:given_up")
            continue
        if _absent(channel, outputs):  # not configured: not tried later either
            code = _give_up(path, clock, alert.key, channel)
            problems.append(f"{channel}:{code or 'no_output'}")
            if code:
                waits.append(now + attn_plan.RECHECK_S)
            continue
        again = _again(alert, channel)
        if again > now:
            waits.append(math.ceil(again))  # the ledger can know parts of a second; rounded down this is too early
            continue
        n = 1 + max((count for name, count in alert.steps if name == channel), default=0)
        if step.sound:  # a meeting may have begun since the plan was made
            fresh = attn_focus.read_focus(cast(Any, focus_calls))
            if fresh.state == attn_plan.UNKNOWN:
                problems.append(f"focus:{fresh.reason}")
            step = replace(step, sound=attn_plan.sound(alert.tier, channel, fresh.state, now))
        store = _Claims(path, clock, step=channel, n=n, pending=pending)
        state, code = _do(step, words[step.alert_id], store, outputs, mode)
        if code:
            problems.append(f"{channel}:{code}")
        if state:
            done.append(Done(step.alert_id, channel, step.sound, state))
        if code:  # with not_sent: the claim could not be given back yet
            waits.append(now + attn_plan.RECHECK_S)
        elif state == "not_sent" and _tries(alert, channel) + 1 >= TRIES:
            problems.append(f"{channel}:given_up")
        elif state == "not_sent":
            waits.append(now + RETRY_S)
    for word, files in (("too_large", _GROUPS_CUT), ("not_read", _GROUPS_LOST)):
        for file in [file for file, named in files.items() if not named]:
            files[file] = True
            problems.append(f"groups:{word}")
    return Result(mode, focus, raised, tuple(done), min(waits, default=None), tuple(dict.fromkeys(problems)))


def _bounded(steps: tuple[attn_plan.Step, ...], alerts: dict[str, Any], words: dict[str, attn_tg.Alert], now: int,
             outputs: Outputs, at_once: int) -> tuple[attn_plan.Step, ...]:
    """The steps of a live pass with at most at_once alerts that begin on the phone.

    It only takes steps away from the plan, so the limit of the day holds. Counted are the alerts whose first message
    can go out in this pass: not one that is on the phone already, that waits for its retry or whose text cannot go.
    Of more than at_once the newest urgent one keeps its steps. Each other one gets a line in the summary, first of all:
    a pass that stops halfway leaves fewer to send, not more. An urgent one keeps its ring and toast at the PC.
    """
    quiet = {key for key, alert in alerts.items() if alert.tier == "A" and held_back(alert)}
    steps = tuple(step for step in steps if not (step.alert_id in quiet and step.channel == "telegram"))
    begin = [step.alert_id for step in steps if step.channel == "telegram" and _begins(alerts[step.alert_id], now)
             and not _text_refused(words[step.alert_id], outputs)]
    if len(begin) <= at_once or _absent("telegram", outputs):
        return steps
    newest = [key for key in begin if alerts[key].tier == "A"][-1:]
    # with the important ones that found no place of the day: their line comes first too
    late = [key for key in begin if key not in newest] + [step.alert_id for step in steps if step.channel == "summary"
                                                          and alerts[step.alert_id].tier == "B"]
    return (*(attn_plan.Step(key, "summary", False) for key in late),
            *(step for step in steps if step.alert_id not in late
              or alerts[step.alert_id].tier == "A" and step.channel != "telegram"))


def _begins(alert: Any, now: int) -> bool:
    """The first message of this alert to the phone may be sent now."""
    return (all(name != "telegram" for name, _ in alert.steps) and not _given_up(alert, "telegram")
            and _again(alert, "telegram") <= now)


def _again(alert: Any, channel: str) -> float:
    """From when a step that surely did not happen may be tried again."""
    return max((at for name, _, at in alert.released if name == channel), default=-RETRY_S) + RETRY_S


def held_back(alert: Any) -> bool:
    """This alert of the ledger has its line in the summary in place of a message on the phone."""
    return alert.tier != "C" and "summary" in _tried(alert)


def _load(path: object) -> dict[str, Any]:
    got = attn_ledger.load(path)
    if isinstance(got, attn_ledger.Refused):
        raise _Refuse("ledger", got.reason)
    return got


def _settle(path: object, clock: attn_ledger.Clock, pending: _Pending, problems: list[str],
            waits: list[int]) -> list[tuple[str, str]]:
    """Give back the claims an earlier pass could not; the (alert id, step) of those that are settled."""
    settled: list[tuple[str, str]] = []
    for key, step, n, claimed_at in pending:
        got = _record(attn_ledger.release_step, path, clock, key, step, n, claimed_at)
        reason = "" if got is True else str(getattr(got, "reason", "unknown"))
        if reason and reason != "not_claimed":  # about the file, so the others would be refused too
            problems.append(f"{step}:{reason}")
            waits.append(int(clock.now) + attn_plan.RECHECK_S)
            break
        settled.append((key, step))
    return settled


def _write_route(path: object, clock: attn_ledger.Clock, key: str, steps: tuple[attn_plan.Step, ...],
                 problems: list[str], waits: list[int]) -> bool:
    got = _record(attn_ledger.plan_route, path, clock, key,
                  tuple(step.channel for step in steps if step.alert_id == key))
    if got is True:
        return True
    reason = str(getattr(got, "reason", "unknown"))
    if reason not in _TAKEN:
        problems.append(f"route:{reason}")
        waits.append(int(clock.now) + attn_plan.RECHECK_S)
    return False


def _close(path: object, clock: attn_ledger.Clock, facts: Facts, known: dict[str, Any], problems: list[str],
           waits: list[int]) -> set[str]:
    """Close each open important alert whose fact surely no longer holds. It stays in the ledger as over, not as seen.

    The ids come back also when the ledger refused: such an alert is asked for again and gets no step meanwhile.
    """
    now = int(clock.now)
    alerts = [key for key, alert in known.items() if alert.state == "open" and alert.tier == "B"]
    over = _runs_over(facts, now, alerts) | _quota_over(facts, now, alerts)
    for key in alerts:
        if key not in over:
            continue
        got = _record(attn_ledger.mark_over, path, clock, key)
        reason = "" if got is True else str(getattr(got, "reason", "unknown"))
        if reason and reason not in _TAKEN:
            problems.append(f"close:{reason}")
            waits.append(now + attn_plan.RECHECK_S)
    return over


def _runs_over(facts: Facts, now: int, alerts: list[str]) -> set[str]:
    """The alerts of runs that are in the facts, readable, and in another state now."""
    alerts = [key for key in alerts if key.partition(":")[0] in _RUN_KINDS]
    if not alerts:
        return set()
    waiting = facts.waiting
    found = attn_events.run_events(facts.runs, now, cast(Any, () if waiting is None else waiting))
    if isinstance(found, attn_events.Refusal):
        return set()
    doubtful = {row.index for row in found.refused}
    readable = [(getattr(row, "run_id", None), index not in doubtful) for index, row in enumerate(cast(Any, facts.runs))]
    holds = {event.id for event in found.events}
    over = set()
    for key in alerts:
        kind, _, rest = key.partition(":")
        rows = [good for run_id, good in readable if run_id == rest.rpartition(":")[0]]
        if key in holds or not rows or not all(rows):
            continue
        if kind != "run_decision" or waiting is not None:  # else nobody knows if it still waits for acceptance
            over.add(key)
    return over


def _quota_over(facts: Facts, now: int, alerts: list[str]) -> set[str]:
    """The quota alerts whose window has ended, or that a fresh reading no longer gives."""
    mine = [key for key in alerts if key.startswith("quota_limit:")]
    ended = {key for key in mine if key.partition(":")[2].isdigit() and int(key.partition(":")[2]) <= now}
    got = attn_events.quota_event(facts.usage_pct, facts.reset_at, facts.stale, now, raised=mine)
    if isinstance(got, attn_events.Refusal):
        return ended
    return ended | {key for key in mine if got is None or got.id != key}


def _events(facts: Facts, now: int, known: dict[str, Any], problems: list[str],
            waits: list[int]) -> list[attn_events.Event]:
    """The events that are not in the ledger yet, important ones first."""
    waiting = facts.waiting
    if waiting is None:  # the other states of the runs still count
        waiting = ()
        problems.append("waiting:unknown")
    events: list[attn_events.Event] = []
    for part, found in (("jobs", attn_events.job_events(facts.jobs, now)),
                        ("runs", attn_events.run_events(facts.runs, now, cast(Any, waiting)))):
        if isinstance(found, attn_events.Refusal):
            problems.append(f"{part}:{found.reason}")
        else:
            problems += [f"{part}:{row.reason}" for row in found.refused]
            if any(row.reason == "time_ahead" for row in found.refused):  # stamped while the facts were read
                waits.append(now + attn_plan.RECHECK_S)
            events += found.events
    quota = attn_events.quota_event(facts.usage_pct, facts.reset_at, facts.stale, now, raised=list(known))
    if isinstance(quota, attn_events.Refusal):
        problems.append(f"quota:{quota.reason}")
    elif quota is not None:
        events.append(quota)
    new = [event for event in events
           if event.id not in known and (event.tier != "C" or event.at + OLD_S > now)]
    return sorted(new, key=lambda event: (event.tier, event.at, event.id))


def _raise(path: object, clock: attn_ledger.Clock, events: list[attn_events.Event], problems: list[str],
           waits: list[int]) -> tuple[str, ...]:
    """Record each event at its own time, the oldest first; the ids come back in the order of ``events``.

    The ledger dates none before its last record, which would read as a clock set back.
    """
    raised: set[str] = set()
    for event in sorted(events, key=lambda event: event.at):
        store = _Claims(path, clock, tier=event.tier, at=max(event.at, 1))  # the ledger knows no time 0
        got = attn_events.raise_once(event, store, lambda _: True)  # the record is the raise
        if isinstance(got, attn_events.Event):
            raised.add(got.id)
        elif got.reason != "already_raised":
            problems.append(f"raise:{store.reason or got.reason}")
            waits.append(int(clock.now) + attn_plan.RECHECK_S)
    return tuple(event.id for event in events if event.id in raised)


def _rows(alerts: dict[str, Any], clock: attn_ledger.Clock, dora: object, outputs: Outputs, problems: list[str],
          ) -> tuple[dict[str, attn_tg.Alert], list[attn_plan.Alert]]:
    """The open alerts with a step left, the oldest event first: their words and their rows for the plan.

    Events found by one pass can share one date in the ledger; the order in which they were raised is that of their
    own times (_raise), so it decides, not the id.

    For the plan, which refuses a time after now, a record written during the pass counts as now. A later time from
    before a clock set back stays as it is.
    """
    def time(at: float) -> int:
        return int(at) if clock.back and at > clock.at else math.ceil(min(at, clock.now))
    words: dict[str, attn_tg.Alert] = {}
    rows: list[attn_plan.Alert] = []
    left: list[Any] = []
    for alert in alerts.values():
        if alert.state == "open" and not _finished(alert):
            left.append(alert)
        elif alert.state == "open" and not alert.steps:  # each step was given up: nobody was told
            problems += [f"{step}:given_up" for step in _steps_of(alert)]
    left.sort(key=lambda alert: (alert.tier, alert.raised_at))  # stable: else in the order raised
    if len(left) > attn_plan.MAX_ALERTS:  # the plan would refuse them all, the urgent ones too
        problems.append("ledger:too_many")
    for order, alert in enumerate(left[:attn_plan.MAX_ALERTS]):
        kind = alert.key.partition(":")[0]
        about_dora = kind not in _NOT_DORA and _is_dora(dora, alert.key)
        said = attn_tiers.alert_for(kind, about_dora)
        if isinstance(said, attn_tiers.Refused) or said.tier != alert.tier:
            problems.append("ledger:unknown_kind")
            continue
        sent: dict[str, int] = {}
        for (step, _), at in alert.steps.items():
            if step in attn_plan.CHANNELS:  # the ledger also knows "voice"; the plan would refuse the alert
                sent[step] = max(time(at), sent.get(step, 0))
        route = tuple(step for step in _route(alert) if not _given_up(alert, step)) if alert.tier == "B" else ()
        words[alert.key] = attn_tg.Alert(alert.key, alert.tier, said.text, about_dora, kind)
        refused = _text_refused(words[alert.key], outputs) if alert.tier == "B" else ""
        if refused and [step for step in route if step not in sent] == ["telegram"]:  # also while it has to wait
            problems.append(f"telegram:{refused}")
        rows.append(attn_plan.Alert(alert.key, alert.tier, time(alert.raised_at), sent=sent, route=route,
                                    begun=bool(sent or _told_at(alert)), phone=not refused, order=order))
    return words, rows


def _text_refused(alert: attn_tg.Alert, outputs: Outputs) -> str:
    """Why this text cannot go to Telegram now, "" = it can. Mode "shadow" checks the text and sends nothing."""
    got = attn_tg.send_alert(alert, outputs.chat_id, outputs.redact, None, None, "shadow", sound=False)
    return got.reason if isinstance(got, attn_tg.Refusal) else ""


def _tries(alert: Any, channel: str) -> int:
    """How often this step surely did not happen since it last stood."""
    last = max((at for (name, _), at in alert.steps.items() if name == channel), default=-1)
    return sum(name == channel and at > last for name, _, at in alert.released)


def _given_up(alert: Any, channel: str) -> bool:
    return channel in alert.given_up or _tries(alert, channel) >= TRIES


def _absent(channel: str, outputs: Outputs) -> bool:
    """This output is not configured at all. A chat id or a redactor that is missing is a refusal that may end."""
    return not callable({"ring": outputs.ring, "toast": outputs.toast, "summary": outputs.summary,
                         "telegram": outputs.send}.get(channel))


def _give_up(path: object, clock: attn_ledger.Clock, key: str, channel: str) -> str:
    """Write in one line that this step is given up, so it stays so after a restart; "" = done, else the refusal."""
    try:
        got = _record(attn_ledger.give_up_step, path, clock, key, channel)
    except Exception:
        return "claim_failed"
    reason = "" if got is True else str(getattr(got, "reason", "unknown"))
    return "" if reason in _TAKEN else reason  # already closed or given up: nothing to ask again


def _route(alert: Any) -> tuple[str, ...]:
    """The steps of an important alert as they were written down; () = not yet.

    A line in the summary ends it: a written route that found no place was replaced by it.
    A record from before routes were written down shows its route by the steps that were tried.
    """
    tried = _tried(alert)
    if "summary" in tried:
        return ("summary",)
    if alert.route or not tried:
        return alert.route
    return ("telegram",) if tried == {"telegram"} else _ROUTE


def _tried(alert: Any) -> set[str]:
    return {name for name, _ in alert.steps} | {name for name, _, _ in alert.released} | set(alert.given_up)


def _told_at(alert: Any) -> list[float]:
    """When the steps were recorded that hold a place of the day.

    None: a line in the summary, and a step that did not happen and was given up.
    """
    return [at for (name, _), at in alert.steps.items() if name != "summary"] + [
        at for name, _, at in alert.released
        if name != "summary" and not _given_up(alert, name)]


def _steps_of(alert: Any) -> tuple[str, ...]:
    """Every step this alert can get; () = not known yet, or without end for an urgent one."""
    return {"B": _route(alert), "C": ("ring", "summary")}.get(alert.tier, ())


def _finished(alert: Any) -> bool:
    """No step is left: each step of the route is recorded or given up. An urgent alert ends when it is seen."""
    route = _steps_of(alert)
    steps = {name for name, _ in alert.steps}
    return bool(route) and all(step in steps or _given_up(alert, step) for step in route)


def _told_today(alerts: dict[str, Any], now: int) -> int:
    """Important alerts whose first recorded step that holds a place is of this Istanbul day."""
    def day(at: float) -> int:
        return int(at + attn_plan.ISTANBUL_OFFSET_S) // 86400
    told = 0
    for alert in alerts.values():
        times = _told_at(alert) if alert.tier == "B" else []
        told += bool(times) and day(min(times)) == day(now)
    return told


def _is_dora(dora: object, alert_id: str) -> bool:
    try:
        return attn_tiers.dora_flag(cast(Any, dora)(alert_id))
    except Exception:  # not known: the fixed sentence
        return attn_tiers.dora_flag()


def _do(step: attn_plan.Step, alert: attn_tg.Alert, store: _Claims, outputs: Outputs,
        mode: str) -> tuple[str, str]:
    """(state, problem code) of one step; state "" = nothing was done."""
    if step.channel == "telegram":
        got = attn_tg.send_alert(alert, outputs.chat_id, outputs.redact, store, outputs.send,
                                 mode, sound=step.sound)
        if isinstance(got, attn_tg.Refusal):
            taken = got.reason == "already_claimed"
            return "", "" if taken else store.reason or got.reason
        if got.state != "shadow":
            return got.state, store.reason
    act = {"ring": outputs.ring, "toast": outputs.toast, "summary": outputs.summary}.get(step.channel)
    if mode != "shadow" and not callable(act):
        return "", "no_output"
    try:
        if not store.claim(alert.id):
            return "", ""
    except Exception:
        return "", store.reason or "claim_failed"
    if mode == "shadow":
        return "shadow", ""
    try:
        happened = cast("Callable[[Notice], object]", act)(Notice(alert.id, alert.tier, alert.text, step.sound))
    except Exception:
        return "unknown", ""
    if happened is not False:
        return "sent" if happened is True else "unknown", ""
    store.release(alert.id)
    return "not_sent", store.reason


def load_groups(path: Any) -> dict[str, list[str]]:
    """{told job: [the others of its line]}; a file that cannot be read is empty and a bad row is left out, never an error.
    After a read error (groups_unread) save_groups keeps the rows that the caller did not get here, and the next pass
    names the error once."""
    rows = _read_groups(path)
    if rows is None:
        _GROUPS_KEPT[str(path)] = None
        _GROUPS_LOST.setdefault(str(path), False)
        return {}
    _GROUPS_KEPT.pop(str(path), None)
    return rows


def groups_unread(path: Any) -> bool:
    """True: the last load_groups of this file met a read error, so its {} does not mean that there are no groups."""
    return _GROUPS_KEPT.get(str(path), {}) is None


def _read_groups(path: Any) -> dict[str, list[str]] | None:
    """The rows of the file, {} when there is none or it is damaged; None = it may hold rows, but cannot be read now."""
    try:
        with open(path, "rb") as file:
            raw = file.read(GROUPS_CAP + 1)
        rows = json.loads(raw.decode("utf-8")) if len(raw) <= GROUPS_CAP else None
    except (FileNotFoundError, ValueError, RecursionError):
        return {}
    except OSError:
        return None
    return {lead: list(dict.fromkeys(others)) for lead, others in (rows.items() if type(rows) is dict else ())
            if type(others) is list and all(type(key) is str for key in others)}


def _fitting(groups: dict[str, list[str]]) -> dict[str, list[str]]:
    """What load_groups takes of these groups: the newest that fit, in their order. The dump is plain ASCII."""
    kept, size = {}, 0
    for lead in reversed(groups):
        need = len(json.dumps({lead: groups[lead]}))  # with the braces: as much as ", " needs between two groups
        if size + need <= GROUPS_CAP:
            kept[lead], size = groups[lead], size + need
    return dict(reversed(kept.items()))


def save_groups(path: Any, groups: dict[str, list[str]]) -> bool:
    """Whole or not at all: a crash leaves the old file or the new one. False: not written, the next pass tries again.
    What the reader would not take is left out, and the next pass names that once.
    A file that load_groups could not read is read first: its rows stay, and while it cannot be read it is not written."""
    if str(path) in _GROUPS_KEPT:
        kept = _GROUPS_KEPT[str(path)]
        if kept is None:
            kept = _GROUPS_KEPT[str(path)] = _read_groups(path)
        if kept is None:
            return False
        groups = {**kept, **groups}
    temp = None
    try:
        fitting = _fitting(groups)
        path.parent.mkdir(parents=True, exist_ok=True)
        handle, temp = tempfile.mkstemp(dir=path.parent, prefix=path.name, suffix=".tmp")
        with os.fdopen(handle, "wb") as file:
            file.write(json.dumps(fitting).encode("utf-8"))
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp, path)
        if len(fitting) < len(groups):
            _GROUPS_CUT.setdefault(str(path), False)
        return True
    except (OSError, ValueError):
        if temp is not None:
            with contextlib.suppress(OSError):
                os.unlink(temp)
        return False
