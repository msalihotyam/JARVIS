"""Brain port: the one ask(packet) the talk core calls.

One call runs one turn of the brain session through an injected runner,
with the injected tool server attached, and returns a validated Reply or a
typed Failure; no exception leaves ask(). This module starts no process
and opens no file or socket: the runner is the only thing that starts a
process, the injected argv builder (the brain session) is the only thing
that knows the command line, and proposals reach disk only through the tool
server's propose tool. The packet travels as stdin bytes, never in argv.
N5DORAGATE1: before the runner every packet passes the Dora screen
(jarvis.dora_screen, which reads its deny list once per port); a hit, a
screen error or an unreadable list is the typed Failure "dora".
DORASCREEN2: a deny that comes only from PROFILE_WORD passes when every
PROFILE_WORD hit lies whole inside one exact USERPROFILE prefix at a path
start (DORASCREEN2R2FIX); the runner still gets the original packet.

Runner contract: runner(argv, stdin=bytes, timeout=seconds) returns the
exact tuple (exit_code: int, stdout: bytes, session_id: str | None,
needs_you: bool), or the same plus a 5th item cli_stdout: bytes | None, and
raises TimeoutError after ending the run itself. cli_stdout rides on
Reply.cli_json in memory only: it is out of repr, equality and hash.
A 6th item is the tuple of written names (BRAINOUTCHIP1), a 7th the tuple of
their record reasons, one per name (XLSXSTATE1).
"""

from __future__ import annotations

import hashlib
import logging
import re
import sys
import threading
from dataclasses import dataclass, field

from jarvis import brain_out, dora_screen, talk_rotate

_log = logging.getLogger(__name__)

MAX_OUTPUT_BYTES = 16_000
MAX_REPLY_CHARS = 4000
# Clock floats are never compared exactly: start + limit - now can miss limit by an ulp on a frozen clock.
CLOCK_SLACK_SECONDS = 1e-3
# ASCII only, no leading "-" so a stored id can never turn into an argv flag.
SESSION_ID = r"[A-Za-z0-9][A-Za-z0-9-]{0,63}"
# Same names as the Claude Code connector's billing guard; presence alone refuses.
METERED_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
               "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX")
# N5DORAGATE1 rollback switch, read at ask time: False is the pre-gate path exactly.
DORA_GATE = True
# dora_reason when the deny list could not be loaded: every ask is refused (fail closed).
DORA_UNAVAILABLE = "dora_gate_unavailable"
_UNLOADED = object()
_LABELS = ("doubt:type", "doubt:list", "secret", "deny", "doubt:screen")  # dora_screen's fixed labels
# DORASCREEN2: the Windows profile folder name may hold this listed word; only that exact prefix is skipped.
PROFILE_WORD = "dora"
PROFILE_TOKEN = "%USERPROFILE%"
PROFILE_MAX = 260
# Exactly C:\Users\<one name>: no separator or reserved char in the name, no trailing dot or space
# (so no dot segment); control chars are refused by isprintable().
_PROFILE = r'C:\\Users\\[^\\/<>:"|?*]*[^\\/<>:"|?*. ]'
_SEP = "\\/"
_OPEN = "\"'([<=:,;"  # a path starts at the text start, after whitespace or after one of these
_CLOSE = "\"')]>,;"  # the prefix ends at a separator, the text end, whitespace or one of these


def _up(c):
    """Ordinal upper case of one character; a length change never matches."""
    return c.upper()


def _starts(text, i):
    return i == 0 or text[i - 1].isspace() or text[i - 1] in _OPEN


def _profile_of(env):
    """env's exact "USERPROFILE" value upper-cased, or None (no exemption); one log line of length + sha256."""
    try:
        values = [v for k, v in dict.items(env) if type(k) is str and k == "USERPROFILE"]  # no overridden items()
        value = values[0] if len(values) == 1 else None
        if type(value) is not str or len(value) > PROFILE_MAX or not value.isprintable():
            return None
        if not re.fullmatch(_PROFILE, value):
            return None
        if any(len(_up(c)) != 1 for c in value):
            return None
        digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
        _log.info("dora screen: profile prefix exempt, length %d, sha256 %s", len(value), digest)
        return "".join(_up(c) for c in value)
    except Exception:  # noqa: BLE001 - untrusted env: no exemption
        return None


def _prefix_at(text, i, up):
    """up at text[i:], ended by the text end, whitespace, a close char or one single separator."""
    end = i + len(up)
    if end > len(text):
        return False
    if end < len(text):
        if not (text[end] in _SEP + _CLOSE or text[end].isspace()):
            return False
        if text[end] in _SEP and end + 1 < len(text) and text[end + 1] in _SEP:
            return False  # a doubled separator ("\\\\" in JSON) is no boundary
    for k, b in enumerate(up):  # no slice: stops at the first mismatch
        a = text[i + k]
        if (a not in _SEP) if b in _SEP else _up(a) != b:
            return False
    return True


def _profile_spans(text, up):
    """(start, end) of each exact profile prefix at a path start."""
    spans, i = [], 0
    while i < len(text):
        if _starts(text, i) and _prefix_at(text, i, up):
            spans.append((i, i + len(up)))
            i += len(up)
        else:
            i += 1
    return spans


def _covered(hits, spans):
    """True when there is a hit and each hit's whole span lies inside one prefix span."""
    return bool(hits) and all(any(ps <= s and e <= pe for ps, pe in spans) for s, e in hits)


FAILURES = {
    "busy": "Another brain call is running.",
    "bad_packet": "The packet must be non-empty text.",
    "metered_env": "A metered API credential is set; the brain call was refused.",
    "bad_limit": "The brain time limit must be a finite number of seconds above zero.",
    "timeout": "The brain call ran past its time limit.",
    "exit": "The brain call ended with an error.",
    "runner_failed": "The brain runner failed.",
    "oversized": "The brain output was over the size limit.",
    "unreadable": "The brain output was not readable text.",
    "empty": "The brain output was empty.",
    "internal": "The brain port failed internally.",
    "dora": "The packet looked like Dora data; it was not sent to the brain.",
    "security_stop": "The brain reached a reserved file; the turn was stopped.",
    "cancelled": "Bu tur iptal edildi.",  # TURNCANCEL2: not a failure class, never counted in failures
    # BRAINMAXTURN1: a deterministic CLI limit; a re-run hits the same limit, so these never switch or retry
    "limit_turns": "The brain call stopped at its turn limit.",
    "limit_budget": "The brain call stopped at its budget limit.",
}
LIMIT_CODES = frozenset({"limit_turns", "limit_budget"})

# XLSXSTATE1: what is known of a written file. Only the first two travel, as the record's reason on an "ok" write.
VERIFIED, UNVERIFIED, UNKNOWN = "verified", "unverified", "unknown"


class Cancelled:
    """The runner's result for a call ended by runner.cancel(): not a reply, not a timeout, not an error."""

    __slots__ = ()

    def __repr__(self):
        return "CANCELLED"


CANCELLED = Cancelled()  # the one cancel marker; the runtime returns this object, ask() maps it by identity


class LimitStop(Exception):
    """BRAINMAXTURN1: the runner's signal that the CLI stopped on a deterministic limit; code is a LIMIT_CODES
    word (anything else is internal). ask() fails the turn with that code and never re-runs it."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Counters:
    turns: int
    seconds: float
    rotations: int
    failures: int


@dataclass(frozen=True)
class Reply:
    text: str
    needs_you: bool
    counters: Counters
    # The CLI's raw stdout for a caller that reads a few fields in memory; never shown, compared or hashed.
    cli_json: bytes | None = field(default=None, repr=False, compare=False, hash=False)
    # BRAINOUTCHIP1: the file names this turn's write_output landed (names only); never shown, compared or hashed.
    outputs: tuple = field(default=(), repr=False, compare=False, hash=False)
    # XLSXSTATE1: VERIFIED, UNVERIFIED or UNKNOWN per entry of outputs, same order; () when none were given.
    output_states: tuple = field(default=(), repr=False, compare=False, hash=False)
    # TGMODELLINE2: (model id, effort) of the run that wrote this text, or () when it is not known.
    writer: tuple = field(default=(), repr=False, compare=False, hash=False)


@dataclass(frozen=True)
class Packets:
    """E1WIRE2: one turn in two sizes. `new` goes out only in a run that resumes the session `session`; every other
    run (no session, another one, a rotation, the fresh run after a failed resume, the standby) sends `full`."""
    full: str = field(repr=False)
    new: str = field(repr=False)
    session: str = field(repr=False)


@dataclass(frozen=True)
class Failure:
    code: str
    text: str
    counters: Counters


class _Bad(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _failure_code(bad):
    # Injected code can raise _Bad with any code (unhashable, str subclass, raising property):
    # exact str type before hashing or membership, so nothing escapes and Failure.code is a plain known str.
    try:
        code = bad.code
    except Exception:  # noqa: BLE001
        return "internal"
    return code if type(code) is str and code in FAILURES else "internal"


def _tripped(stop, result):
    """BRAINSTOPLATE1: ask the hook about the runner's raw result; only bytes count, the shape is judged later."""
    if type(result) is not tuple:
        return False
    out, cli = (part if type(part) is bytes else None for part in ((*result, *[None] * 5)[i] for i in (1, 4)))
    try:
        return stop((out or b"").decode("utf-8", errors="replace"), cli) is not False
    except Exception:  # noqa: BLE001 - a broken stop hook stops the turn: fail closed
        return True


def _resumes(argv_for):
    # E1RETRY1: only an exact True says that the builder puts the session id into argv; absent or broken = False.
    try:
        return argv_for.resumes is True
    except Exception:  # noqa: BLE001 - unknown means no second run: a turn is never paid for twice on a guess
        return False


def _writer_of(runner):
    """TGMODELLINE2: the runner's mark for the run that just returned, an exact (str, str), else ()."""
    try:
        got = runner.writer
    except Exception:  # noqa: BLE001 - a runner without the mark: the model is not known
        return ()
    return got if type(got) is tuple and len(got) == 2 and all(type(part) is str for part in got) else ()


def _again(argv_for):
    """BRAINPICK4: tells the builder that its next argv is for the ask it already read the pick for."""
    try:
        argv_for.again = True
    except Exception:  # noqa: BLE001, S110 - a builder that takes no mark reads no pick either
        pass


class Topic:
    """BRAINTOPIC1: the number of the current topic. One port has its own; BrainStandby shares one with its ports."""

    def __init__(self):
        self.now = 0
        self._lock = threading.Lock()

    def drop(self):
        with self._lock:  # two drops at once must count as two: a turn may start between them
            self.now += 1


class BrainPort:
    def __init__(self, runner, argv_for, tool_server, env, clock, limit_seconds, context_limit, *, stop=None):
        self._runner = runner
        # (session_id | None, tool_server[, entry]) -> argv; the entry id is passed only when set, never in argv.
        # Its attribute resumes = True says that it uses the session id (see _resumes); again is set here (_again).
        self._argv_for = argv_for
        self._tool_server = tool_server
        self._env = env
        self._clock = clock
        self._limit = limit_seconds
        self._context_limit = context_limit
        # HONEYTOK1: stop(text, cli) -> not False stops the turn as security_stop; it never sees argv or env
        self._stop = stop
        self._lock = threading.Lock()
        self._session = None
        self._used = 0  # characters sent and received in the current session
        self._topic, self._kept = Topic(), 0  # _kept: the topic number of the turn that stored the session
        self._turns = self._rotations = self._failures = 0
        self._seconds = 0.0
        self._deny = _UNLOADED  # loaded on the first gated ask, under the ask lock
        self.dora_reason = ""  # last refusal's fixed screen label, never the text
        self._profile = _profile_of(env)  # read once: a later env change has no effect

    def counters(self) -> Counters:
        return Counters(self._turns, self._seconds, self._rotations, self._failures)

    def ask(self, packet, entry=""):
        """entry: the turn's view entry id, handed to argv_for for the same call; never in stdin or argv."""
        return self.ask_in(self._topic.now, packet, entry)  # read once, before the lock

    def ask_in(self, topic, packet, entry=""):
        """ask() for a turn that began in topic number `topic`; BrainStandby hands its own number to both ports."""
        if not self._lock.acquire(blocking=False):
            return Failure("busy", FAILURES["busy"], self.counters())
        try:
            try:
                return self._ask(packet, entry, topic)
            except _Bad as bad:
                code = _failure_code(bad)
            except Exception:  # noqa: BLE001 - nothing may escape ask()
                code = "internal"
            if code != "cancelled":  # a stopped turn is the operator's choice, not a failure
                self._failures += 1
            return Failure(code, FAILURES[code], self.counters())
        finally:
            self._lock.release()

    @property
    def session(self):
        """E1WIRE2: the id the next ask would resume, or "" (none, dropped, or a turn is running)."""
        held, kept = self._session, self._kept
        return held if held is not None and kept == self._topic.now else ""

    def drop_session(self):
        """BRAINTOPIC1: the next ask starts a fresh session; always True. Safe from any thread, never waits for a turn.

        A turn that began before finishes, but its session is not resumed: it is stored with that turn's number."""
        self._topic.drop()
        return True

    def share_topic(self, topic):
        """Use this Topic from now on, with no session kept; only for a port that has no turn running."""
        self._topic, self._session, self._used, self._kept = topic, None, 0, 0

    def screen(self, text):
        """N5DORAGATE1FIX: True only when the Dora screen passes text (always while DORA_GATE is off); never raises.

        The face calls this before its log write, so a refused text is never stored; no lock: the lazy
        deny load is one idempotent assignment."""
        if not DORA_GATE:
            return True
        try:
            if type(text) is not str:
                return False
            text.encode("utf-8")
            self._screen(text)
            return True
        except Exception:  # noqa: BLE001 - _Bad("dora"), an unencodable text or any failure: fail closed
            return False

    def _ask(self, packet, entry, topic):
        if type(packet) is not Packets:
            packet = Packets(packet, packet, "")
        if any(type(part) is not str or not part.strip() for part in (packet.full, packet.new)):
            raise _Bad("bad_packet")
        try:
            packet.full.encode("utf-8"), packet.new.encode("utf-8")
        except UnicodeEncodeError:
            raise _Bad("bad_packet") from None
        if DORA_GATE:
            self._screen(packet.full)
            if packet.new != packet.full:
                self._screen(packet.new)
        # A non-str key (bytes, subclass) cannot be checked by name: refuse it as metered.
        if any(type(key) is not str or key.upper() in METERED_ENV for key in self._env):
            raise _Bad("metered_env")
        limit = self._limit
        # Finite, above zero, not bool; "not 0 < x" refuses NaN; an int past float range is refused too.
        if type(limit) not in (int, float) or not 0 < limit <= sys.float_info.max:
            raise _Bad("bad_limit")
        late = self._kept > topic  # a newer topic has a session here: this turn neither resumes nor replaces it
        if not late and not self._kept == topic == self._topic.now:  # dropped; before the rotation rule, no rotation
            self._session, self._used = None, 0
        if not late and self._session is not None:
            verdict = talk_rotate.decide(self._used, self._context_limit)
            # A refusal from the rotation rule rotates too: fail closed.
            if type(verdict) is not talk_rotate.Decision or verdict.verdict == talk_rotate.ROTATE:
                self._session, self._used = None, 0
                self._rotations += 1
        start = self._clock()
        deadline = start + limit
        resumed, used = None, 0
        if not late:  # any failed turn leaves no session behind, so the next ask starts fresh
            resumed, used, self._session, self._used = self._session, self._used, None, 0
        try:
            result, sent = self._once(packet, resumed, deadline, limit, entry)
            if result is None and resumed is not None and _resumes(self._argv_for):
                # A failed resume starts a fresh session once, inside the same deadline. A run that did not
                # resume was fresh already: a second one would only pay for the same turn again.
                used = 0
                _again(self._argv_for)
                result, sent = self._once(packet, None, deadline, limit, entry)
            if result is None:
                raise _Bad("exit")
        finally:
            self._turns += 1
            self._seconds += max(0.0, self._clock() - start)
        text, needs_you, session_id, cli, outputs, states, writer = result
        if not late and type(session_id) is str and re.fullmatch(SESSION_ID, session_id, re.ASCII) is not None:
            # A resumed turn keeps its count even if the id changes, so rotation still fires.
            self._session, self._used, self._kept = session_id, used + sent + len(text), topic
        return Reply(text, needs_you, self.counters(), cli, outputs, states, writer)

    def _screen(self, packet):
        """Raises _Bad("dora") unless the screen passes the whole packet; outside any except, so no chain."""
        if self._deny is _UNLOADED:
            try:
                self._deny = dora_screen.load_deny()
            except Exception:  # noqa: BLE001 - fail closed
                self._deny = None
        if self._deny is None:
            self.dora_reason = DORA_UNAVAILABLE
            raise _Bad("dora")
        try:
            ok, label = dora_screen.screen(packet, self._deny)
            if ok is not True and label == "deny" and self._profile is not None and self._only_profile(packet):
                ok, label = True, ""
        except Exception:  # noqa: BLE001 - fail closed
            ok, label = False, "doubt:screen"
        if ok is not True:
            self.dora_reason = label if type(label) is str and label in _LABELS else "doubt:screen"
            raise _Bad("dora")

    def _only_profile(self, packet):
        """True when the deny comes only from PROFILE_WORD and each such hit lies whole inside one profile prefix."""
        version, shapes, words = self._deny
        rest = (version, shapes, [w for w in words if w[0] != PROFILE_WORD])
        if dora_screen.screen(packet, rest) != (True, ""):  # an empty rest is doubt: refused
            return False
        hits = dora_screen._screen(packet, (version, [], [w for w in words if w[0] == PROFILE_WORD]))
        return _covered(hits, _profile_spans(packet, self._profile))

    def _once(self, packet, session, deadline, limit, entry):
        """(result | None, characters sent); None is a run that ended with an exit code."""
        if entry:
            argv = self._argv_for(session, self._tool_server, entry)
        else:
            argv = self._argv_for(session, self._tool_server)
        # Read after argv_for: only now is it known whether this run really resumes. In doubt the full text goes.
        text = packet.full
        if session is not None and packet.session == session and _resumes(self._argv_for):
            text = packet.new
        stdin, sent = text.encode("utf-8"), len(text)
        # After argv_for, so builder time counts; the bounds refuse a NaN, inf or backwards clock.
        remaining = deadline - self._clock()
        if not 0 < remaining <= limit + CLOCK_SLACK_SECONDS:
            raise _Bad("timeout")
        remaining = min(remaining, limit)  # the slack never lifts the limit
        try:
            result = self._runner(argv, stdin=stdin, timeout=remaining)
        except TimeoutError:
            raise _Bad("timeout") from None
        except LimitStop as stop:  # before the resume retry and runner_failed: both would re-run the limit
            code = stop.code
            raise _Bad(code if type(code) is str and code in LIMIT_CODES else "internal") from None
        except Exception:  # noqa: BLE001 - a broken runner is a typed failure
            raise _Bad("runner_failed") from None
        if self._stop is not None and _tripped(self._stop, result):  # first: a stop wins over every other end
            raise _Bad("security_stop")
        if result is CANCELLED:  # the runtime's own cancel flag, before any exit-code or deadline reading
            raise _Bad("cancelled")
        # Subtract, never add: deadline + slack overflows an int clock past float range.
        if not self._clock() - deadline <= CLOCK_SLACK_SECONDS:
            raise _Bad("timeout")  # nothing partial is returned
        if type(result) is not tuple or len(result) not in (4, 5, 6, 7) or (len(result) >= 6 and type(result[5]) is not tuple):
            raise _Bad("runner_failed")
        code, out, session_id, needs_you = result[:4]
        cli = result[4] if len(result) >= 5 else None
        names, states = _landed(result[5], result[6] if len(result) == 7 else ()) if len(result) >= 6 else ((), ())
        if type(code) is not int or type(out) is not bytes or (cli is not None and type(cli) is not bytes):
            raise _Bad("runner_failed")
        if code != 0:
            return None, sent
        if len(out) > MAX_OUTPUT_BYTES:
            raise _Bad("oversized")
        try:
            text = out.decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            raise _Bad("unreadable") from None
        if len(text) > MAX_REPLY_CHARS:
            raise _Bad("oversized")
        if not text.strip():
            raise _Bad("empty")
        # Output is text only: tool-call or control structures in it are never acted on.
        return (text, needs_you is True, session_id, cli, names, states, _writer_of(self._runner)), sent


def _outputs(names):
    """BRAINOUTCHIP1: the valid written names, in order, at most brain_out.MAX_WRITES; never raises."""
    return _landed(names, ())[0]


def _state(reason):
    """XLSXSTATE1: the state a record reason names; anything but the two exact words is UNKNOWN."""
    return reason if type(reason) is str and reason in (VERIFIED, UNVERIFIED) else UNKNOWN


def _landed(names, reasons):
    """(names, states): the valid names as _outputs gives them, each with its state; a dropped name drops its state.
    Reasons that do not pair up one to one say nothing: every state is UNKNOWN. Never raises."""
    try:
        if type(names) not in (tuple, list):
            return (), ()
        if type(reasons) is not tuple or len(reasons) != len(names):
            reasons = (None,) * len(names)
        out = []
        for name, reason in zip(names, reasons):
            kind = next((k for k in brain_out.KINDS if type(name) is str and name.lower().endswith(k)), None)
            if kind is not None and len(name) <= brain_out.MAX_NAME and brain_out.name_refusal(_asked(name, kind), kind) is None:
                out.append((name, _state(reason)))
                if len(out) == brain_out.MAX_WRITES:
                    break
        return tuple(name for name, _ in out), tuple(state for _, state in out)
    except Exception:  # noqa: BLE001 - a bad name list only drops the chips
        return (), ()


_SUFFIX = r"(.+) \(([1-9][0-9]?)\)"  # brain_out.write's collision suffix " (n)", no leading zero


def _asked(name, kind):
    """The name the write asked for: one " (n)" before the kind (n 2..MAX_SUFFIX) is stripped; else name as is."""
    stem, tail = name[:-len(kind)], name[-len(kind):]  # tail keeps its case: "x (2).MD" stays a kind mismatch
    m = re.fullmatch(_SUFFIX, stem, re.ASCII)
    return m.group(1) + tail if m and 2 <= int(m.group(2)) <= brain_out.MAX_SUFFIX else name
