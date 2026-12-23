"""Telegram text out: the phone copy of each reply, sent at most once.

ADR K1/K6 (Salih 2026-11-25), TALKWIRE lesson: the phone copy is a courtesy
view. Per reply, "attempt:<key>" is appended to the delivery log BEFORE the
send, and a reply with an attempt record is never sent again by step(); only
resend(key) tries again, under a numbered attempt. The destination is always
settings["chat_id"]. Every input becomes a typed result; nothing raises.

Ports: reply_lines is the core log's read() (LogLine or raw line dicts);
delivery_log is a raw keyed log (append(key, line) -> "ok" | "exists" |
"failed" | "unknown", read() -> list); client.call(method, body) returns the
telegram client's Ok | Refused | Failed; clock.now() returns seconds.
redact is the TALKREDACT2 content filter, injected (repo guards keep its module
name and the client's out of this file, as in "Telefona gönder"); a missing one
is refused, never defaulted open. names(reply key) -> file names is optional
(BRAINOUTCHIP1): a valid answer adds one last "Dosya: ..." line to a reply's copy, names
only, never a path or the files' content.
"""

from dataclasses import dataclass

from jarvis import talk_boundary as tb
from jarvis.talk_mirror import plan_mirror
from jarvis.telegram_out import Request, build_request

SENT, FAILED, UNKNOWN, NONE = "sent", "failed", "unknown", "none"
HELD_LINE = "[gizli içerik var; PC'de bak]"  # equals the filter's FIXED_LINE (tested)
CHART_LINE = "[grafik: PC'de]"  # CHARTFENCE1: a chart fence, valid or not, never reaches the phone
GUARD_LINE = "[bu cevap telefona uygun değil; PC'de bak]"  # TGOUTGUARD1: a copy the outbound guard refuses
VIEW_TEXT = {SENT: "telefon kopyası: gönderildi", FAILED: "telefon kopyası: gönderilemedi",
             UNKNOWN: "telefon kopyası: belirsiz", NONE: ""}
DEFAULT_BUDGET, DEFAULT_CAP = 100, 20
_FATAL = (KeyboardInterrupt, SystemExit)
_CHAT_LIMIT = 2**53
_MAX_DIGITS = 9  # an attempt number suffix "#<n>" has at most this many digits
_FIXED = {"refused": tb.REFUSED_TEXT, "failed": tb.FAILED_TEXT}
_WORD_CAP = 40  # FAILSHOW1: a failed reply's word from words(key) is used only up to this length
# PPTG1: the window's own failure words; the first line of a failed reply's word must be one of them.
_WORDS = frozenset(("meşgul", "zaman aşımı", "beyin hatası", "Dora kapısı", "boş yanıt", "okunamadı",
                    "çok adım sürdü, sonuç çıkmadı", "tur bütçesi doldu", "bilinmeyen hata"))


@dataclass(frozen=True)
class Refusal:
    reason: str
    ok = False


@dataclass(frozen=True)
class StepResult:
    outcomes: tuple  # (reply key, SENT | FAILED | UNKNOWN) per attempt made this step
    skipped: int
    notice: str  # the notice text sent this step, or ""
    pending: int  # replies still without a delivery record after this step
    ok = True


class _Stop(Exception):
    """Out of budget or a port that cannot be trusted: end the step quietly."""


def _settings(settings):
    """(chat_id, budget, cap) or Refusal; enabled is read first."""
    if type(settings) is not dict or settings.get("enabled") is not True:
        return Refusal("disabled" if type(settings) is dict and settings.get("enabled") is False
                       else "bad_settings")
    chat_id = settings.get("chat_id")
    budget = settings.get("budget", DEFAULT_BUDGET)
    cap = settings.get("cap", DEFAULT_CAP)
    if not (type(chat_id) is int and 0 < chat_id < _CHAT_LIMIT and type(budget) is int
            and 8 <= budget <= tb.BUDGET_CAP and type(cap) is int and 1 <= cap <= 10_000):
        return Refusal("bad_settings")
    return chat_id, budget, cap


def _replies(reply_lines):
    """{key: LogLine} of the reply-kind lines, or None when the input is not a sequence."""
    if type(reply_lines) not in (list, tuple):
        return None
    out = {}
    for raw in reply_lines:
        if type(raw) is tb.LogLine:
            raw = {"key": raw.key, "kind": raw.kind, "text": raw.text, "time": raw.time}
        line = tb._line(raw)  # the core's own line check; an "in:" line qualifies only as "refused"
        if line is not None and line.kind in tb.REPLY_KINDS and line.key not in out:
            out[line.key] = line
    return out


class _Run:
    """One step's port access: every delivery-log and client call costs one unit."""

    def __init__(self, delivery_log, client, chat_id, budget, now, redact, names=None):
        self.log, self.client, self.chat_id, self.left, self.now = delivery_log, client, chat_id, budget, now
        self.redact, self.names, self.words = redact, names, None

    def _spend(self, need):
        if self.left < need:
            raise _Stop
        self.left -= 1

    def read(self):
        self._spend(1)
        got = _call(self.log.read)
        if type(got) is not list:
            raise _Stop
        return {raw["key"] for raw in got if type(raw) is dict and type(raw.get("key")) is str}

    def mark(self, key, kind, need=1):
        """Append one delivery record (no message text, ever); "ok" | "exists" | "failed" | "unknown"."""
        self._spend(need)
        got = _call(lambda: self.log.append(key, {"key": key, "kind": kind, "text": "", "time": self.now}))
        return got if type(got) is str and got in ("ok", "exists", "failed") else "unknown"

    def send(self, request):
        self._spend(1)
        got = _call(lambda: self.client.call(request.method, request.body))
        name = type(got).__name__  # the client's result classes, by name (its module may not be named here)
        if name == "Ok":
            return SENT
        if name == "Refused" or name == "Failed" and _call(lambda: got.kind) == "http_status":
            return FAILED  # the server or the client said no to this chunk (earlier chunks may have landed)
        return UNKNOWN  # timeout, broken response, raised: it may have reached the phone


def _call(fn):
    try:
        return fn()
    except _FATAL:
        raise
    except BaseException:
        return None


def _fence(line):
    """(char, size, first info word lowercased) when the line opens a fence by the PC reader's rules, else None."""
    body = (line.expandtabs(4) if "\t" in line else line).lstrip(" ")
    char = body[:1]
    size = len(body) - len(body.lstrip(char)) if char in ("`", "~") else 0
    info = body[size:].strip()
    if size < 3 or char == "`" and "`" in info:
        return None
    return char, size, (info.split() or [""])[0].lower()


def _charts(text):
    """The text with each chart fence (closed or not, valid or not) as the one line CHART_LINE (pure).

    Fences are tracked by the PC reader's rules: another fence's body is code and is copied as is, except a
    closed md/markdown fence, whose body is read one level deep like the PC does.
    """
    if type(text) is not str or "chart" not in text.lower():
        return text
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out = _chart_lines(lines, False)
    return "\n".join(out) if out != lines else text


def _chart_lines(lines, nested):
    out, i = [], 0
    while i < len(lines):
        fence = _fence(lines[i])
        if fence is None:
            out.append(lines[i])
            i += 1
            continue
        char, size, word = fence
        end = i + 1
        while end < len(lines) and not (len(s := lines[end].strip()) >= size and s == char * len(s)):
            end += 1
        if word == "chart":
            out.append(CHART_LINE)
        elif word in ("md", "markdown") and not nested and end < len(lines):
            out += [lines[i], *_chart_lines(lines[i + 1:end], True), lines[end]]
        else:
            out += lines[i:end + 1]
        i = end + 1
    return out


def _requests(text, key, chat_id, redact):
    """The send requests for one copy (pure), or None when the copy cannot be built.

    A flagged or unscannable text becomes HELD_LINE alone: no fragment of it leaves.
    Chart fences become CHART_LINE first, so the filter scans the final text.
    TGOUTGUARD1: when the outbound guard refuses any chunk, the whole copy is GUARD_LINE alone (never silence).
    """
    text = _call(lambda: _charts(text))
    clean = getattr(_call(lambda: redact(text)), "flagged", None) is False
    entry = {"id": key, "source": "pc", "who": "jarvis", "kind": "text", "needs_you": False,
             "text": text if clean else HELD_LINE, "delivered": {"pc": True}}
    actions = _call(lambda: plan_mirror(entry))
    if type(actions) is not list or not actions:
        return None
    out = tuple(build_request({"chat_id": chat_id, "kind": "text", "text": action.get("text"), "silent": True},
                              chat_id) for action in actions)
    if not all(type(request) is Request for request in out):
        out = (build_request({"chat_id": chat_id, "kind": "text", "text": GUARD_LINE, "silent": True}, chat_id),)
    return out if all(type(request) is Request for request in out) else None


def _clean(text, redact):
    return _call(lambda: redact(text).flagged) is False


def _held(requests):
    return requests[0].body.get("text") in (HELD_LINE, GUARD_LINE)  # a refused copy never retries with names


def _copy(line, run):
    """BRAINOUTCHIP1: a clean reply gains one last line naming the written files; a held reply, a flagged
    names line or one the outbound guard refuses leaves the reply's own copy unchanged.

    PPTG1: only the first line of a failed reply's word is checked against _WORDS, because its one producer
    (LocalService.fail_word_for) puts nothing but its fixed retry line after it."""
    text = _FIXED.get(line.kind, line.text)
    if line.kind == "failed" and callable(run.words):  # FAILSHOW1: the window's short word for the kept code
        word = _call(lambda: run.words(line.key))
        if type(word) is str and len(word) <= _WORD_CAP and word.partition("\n")[0] in _WORDS:
            text = word  # PPTG1: an unknown word keeps FAILED_TEXT
    plain = _requests(text, line.key, run.chat_id, run.redact)
    if line.kind != "reply" or type(text) is not str or not callable(run.names) or not plain or _held(plain):
        return plain
    got = _call(lambda: run.names(line.key))
    if not _names_ok(got):
        return plain
    # "a.md" reads as a bare link to the outbound guard (Telegram links ".md"); "a[.]md" does not
    tail = "\nDosya: " + ", ".join(n.replace(".", "[.]") for n in got)
    # the "[.]" defang can hide a dotted secret (api.key=..., a JWT) from the filter: scan the raw names too
    if not _clean(text + tail, run.redact) or not _clean(text + "\nDosya: " + ", ".join(got), run.redact):
        return plain
    named = _requests(text + tail, line.key, run.chat_id, run.redact)
    # the names ride whole on the last message and never change how many messages the reply takes
    if (not named or _held(named) or len(named) != len(plain)
            or not str(named[-1].body.get("text")).endswith(tail)):
        return plain
    return named


def _names_ok(names):
    """File names only: 1-5 short names of letters, digits and " ._-()", so no path, drive or folder part
    and no look-alike slash or colon."""
    return (type(names) is tuple and 0 < len(names) <= 5
            and all(type(n) is str and 0 < len(n) <= 100 and all(c.isalnum() or c in " ._-()" for c in n)
                    and n.strip(". ") == n for n in names))


def _attempt(run, suffix, requests):
    """Attempt record first, then the send, then the outcome. None when the record already existed."""
    got = run.mark("attempt:" + suffix, "attempt", 2 + len(requests or ()))
    if got == "exists":
        return None
    if got != "ok":
        raise _Stop  # no attempt record we can count on: nothing is sent
    if requests is None:
        run.mark("failed:" + suffix, FAILED)
        return FAILED
    result = SENT
    for request in requests:
        result = run.send(request)
        if result != SENT:
            break
    if result != UNKNOWN:
        run.mark(result + ":" + suffix, result)
    return result


def _numbers(key, keys):
    """Attempt numbers recorded for one reply key."""
    base = "attempt:" + key
    nums = [1] if base in keys else []
    for k in keys:
        tail = k[len(base) + 1:]
        if k.startswith(base + "#") and len(tail) <= _MAX_DIGITS and tail.isdigit() and tail.isascii():
            nums.append(int(tail))  # longer suffix: not an attempt number (and int() would raise past 4300)
    return nums


def _guarded(fn, *args):
    try:
        return fn(*args)
    except _FATAL:
        raise
    except BaseException:
        return Refusal("internal_error")


def _open(reply_lines, delivery_log, client, clock, settings, redact, names=None):
    """(replies, run, keys, cap) or Refusal. Settings first: disabled touches no port."""
    got = _settings(settings)
    if type(got) is Refusal:
        return got
    chat_id, budget, cap = got
    if not callable(redact):
        return Refusal("bad_redact")
    replies = _replies(reply_lines)
    if replies is None:
        return Refusal("bad_reply_lines")
    tick = tb.Clock(clock).now()
    if type(tick) is not tb.Tick:
        return Refusal("clock_unknown")
    run = _Run(delivery_log, client, chat_id, budget, tick.now, redact, names)
    try:
        return replies, run, run.read(), cap
    except _Stop:
        return Refusal("log_unknown")


def step(reply_lines, delivery_log, client, clock, settings, *, redact=None, names=None, words=None):
    """Send the phone copy of each reply without a delivery record, oldest first, within budget.
    words: optional reply key -> short word for a failed reply (FAILSHOW1); None keeps FAILED_TEXT."""
    return _guarded(_step, reply_lines, delivery_log, client, clock, settings, redact, names, words)


def _step(reply_lines, delivery_log, client, clock, settings, redact, names=None, words=None):
    got = _open(reply_lines, delivery_log, client, clock, settings, redact, names)
    if type(got) is Refusal:
        return got
    replies, run, keys, cap = got
    run.words = words
    order = sorted((line.time, k) for k, line in replies.items()
                   if "attempt:" + k not in keys and "skipped:" + k not in keys)
    # A notice covers the replies read up to its anchor (log position, not time: a late write can
    # carry an old time); those are only marked skipped.
    pos = {k: i for i, k in enumerate(replies)}
    mark = max((pos[k[15:]] for k in keys if k.startswith("attempt:notice:") and k[15:] in pos), default=-1)
    covered = [k for _, k in order if pos[k] <= mark]
    fresh = [k for _, k in order if pos[k] > mark]
    outcomes, skipped, done, notice = [], 0, 0, ""
    try:
        if len(fresh) > cap:
            text = f"{len(order)} cevap PC'de bekliyor"
            anchor = max(fresh, key=pos.get)
            result = _attempt(run, "notice:" + anchor, _requests(text, "notice", run.chat_id, run.redact))
            notice = text if result == SENT else ""
            if result is not None:
                outcomes.append(("notice:" + anchor, result))
            covered, fresh = covered + fresh, []
        for k in covered:
            if run.mark("skipped:" + k, "skipped") not in ("ok", "exists"):
                raise _Stop
            skipped, done = skipped + 1, done + 1
        for k in fresh:
            result = _attempt(run, k, _copy(replies[k], run))
            done += 1
            if result is not None:
                outcomes.append((k, result))
    except _Stop:
        pass
    return StepResult(tuple(outcomes), skipped, notice, len(order) - done)


def resend(key, reply_lines, delivery_log, client, clock, settings, *, redact=None, names=None, words=None):
    """The only way to try a reply again: a numbered new attempt, same order and words as step()."""
    return _guarded(_resend, key, reply_lines, delivery_log, client, clock, settings, redact, names, words)


def _resend(key, reply_lines, delivery_log, client, clock, settings, redact, names=None, words=None):
    got = _open(reply_lines, delivery_log, client, clock, settings, redact, names)
    if type(got) is Refusal:
        return got
    replies, run, keys, _ = got
    run.words = words
    if type(key) is not str or key not in replies:
        return Refusal("no_such_reply")
    n = max(_numbers(key, keys), default=0) + 1
    if len(str(n)) > _MAX_DIGITS:
        return Refusal("attempt_limit")  # status() could not see a longer attempt number
    try:
        result = _attempt(run, key if n == 1 else f"{key}#{n}", _copy(replies[key], run))
    except _Stop:
        return Refusal("log_unknown")
    if result is None:
        return Refusal("attempt_exists")
    return StepResult(((key, result),), 0, "", 0)


def status(key, delivery_log):
    """sent | failed | unknown | none for the PC view (VIEW_TEXT); never raises."""
    try:
        return _status(key, delivery_log)
    except _FATAL:
        raise
    except BaseException:
        return UNKNOWN


def _status(key, delivery_log):
    got = _call(lambda: delivery_log.read()) if type(key) is str else None
    if type(got) is not list:
        return UNKNOWN
    keys = {raw["key"] for raw in got if type(raw) is dict and type(raw.get("key")) is str}
    nums = _numbers(key, keys)
    if not nums:
        return FAILED if "skipped:" + key in keys else NONE  # skipped after an outage: never sent
    top = max(nums)
    suffix = key if top == 1 else f"{key}#{top}"
    return SENT if "sent:" + suffix in keys else FAILED if "failed:" + suffix in keys else UNKNOWN
