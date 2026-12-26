"""One pass of the attention ladder: facts -> events -> ledger -> plan -> outputs (E3RUN1).

``tick`` joins attn_events, attn_ledger, attn_focus, attn_plan, attn_tiers and
attn_tg. It has no clock, no timer and no default path: the caller gives the
time, the ledger file, the facts and the outputs. Mode "shadow" is the default
and the only one: every step is recorded and no output is called. Every time of
the ladder is a constant of attn_plan. A step is claimed in the ledger before
its output is called, so no step happens twice, also after a restart.

One pass at a time: a second one on the same ledger does nothing and says "busy".
The first pass that tells an important alert writes its route down; the alert is
finished when each step of that route is recorded or given up. It counts on the day
of its first recorded step only, also when that claim was given back later; a route
without a recorded step competes for the places of the day of each pass. A step
that surely did not happen is given up after TRIES.
A step that was given up holds no place, and a text that is refused for Telegram
takes none. An open alert that nothing but such steps is left for is named in the
problems of every pass until it is seen.
A claim that could not be given back is kept in memory and given back first thing
in the next pass; after a restart it stands, so the step is not done.

The ledger of the silent trial says "told" for alerts nobody heard: a mode that
sends must start with another ledger file.

Call again at ``Result.wake_at``, when a fact is new, when an alert was seen and
when attn_focus.read_focus answers another state than ``Result.focus``.
"""
from __future__ import annotations

from collections.abc import Callable, Collection
from dataclasses import dataclass, replace
from typing import Any, cast

from jarvis import attn_events, attn_focus, attn_ledger, attn_plan, attn_tg, attn_tiers

MODES: tuple[str, ...] = ("shadow",)
OLD_S = 86400  # an info event older than this is not raised: the first pass would tell every old job
RETRY_S = attn_plan.TELEGRAM_EVERY_S  # a step that surely did not happen is tried again after this
TRIES = 3  # a step that surely did not happen this often is given up
_NOT_DORA = ("quota_warning", "quota_limit")  # about the subscription, never about a Dora job
_ROUTE = ("ring", "toast", "telegram")  # what one important alert gets at the PC
_TAKEN = ("already_raised", "already_claimed", "already_seen", "already_replaced", "already_planned")
_Pending = list[tuple[str, str, int, int]]  # (alert id, step, n, when it was claimed)
_PENDING: dict[str, _Pending] = {}  # by ledger: claims to give back that the ledger refused to take back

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
            got = attn_ledger.claim_step(self._path, key, self._step, self._n, self._clock.now, self._clock)
        else:
            got = attn_ledger.raise_alert(self._path, key, self._tier, self._at, clock=self._clock)
        if self._ok(got):
            self._at = self._clock.at
            return True
        if self.reason in _TAKEN:
            return False
        raise RuntimeError("claim_failed")  # it may be recorded: nobody may act on it

    def release(self, key: str) -> bool:
        if not self._step:
            return False
        if self._ok(attn_ledger.release_step(self._path, key, self._step, self._n, self._at, self._clock.now,
                                             self._clock)):
            return True
        if self._pending is not None and self.reason != "not_claimed":
            self._pending.append((key, self._step, self._n, self._at))
        return False

    def _ok(self, got: object) -> bool:
        self.reason = "" if got is True else str(getattr(got, "reason", "unknown"))
        return got is True


def tick(ledger_path: object, now: object, facts: object, focus_calls: object, outputs: object,
         dora: object, mode: object = "shadow") -> Result | Refusal:
    """Raise what is new, then do every step that is due at ``now``.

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
    if type(now) is not int or not 0 < now <= attn_plan.MAX_TIME:
        raise _Refuse("bad_time")
    if type(facts) is not Facts:
        raise _Refuse("bad_facts")
    if type(outputs) is not Outputs:
        raise _Refuse("bad_outputs")
    with attn_ledger.pass_lock(path) as held:
        if isinstance(held, attn_ledger.Refused):
            raise _Refuse("busy") if held.reason == "busy" else _Refuse("ledger", held.reason)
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
    raised = _raise(path, clock, _events(facts, now, known, problems), problems, waits)
    alerts = _load(path)
    problems += [f"{step}:given_up" for key, step in settled if key in alerts and _given_up(alerts[key], step)]
    del pending[:len(settled)]  # only now: a pass that stopped before this line names them the next time
    seen_as = attn_focus.read_focus(cast(Any, focus_calls))  # never raises
    focus = seen_as.state
    if focus == attn_plan.UNKNOWN:
        problems.append(f"focus:{seen_as.reason}")
    words, rows, mute = _rows(alerts, clock, dora, outputs, problems)
    plan = attn_plan.plan(rows, focus, now, _told_today(alerts, now, mute))
    if isinstance(plan, attn_plan.Refusal):
        raise _Refuse("plan", plan.reason)
    problems += [f"plan:{row.reason}" for row in plan.refused]
    if plan.wake_at is not None:
        waits.append(plan.wake_at)

    done: list[Done] = []
    routed: dict[str, bool] = {}  # important alerts that begin in this pass: is the route on disk
    for step in plan.steps:
        alert, channel = alerts[step.alert_id], step.channel
        if alert.tier == "B" and not _route(alert):
            if alert.key not in routed:
                routed[alert.key] = _write_route(path, clock, alert.key, plan.steps, problems, waits)
            if not routed[alert.key]:
                continue
        if _given_up(alert, channel):
            problems.append(f"{channel}:given_up")
            continue
        again = max((at for name, _, at in alert.released if name == channel), default=-RETRY_S) + RETRY_S
        if again > now:
            waits.append(int(again))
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
    return Result(mode, focus, raised, tuple(done), min(waits, default=None), tuple(dict.fromkeys(problems)))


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
        got = attn_ledger.release_step(path, key, step, n, claimed_at, clock.now, clock)
        reason = "" if got is True else str(getattr(got, "reason", "unknown"))
        if reason and reason != "not_claimed":  # about the file, so the others would be refused too
            problems.append(f"{step}:{reason}")
            waits.append(int(clock.now) + attn_plan.RECHECK_S)
            break
        settled.append((key, step))
    return settled


def _write_route(path: object, clock: attn_ledger.Clock, key: str, steps: tuple[attn_plan.Step, ...],
                 problems: list[str], waits: list[int]) -> bool:
    got = attn_ledger.plan_route(path, key, tuple(step.channel for step in steps if step.alert_id == key),
                                 clock.now, clock)
    if got is True:
        return True
    reason = str(getattr(got, "reason", "unknown"))
    if reason not in _TAKEN:
        problems.append(f"route:{reason}")
        waits.append(int(clock.now) + attn_plan.RECHECK_S)
    return False


def _events(facts: Facts, now: int, known: dict[str, Any], problems: list[str]) -> list[attn_events.Event]:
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
          ) -> tuple[dict[str, attn_tg.Alert], list[attn_plan.Alert], set[str]]:
    """The open alerts with a step left, the oldest event first: their words, their rows for the plan and
    the ids of the important ones whose text is refused for Telegram now.

    Events found by one pass can share one date in the ledger; the order in which they were raised is that of their
    own times (_raise), so it decides, not the id.

    For the plan, which refuses a time after now, a record written during the pass counts as now. A later time from
    before a clock set back stays as it is.
    """
    def time(at: float) -> int:
        return int(at if clock.back and at > clock.at else min(at, clock.now))
    words: dict[str, attn_tg.Alert] = {}
    rows: list[attn_plan.Alert] = []
    mute: set[str] = set()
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
        if refused:
            mute.add(alert.key)
        if refused and route == ("telegram",):  # also while the step waits for the morning
            problems.append(f"telegram:{refused}")
        rows.append(attn_plan.Alert(alert.key, alert.tier, time(alert.raised_at), sent=sent, route=route,
                                    begun=bool(sent or _told_at(alert, mute)), phone=not refused, order=order))
    return words, rows, mute


def _text_refused(alert: attn_tg.Alert, outputs: Outputs) -> str:
    """Why this text cannot go to Telegram now, "" = it can. Mode "shadow" checks the text and sends nothing."""
    got = attn_tg.send_alert(alert, outputs.chat_id, outputs.redact, None, None, "shadow", sound=False)
    return got.reason if isinstance(got, attn_tg.Refusal) else ""


def _tries(alert: Any, channel: str) -> int:
    """How often this step surely did not happen since it last stood."""
    last = max((at for (name, _), at in alert.steps.items() if name == channel), default=-1)
    return sum(name == channel and at > last for name, _, at in alert.released)


def _given_up(alert: Any, channel: str) -> bool:
    return _tries(alert, channel) >= TRIES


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
    return {name for name, _ in alert.steps} | {name for name, _, _ in alert.released}


def _told_at(alert: Any, mute: Collection[str] = ()) -> list[float]:
    """When the steps were recorded that hold a place of the day.

    None: a line in the summary, and of the steps that did not happen one given up or one whose text is refused.
    """
    return [at for (name, _), at in alert.steps.items() if name != "summary"] + [
        at for name, _, at in alert.released
        if name != "summary" and not _given_up(alert, name) and not (name == "telegram" and alert.key in mute)]


def _steps_of(alert: Any) -> tuple[str, ...]:
    """Every step this alert can get; () = not known yet, or without end for an urgent one."""
    return {"B": _route(alert), "C": ("ring", "summary")}.get(alert.tier, ())


def _finished(alert: Any) -> bool:
    """No step is left: each step of the route is recorded or given up. An urgent alert ends when it is seen."""
    route = _steps_of(alert)
    steps = {name for name, _ in alert.steps}
    return bool(route) and all(step in steps or _given_up(alert, step) for step in route)


def _told_today(alerts: dict[str, Any], now: int, mute: Collection[str] = ()) -> int:
    """Important alerts whose first recorded step that holds a place is of this Istanbul day."""
    def day(at: float) -> int:
        return int(at + attn_plan.ISTANBUL_OFFSET_S) // 86400
    told = 0
    for alert in alerts.values():
        times = _told_at(alert, mute) if alert.tier == "B" else []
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
