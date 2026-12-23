"""One pass of the attention ladder: facts -> events -> ledger -> plan -> outputs (E3RUN1).

``tick`` joins attn_events, attn_ledger, attn_focus, attn_plan, attn_tiers and
attn_tg. It has no clock, no timer and no default path: the caller gives the
time, the ledger file, the facts and the outputs. Mode "shadow" is the default
and the only one: every step is recorded and no output is called. Every time of
the ladder is a constant of attn_plan. A step is claimed in the ledger before
its output is called, so no step happens twice, also after a restart.

The ledger of the silent trial says "told" for alerts nobody heard: a mode that
sends must start with another ledger file.

Call again at ``Result.wake_at``, when a fact is new, when an alert was seen and
when attn_focus.read_focus answers another state than ``Result.focus``.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, cast

from jarvis import attn_events, attn_focus, attn_ledger, attn_plan, attn_tg, attn_tiers

MODES: tuple[str, ...] = ("shadow",)
OLD_S = 86400  # an info event older than this is not raised: the first pass would tell every old job
RETRY_S = attn_plan.TELEGRAM_EVERY_S  # a step that surely did not happen is tried again after this
_NOT_DORA = ("quota_warning", "quota_limit")  # about the subscription, never about a Dora job
_ROUTE = {"ring", "toast", "telegram"}  # what one important alert gets at the PC
_TAKEN = ("already_raised", "already_claimed", "already_seen", "already_replaced")

REASONS = {
    "bad_time": "time must be integer epoch seconds",
    "bad_facts": "facts must be Facts",
    "bad_outputs": "outputs must be Outputs",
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
    state: str  # shadow, sent, not_sent (surely, tried again later) or unknown (not tried again)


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

    def __init__(self, path: object, now: int, tier: str = "", step: str = "", n: int = 0) -> None:
        self._path, self._now, self._tier, self._step, self._n = path, now, tier, step, n
        self.reason = ""  # why the last claim or release was refused

    def claim(self, key: str) -> bool:
        if self._step:
            got = attn_ledger.claim_step(self._path, key, self._step, self._n, self._now)
        else:
            got = attn_ledger.raise_alert(self._path, key, self._tier, self._now)
        if self._ok(got):
            return True
        if self.reason in _TAKEN:
            return False
        raise RuntimeError("claim_failed")  # it may be recorded: nobody may act on it

    def release(self, key: str) -> bool:
        return bool(self._step) and self._ok(attn_ledger.release_step(
            self._path, key, self._step, self._n, self._now, self._now))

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
    problems: list[str] = []
    waits: list[int] = []
    raised = _raise(path, now, _events(facts, now, _load(path), problems), problems, waits)
    alerts = _load(path)
    seen_as = attn_focus.read_focus(cast(Any, focus_calls))  # never raises
    focus = seen_as.state
    if focus == attn_plan.UNKNOWN:
        problems.append(f"focus:{seen_as.reason}")
    words, rows = _rows(alerts, dora, problems)
    plan = attn_plan.plan(rows, focus, now, _told_today(alerts, now))
    if isinstance(plan, attn_plan.Refusal):
        raise _Refuse("plan", plan.reason)
    problems += [f"plan:{row.reason}" for row in plan.refused]
    if plan.wake_at is not None:
        waits.append(plan.wake_at)

    done: list[Done] = []
    for step in plan.steps:
        alert, channel = alerts[step.alert_id], step.channel
        if alert.tier == "B" and any(name == channel for name, _ in alert.steps):
            continue  # the part of the route that was done before
        again = max((at for name, _, at in alert.released if name == channel), default=-RETRY_S) + RETRY_S
        if again > now:
            waits.append(int(again))
            continue
        n = 1 + max((count for name, count in alert.steps if name == channel), default=0)
        store = _Claims(path, now, step=channel, n=n)
        state, code = _do(step, words[step.alert_id], store, outputs, mode)
        if code:
            problems.append(f"{channel}:{code}")
        if state:
            done.append(Done(step.alert_id, channel, step.sound, state))
        if state == "not_sent":
            waits.append(now + RETRY_S)
        elif code:
            waits.append(now + attn_plan.RECHECK_S)
    return Result(mode, focus, raised, tuple(done), min(waits, default=None), tuple(dict.fromkeys(problems)))


def _load(path: object) -> dict[str, Any]:
    got = attn_ledger.load(path)
    if isinstance(got, attn_ledger.Refused):
        raise _Refuse("ledger", got.reason)
    return got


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


def _raise(path: object, now: int, events: list[attn_events.Event], problems: list[str],
           waits: list[int]) -> tuple[str, ...]:
    raised: list[str] = []
    for event in events:
        store = _Claims(path, now, tier=event.tier)
        got = attn_events.raise_once(event, store, lambda _: True)  # the record is the raise
        if isinstance(got, attn_events.Event):
            raised.append(got.id)
        elif got.reason != "already_raised":
            problems.append(f"raise:{store.reason or got.reason}")
            waits.append(now + attn_plan.RECHECK_S)
    return tuple(raised)


def _rows(alerts: dict[str, Any], dora: object, problems: list[str],
          ) -> tuple[dict[str, attn_tg.Alert], list[attn_plan.Alert]]:
    """The open alerts with a step left: their words and their rows for the plan."""
    words: dict[str, attn_tg.Alert] = {}
    rows: list[attn_plan.Alert] = []
    left = [alert for alert in alerts.values() if alert.state == "open" and not _finished(alert)]
    left.sort(key=lambda alert: (alert.tier, alert.raised_at, alert.key))
    if len(left) > attn_plan.MAX_ALERTS:  # the plan would refuse them all, the urgent ones too
        problems.append("ledger:too_many")
    for alert in left[:attn_plan.MAX_ALERTS]:
        kind = alert.key.partition(":")[0]
        about_dora = kind not in _NOT_DORA and _is_dora(dora, alert.key)
        said = attn_tiers.alert_for(kind, about_dora)
        if isinstance(said, attn_tiers.Refused) or said.tier != alert.tier:
            problems.append("ledger:unknown_kind")
            continue
        sent: dict[str, int] = {}
        for (step, _), at in alert.steps.items():
            sent[step] = max(int(at), sent.get(step, 0))
        if alert.tier == "B":  # not finished: the plan has to give the whole route again
            sent = {}
        words[alert.key] = attn_tg.Alert(alert.key, alert.tier, said.text, about_dora, kind)
        rows.append(attn_plan.Alert(alert.key, alert.tier, int(alert.raised_at), sent=sent))
    return words, rows


def _finished(alert: Any) -> bool:
    """No step is left. An important alert ends with its whole route, the phone alone or the summary."""
    steps = {step for step, _ in alert.steps}
    if alert.tier == "B":
        return "summary" in steps or steps == {"telegram"} or steps >= _ROUTE
    return alert.tier == "C" and steps >= {"ring", "summary"}


def _told_today(alerts: dict[str, Any], now: int) -> int:
    """Important alerts told on this Istanbul day; the plan counts an unfinished one itself."""
    def day(at: float) -> int:
        return int(at + attn_plan.ISTANBUL_OFFSET_S) // 86400
    told = [min(alert.steps.values())
            for alert in alerts.values()
            if alert.tier == "B" and {step for step, _ in alert.steps} - {"summary"}
            and (alert.state != "open" or _finished(alert))]
    return sum(day(at) == day(now) for at in told)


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
