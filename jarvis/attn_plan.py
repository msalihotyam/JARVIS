# pyright: strict
"""Attention ladder planner (E3PLAN1, design decision C11).

plan() answers one question: given the open alerts, what Salih is doing and the
time, which steps are due now and when must the caller ask again. Tiers:
A urgent goes to Telegram at once and again every 5 minutes until seen, with ring +
tray notification when he is at the PC; B important is told once, on Telegram and at
the PC on ring + tray notification too, over the daily cap it goes to the evening
summary only; C job done is ring + summary. No tier speaks in the room.

Nothing is sent here, in either mode: "shadow" and "live" give the same plan, and only
the caller of a live plan sends. The caller records each step it takes and passes the times back in
``Alert.sent``; to do a step only once, it must claim (alert, channel) before
it acts. A B alert that began keeps its route: with ``Alert.route`` set, plan()
gives the steps of it that are missing, outside the daily cap. With ``Alert.begun``
False the route is only written down: it takes a place under the cap like a new
alert, and over the cap it gets the summary line instead. With ``Alert.phone``
False its text is refused for Telegram: that step is still planned, but it takes no
place under the cap, because nobody is told by it. A row that
cannot be trusted is listed in ``Plan.refused`` and the other rows are still
planned: the caller must show that list, because a refused row may be an urgent
alert.

Pure and deterministic: no I/O, no network, no jarvis import, no clock read
(``now`` is integer epoch seconds). No exception escapes; refusal texts are
fixed ASCII and never echo input.
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from typing import cast

# Decided by Salih, 23 Dec 2026: the phone comes first, the room stays silent. This block is
# the only place that holds these values.
SHADOW_TRIAL_DAYS = 3  # length of the silent trial (for the caller; plan() has no use for it)
TELEGRAM_EVERY_S = 5 * 60  # an urgent alert goes to Telegram at once, then this often until seen
NIGHT_START_S, NIGHT_END_S = 2 * 3600, 10 * 3600  # Istanbul 02:00-10:00: A on the phone only, B and C wait
# Not part of that decision; same cap as n6_notify.ASKS_PER_DAY.
B_PER_DAY = 4

RECHECK_S = 60  # ask again this soon while a step waits for the focus to change
ISTANBUL_OFFSET_S = 3 * 3600  # fixed +03:00, as work_controls.ISTANBUL
MODES = ("shadow", "live")
TIERS = ("A", "B", "C")  # C11's weekly D suggestions are outside the ladder
CHANNELS = ("ring", "toast", "telegram", "summary")
# The one list of presence words; attn_focus imports them from here. active = at the PC,
# away = idle or locked, meeting = fullscreen or microphone in another app.
PRESENT, AWAY, TALKING, MEETING, UNKNOWN = "active", "away", "talking", "meeting", "unknown"
FOCUS = (PRESENT, AWAY, TALKING, MEETING, UNKNOWN)
MAX_ALERTS = 1000
MAX_TIME = 10**11 - 1
_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}")

REASONS = {
    "bad_mode": "mode must be shadow or live",
    "bad_focus": "focus must be a word; hand over Focus.state, not the Focus",
    "bad_time": "time must be integer epoch seconds",
    "bad_count": "count of B alerts told today must be an integer, 0 or more",
    "bad_alerts": "alerts must be a list of Alert",
    "too_many": "too many alerts",
    "bad_alert": "row is not an Alert",
    "bad_id": "alert id must be 1-128 letters, digits or _ . : -",
    "bad_tier": "tier must be A, B or C",
    "bad_seen": "seen must be true or false",
    "bad_sent": "sent must map known channels to times",
    "bad_route": "route must be a tuple of known channels, each once",
    "bad_begun": "begun must be true or false, and not false when a step was sent",
    "bad_phone": "phone must be true or false",
    "bad_order": "order must be an integer, 0 or more",
    "time_ahead": "alert time is later than now",
    "duplicate_id": "alert id is used by more than one row",
    "internal": "plan could not be computed",
}


@dataclass(frozen=True)
class Refusal:
    reason: str

    @property
    def message(self) -> str:
        return REASONS.get(self.reason, REASONS["internal"])


@dataclass(frozen=True)
class Alert:
    """One raised alert; ``sent`` holds the LAST time each channel was used for it."""
    id: str
    tier: str
    raised_at: int
    seen: bool = False
    sent: dict[str, int] = field(default_factory=dict[str, int])
    route: tuple[str, ...] = ()  # of a B alert that began before: the steps planned for it then
    begun: bool = True  # False: no recorded step of the route holds a place of the day
    phone: bool = True  # False: its text is refused for Telegram now
    order: int = 0  # among alerts of one tier and time: the lower one first


@dataclass(frozen=True)
class Step:
    alert_id: str
    channel: str
    sound: bool


@dataclass(frozen=True)
class Refused:
    index: int  # position in the list the caller passed
    reason: str


@dataclass(frozen=True)
class Plan:
    mode: str
    steps: tuple[Step, ...]
    wake_at: int | None  # always later than now; None = nothing left to wait for
    refused: tuple[Refused, ...]


class _Refuse(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def plan(alerts: object, focus: object, now: object, b_told_today: object,
         mode: object = "shadow") -> Plan | Refusal:
    """Steps due at ``now``, urgent first, and the next time to call again.

    ``b_told_today`` is the number of B alerts already told on this Istanbul day,
    with those of them that have a ``route``, without those that are not ``begun``.
    A word that is not in FOCUS counts as UNKNOWN; anything but a word is refused.
    Call again at ``wake_at``, and also whenever an alert is raised or seen or
    the focus changes.
    """
    try:
        return _plan(alerts, focus, now, b_told_today, mode)
    except _Refuse as stop:
        return Refusal(stop.reason)
    except Exception:  # hostile objects included
        return Refusal("internal")


def _time(value: object) -> int:
    if type(value) is not int or not 0 <= value <= MAX_TIME:
        raise _Refuse("bad_time")
    return value


def _plan(alerts: object, focus: object, now: object, told: object, mode: object) -> Plan:
    if type(mode) is not str or mode not in MODES:
        raise _Refuse("bad_mode")
    now = _time(now)
    if type(told) is not int or told < 0:
        raise _Refuse("bad_count")
    if type(focus) is not str:  # a wiring mistake must not look like an unknown focus
        raise _Refuse("bad_focus")
    if focus not in FOCUS:
        focus = UNKNOWN
    good, refused = _rows(alerts, now)
    steps: list[Step] = []
    wakes = [now + RECHECK_S] if refused else []  # a clock set back heals by itself
    for alert in good:
        if alert.seen:
            continue
        if alert.tier == "A":
            channels, waits = _urgent(alert, focus, now)
        elif alert.tier == "B":
            channels, waits = _important(alert, focus, now, told)
            # a line in the summary is not telling, and a text that is refused tells nobody
            tells = [ch for ch in channels if ch != "summary" and (alert.phone or ch != "telegram")]
            told += bool(tells) and not (alert.route and alert.begun)
        else:
            channels, waits = _done(alert, focus, now)
        steps += [Step(alert.id, ch, sound(alert.tier, ch, focus, now)) for ch in channels]
        wakes += waits
    return Plan(mode, tuple(steps), min(wakes, default=None), tuple(refused))


def _rows(alerts: object, now: int) -> tuple[list[Alert], list[Refused]]:
    """Checked copies in a fixed order (tier, age, order, id), and the rows left out."""
    if type(alerts) is not list and type(alerts) is not tuple:
        raise _Refuse("bad_alerts")
    rows = list(cast("list[object]", alerts))
    if len(rows) > MAX_ALERTS:
        raise _Refuse("too_many")
    good: list[tuple[int, Alert]] = []
    refused: list[Refused] = []
    for index, raw in enumerate(rows):
        try:
            good.append((index, _alert(raw, now)))
        except _Refuse as stop:
            refused.append(Refused(index, stop.reason))
    uses = Counter(alert.id for _, alert in good)
    refused += [Refused(i, "duplicate_id") for i, alert in good if uses[alert.id] > 1]
    kept = [alert for _, alert in good if uses[alert.id] == 1]
    kept.sort(key=lambda a: (a.tier, a.raised_at, a.order, a.id))
    return kept, sorted(refused, key=lambda r: r.index)


def _alert(raw: object, now: int) -> Alert:
    if type(raw) is not Alert:
        raise _Refuse("bad_alert")
    # the annotations promise nothing at run time: read each field once, then check the copy
    aid, tier, seen, sent = cast("tuple[object, ...]", (raw.id, raw.tier, raw.seen, raw.sent))
    raised = _time(raw.raised_at)
    if type(aid) is not str or not _ID.fullmatch(aid):
        raise _Refuse("bad_id")
    if type(tier) is not str or tier not in TIERS:
        raise _Refuse("bad_tier")
    if type(seen) is not bool:
        raise _Refuse("bad_seen")
    if type(sent) is not dict:
        raise _Refuse("bad_sent")
    times: dict[str, int] = {}
    for channel, at in cast("dict[object, object]", sent).copy().items():
        if type(channel) is not str or channel not in CHANNELS:
            raise _Refuse("bad_sent")
        times[channel] = _time(at)
    if max(raised, *times.values(), 0) > now:
        raise _Refuse("time_ahead")
    route = cast(object, raw.route)
    if type(route) is not tuple:
        raise _Refuse("bad_route")
    channels: list[str] = []
    for channel in cast("tuple[object, ...]", route):
        if type(channel) is not str or channel not in CHANNELS or channel in channels:
            raise _Refuse("bad_route")
        channels.append(channel)
    begun = cast(object, raw.begun)
    if type(begun) is not bool or (times and not begun):
        raise _Refuse("bad_begun")
    phone, order = cast("tuple[object, object]", (raw.phone, raw.order))
    if type(phone) is not bool:
        raise _Refuse("bad_phone")
    if type(order) is not int or order < 0:
        raise _Refuse("bad_order")
    return Alert(aid, tier, raised, seen, times, tuple(channels), begun, phone, order)


def _after_night(at: int) -> int:
    """``at`` itself by day, the end of that night when it falls in the night hours."""
    clock = (at + ISTANBUL_OFFSET_S) % 86400
    return at - clock + NIGHT_END_S if NIGHT_START_S <= clock < NIGHT_END_S else at


def _urgent(alert: Alert, focus: str, now: int) -> tuple[list[str], list[int]]:
    due = [channel for channel in ("ring", "toast") if channel not in alert.sent]
    waits: list[int] = []
    if due and focus == AWAY:  # nobody sees them when away: they wait for his return
        due, waits = [], [now + RECHECK_S]
    last = alert.sent.get("telegram")
    if last is None or last + TELEGRAM_EVERY_S <= now:  # day and night, whatever he is doing
        due.append("telegram")
        last = now
    return due, [*waits, last + TELEGRAM_EVERY_S]


def _held(focus: str, now: int, open_in: tuple[str, ...]) -> list[int]:
    """When to try a B or C step again; empty = it may go now."""
    day = _after_night(now)
    if day > now:
        return [day]
    return [] if focus in open_in else [now + RECHECK_S]


def _important(alert: Alert, focus: str, now: int, told: int) -> tuple[list[str], list[int]]:
    left = [channel for channel in alert.route if channel not in alert.sent]
    if not left and (alert.route or alert.sent):  # told once: an unseen B is left to the evening summary
        return [], []
    waits = _held(focus, now, (PRESENT, AWAY))
    if waits:
        return [], waits
    if told >= B_PER_DAY and not (left and alert.begun):
        return ["summary"], []
    if left:
        due = [channel for channel in left if focus != AWAY or channel not in ("ring", "toast")]
        return due, [] if due == left else [now + RECHECK_S]  # these wait for his return, as in _urgent
    return ["telegram"] if focus == AWAY else ["ring", "toast", "telegram"], []


def _done(alert: Alert, focus: str, now: int) -> tuple[list[str], list[int]]:
    due = [] if "summary" in alert.sent else ["summary"]
    if "ring" in alert.sent:
        return due, []
    waits = _held(focus, now, (PRESENT,))
    return due if waits else ["ring", *due], waits


def sound(tier: object, channel: object, focus: object, now: object) -> bool:
    """Only an urgent alert may be heard; in a meeting nothing is. Bad input is quiet: callers use the answer as a bool."""
    if type(tier) is not str or type(channel) is not str or type(focus) is not str or focus not in FOCUS:
        return False
    if type(now) is not int or not 0 <= now <= MAX_TIME:
        return False
    if tier != "A" or focus == MEETING:
        return False
    if channel == "toast":  # the room is quiet at night and while he talks
        return focus == PRESENT and _after_night(now) == now
    return channel == "telegram"
