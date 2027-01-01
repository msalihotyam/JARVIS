"""Pure state for one open ("warm") brain session, tied to one chat.

Nothing here reads a clock, touches a file or starts a process: `now` is passed in (seconds of one
monotonic clock) and every function returns a new State. The state lives in the caller's memory
only, so a restart means off. Warm is off until `turn_on` is called.

One turn is: `session_for` -> `begin` -> `finish`. The caller numbers its turns and never uses a
number twice; `finish` names the number that `begin` got, so a late end of an old turn changes
nothing. After a Refused from `finish` the turn still counts as running, so no session is handed
out and no ping is due; end it with `finish(..., ok=False, session_id="", ...)` or `turn_off`.
"""

import re
from typing import NamedTuple

PING_EVERY_S = 270.0          # prompt cache is assumed to live 5 minutes; not measured yet
PING_LIMIT_S = 15 * 60.0      # no ping later than this after the last answer
IDLE_CLOSE_S = 20 * 60.0      # closed this long after the last answer
SAFETY_CUT_S = 30 * 60.0      # closed this long after the user's last message, even during a turn
MAX_HOLD_MINUTES = 25
HOLD_MARGIN_S = 5 * 60.0      # a hold of N minutes closes at N + 5

_SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,63}")   # same as brain_port.SESSION_ID
_CHAT_ID = re.compile(r"[A-Za-z0-9._:-]{1,64}")              # same as the topic ids
_MAX_NOW = 1e12


class Refused(NamedTuple):
    code: str


class State(NamedTuple):
    on: bool = False
    chat: str = ""
    session: str = ""         # "" = on, but the next turn starts a new session
    busy: bool = False        # a turn is running
    spoke: float = 0.0        # the user's last message
    idle_from: float = 0.0    # end of the last answer (or the on / hold command)
    touched: float = 0.0      # last turn or ping that used the session
    hold_s: float = 0.0       # "back in N minutes, keep it warm"; 0 = no hold
    turn: int = 0             # the caller's number of the last turn begun; 0 = none yet


OFF = State()


def turn_on(state, chat, now):
    """Open warm for `chat`. The same chat keeps its session; another chat starts without one."""
    bad = _bad(state, now, chat)
    if bad is not None:
        return bad
    if _alive(state, now) and state.chat == chat:
        return state._replace(spoke=now, idle_from=now, hold_s=0.0)
    return State(on=True, chat=chat, spoke=now, idle_from=now, touched=now)


def turn_off():
    """Close warm. Always works."""
    return OFF


def hold(state, chat, minutes, now):
    """Keep warm for an absence of `minutes`, cut to MAX_HOLD_MINUTES; ends at the next message."""
    bad = _bad(state, now, chat)
    if bad is not None:
        return bad
    if type(minutes) is not int or minutes < 1:
        return Refused("minutes_invalid")
    if not _alive(state, now):
        return Refused("warm_off")
    if state.chat != chat:
        return Refused("other_chat")
    return state._replace(spoke=now, idle_from=now, hold_s=min(minutes, MAX_HOLD_MINUTES) * 60.0)


def session_for(state, chat, now):
    """The session id a turn of `chat` may resume; "" = start cold (also for any bad input)."""
    if _bad(state, now, chat) is not None or not _alive(state, now):
        return ""
    if state.busy or state.chat != chat:
        return ""
    return state.session


def begin(state, chat, now, turn):
    """The user's message starts turn number `turn`. A message in another chat closes warm."""
    bad = _bad(state, now, chat)
    if bad is not None:
        return bad
    if not _turn(turn) or turn == 0:
        return Refused("turn_invalid")
    if not _alive(state, now) or state.chat != chat:
        return OFF
    if state.busy:
        return Refused("turn_running")
    return state._replace(busy=True, spoke=now, hold_s=0.0, turn=turn)


def finish(state, chat, ok, session_id, now, turn):
    """Turn number `turn` ended. A failed turn drops the session but leaves warm on."""
    bad = _bad(state, now, chat)
    if bad is not None:
        return bad
    if type(ok) is not bool:
        return Refused("ok_invalid")
    if ok and not _matches(_SESSION_ID, session_id):
        return Refused("session_id_invalid")
    if not _turn(turn) or turn == 0:
        return Refused("turn_invalid")
    if not _alive(state, now):
        return OFF
    if state.chat != chat:
        return Refused("other_chat")
    if not state.busy:
        return Refused("no_turn")
    if state.turn != turn:
        return Refused("other_turn")
    return state._replace(busy=False, session=session_id if ok else "", idle_from=now, touched=now)


def next_ping(state, now):
    """When the next keep-warm ping is due (`now` if overdue), or None for no ping."""
    if _bad(state, now) is not None or not _alive(state, now):
        return None
    if state.busy or not state.session:
        return None
    due = max(state.touched + PING_EVERY_S, now)
    if due >= state.idle_from + max(PING_LIMIT_S, state.hold_s):
        return None
    return None if due >= state.spoke + SAFETY_CUT_S else due


def pinged(state, ok, now, session):
    """A ping of `session` ended. It never moves the idle clock; a failed one drops the session."""
    bad = _bad(state, now)
    if bad is not None:
        return bad
    if type(ok) is not bool:
        return Refused("ok_invalid")
    if not _alive(state, now):
        return OFF
    if state.busy:
        return Refused("turn_running")
    if not state.session:
        return Refused("no_session")
    if type(session) is not str or session != state.session:
        return Refused("other_session")   # a late result of a session that was closed or replaced
    return state._replace(touched=now) if ok else state._replace(session="")


def still(state, seconds, now):
    """A job ran for the last `seconds`: the silence counter did not move. The safety cut did."""
    bad = _bad(state, now)
    if bad is not None:
        return bad
    if not _time(seconds):
        return Refused("seconds_invalid")
    new = state._replace(idle_from=min(state.idle_from + seconds, now))
    return new if _alive(new, now) else OFF  # the job's time counts first; the safety cut still ends it


def tick(state, now):
    """The state at `now`: OFF once the idle close or the safety cut has passed."""
    bad = _bad(state, now)
    if bad is not None:
        return bad
    return state if _alive(state, now) else OFF


def closes_at(state):
    """When warm closes by itself, or None when it is off (or not a valid state)."""
    if not _valid(state) or not state.on:
        return None
    cut = state.spoke + SAFETY_CUT_S
    if state.busy:
        return cut
    return min(cut, state.idle_from + max(IDLE_CLOSE_S, state.hold_s + HOLD_MARGIN_S))


def _alive(state, now):
    # A clock that went backwards counts as closed.
    return state.on and max(state.spoke, state.idle_from, state.touched) <= now < closes_at(state)


def _bad(state, now, *chat):
    """The refusal for a bad argument, or None."""
    if not _valid(state):
        return Refused("state_invalid")
    if chat and not _matches(_CHAT_ID, chat[0]):
        return Refused("chat_invalid")
    if not _time(now):
        return Refused("now_invalid")
    return None


def _matches(pattern, value):
    return type(value) is str and pattern.fullmatch(value) is not None


def _time(value):
    return type(value) in (int, float) and 0 <= value <= _MAX_NOW   # NaN and inf fail this


def _turn(value):
    return type(value) is int and 0 <= value <= _MAX_NOW


def _valid(state):
    return (type(state) is State and type(state.on) is bool and type(state.busy) is bool
            and type(state.chat) is str and type(state.session) is str
            and (_matches(_CHAT_ID, state.chat) if state.on else state.chat == "")
            and (state.session == "" or _matches(_SESSION_ID, state.session))
            and all(_time(t) for t in (state.spoke, state.idle_from, state.touched, state.hold_s))
            and state.hold_s <= MAX_HOLD_MINUTES * 60.0 and _turn(state.turn))
