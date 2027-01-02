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
only, never a path or the files' content. XLSXPHONE1: states(reply key, that same names tuple) -> one state word per
name is optional; it adds the window's label behind each workbook on that line, and any doubt keeps the names only.
TGFMT1B: a reply's bold, italic, code and small tables go as real formatting; any doubt sends
the plain copy, the text exactly as written. A star, underscore or backtick that may be no markup is doubt.
TGPHOTO1: pictures is optional: draw(source) -> PNG bytes | None and send(picture, chat_id) -> bool. With it a
clean reply's charts and its tables too large for text go as pictures before the text, under the same one attempt
record; one that is not drawn or not sent stays CHART_LINE or the table as written. Without it nothing changes.

TGDOC1: documents is optional: send(name, chat_id) -> bool. With it the files named on a clean reply's "Dosya:" line
follow the text as documents, each tried once under the same one attempt record; one that is refused or not sent
stays a name. Without it nothing changes.

TGLINKMARK1: after the filter has passed a reply as written, a file name like "a.py" becomes "a (.py)", and each line,
table or chart that the outbound guard still refuses becomes LINK_MARK whole. The guard judges the result as before.

TGMODELLINE1: models(reply key) -> (model id, effort) of the call that wrote that very reply is optional. With it a
clean reply's copy ends with one line such as "Opus 5.6 · yüksek"; an unknown record, a flagged line or one that
would take one more message leaves the copy as it was.
"""

import re
import unicodedata
from dataclasses import dataclass, replace
from os.path import normcase

from jarvis import brain_sign
from jarvis import talk_boundary as tb
from jarvis.talk_mirror import plan_mirror
from jarvis.telegram_out import _invisible, _refuse_links, _Refused, Request, build_request
from jarvis.tg_format import _cells, _is_rule, _tables, to_entities

SENT, FAILED, UNKNOWN, NONE = "sent", "failed", "unknown", "none"
HELD_LINE = "[gizli içerik var; PC'de bak]"  # equals the filter's FIXED_LINE (tested)
CHART_LINE = "[grafik: PC'de]"  # CHARTFENCE1: a chart fence, valid or not, never reaches the phone
GUARD_LINE = "[bu cevap telefona uygun değil; PC'de bak]"  # TGOUTGUARD1: a copy the outbound guard refuses
LINK_MARK = "(bu satırda bağlantı var; PC'de bak)"  # TGLINKMARK1: stands for a line, table or chart with a link
VIEW_TEXT = {SENT: "telefon kopyası: gönderildi", FAILED: "telefon kopyası: gönderilemedi",
             UNKNOWN: "telefon kopyası: belirsiz", NONE: ""}
_CARD_LINE = "Onay PC'de: "  # equals the wire's PC_LINE (tested)
DEFAULT_BUDGET, DEFAULT_CAP = 100, 20
MAX_PHOTOS = 4  # TGPHOTO1: pictures of one reply
_FATAL = (KeyboardInterrupt, SystemExit)
_CHAT_LIMIT = 2**53
_MAX_DIGITS = 9  # an attempt number suffix "#<n>" has at most this many digits
_FIXED = {"refused": tb.REFUSED_TEXT, "failed": tb.FAILED_TEXT}
# XLSXPHONE1: a workbook's check in the window's own words (a test keeps them equal)
_STATE_LABELS = {"verified": "doğrulandı", "unverified": "üretildi, doğrulanmadı", "": "bilinmiyor"}
_WORD_CAP = 40  # FAILSHOW1: a failed reply's word from words(key) is used only up to this length
# PPTG1: the window's own failure words; the first line of a failed reply's word must be one of them.
_WORDS = frozenset(("meşgul", "zaman aşımı", "beyin hatası", "Dora kapısı", "boş yanıt", "okunamadı",
                    "çok adım sürdü, sonuç çıkmadı", "tur bütçesi doldu", "bilinmeyen hata"))
# TGFMT1BFIX: what may stand around a star that is surely markup; anything else is doubt
_OPENING, _CLOSING = "([{“‘«", ".,;:!?…)]}\"'”’»"  # between the mark and the space outside it
_SENTENCE = ".,;:!?)"  # what may stand between a closing star with a dot or question mark after it and the space
_INNER_FIRST, _INNER_LAST = "([\"'`%$#@", ".,;:!?)]\"'`%"  # ASCII signs next to the mark, inside
_STAND_IN = {"*": "⧆", "_": "⧇"}  # one column wide, no markup, never in a real reply
_TICKS_RE = re.compile("`+")
_NEAR_RE = re.compile(r" {0,3}\S")  # a line that is not indented as code is
_ROW_RE = re.compile(r" {0,3}\|")  # "a | b" and "- | -" can be a heading, a quote or a list item on the PC
_BREAKS = dict.fromkeys(map(ord, "\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"), "\n")  # line ends too

# TGLINKMARK1: the endings shown as "a (.py)"
_ENDINGS = frozenset(("py pyw pyi ipynb md txt rst js mjs cjs ts jsx tsx sh bat cmd ps1 rs cpp hpp java css html qml "
                      "json yaml yml toml ini cfg xml sql csv log pdf docx xlsx pptx").split())
# a whole word between spaces, bare or in these signs; it may carry a Turkish suffix ("a.py'yi")
_NAME_RE = re.compile(r"""(?<![^ \t])([(),;:.!?"'`]*)(?ai:(?!www)([a-z0-9_-]{1,60})\.(%s))"""
                      r"""((?:'[^\W\d_]{1,10})?[(),;:.!?"'`]*)(?=[ \t]|\r?\Z)""" % "|".join(sorted(_ENDINGS)))
_KEY_RE = re.compile(r"(?<!\d)\d{5,}:[A-Za-z0-9_-]{30,}")  # the guard's bot key form
_ESCAPE_RE = re.compile(r"\\(?:u([0-9a-fA-F]{4})|(.))")  # one JSON escape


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
        self.redact, self.names, self.words, self.states = redact, names, None, None
        self.budget, self.pictures, self.documents, self.shown = budget, None, None, ()
        self.models = None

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

    def photo(self, picture):
        """One picture, one try; True only when the port says it arrived."""
        self._spend(1)
        return _call(lambda: self.pictures.send(picture, self.chat_id)) is True

    def document(self, name):
        """One file, one try; the reply is already there, so what the port says changes nothing."""
        self._spend(1)
        _call(lambda: self.documents.send(name, self.chat_id))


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


def _flat(text):
    """text with every line end of str.splitlines as LF; the length and all indexes stay the same."""
    return text.translate(_BREAKS)


def _charts(text, put=None):
    """The text with each chart fence (closed or not, valid or not) as the one line CHART_LINE (pure).
    put: optional fence source -> the text in its place (TGPHOTO1).

    Fences are tracked by the PC reader's rules: another fence's body is code and is copied as is, except a
    closed md/markdown fence, whose body is read one level deep like the PC does.
    """
    if type(text) is not str or "chart" not in text.lower():
        return text
    lines = _flat(text.replace("\r\n", "\n")).split("\n")
    out = _chart_lines(lines, False, put)
    return "\n".join(out) if out != lines else text


def _chart_lines(lines, nested, put=None):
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
            out.append(put("\n".join(lines[i:end + 1])) if put else CHART_LINE)
        elif word in ("md", "markdown") and not nested and end < len(lines):
            out += [lines[i], *_chart_lines(lines[i + 1:end], True, put), lines[end]]
        else:
            out += lines[i:end + 1]
        i = end + 1
    return out


def _visible(text):
    return "".join(c for c in text if c in "\n\t" or not _invisible(c))  # what the outbound guard judges


def _refused(text):
    """True when the outbound guard refuses text for a link."""
    try:
        _refuse_links(_visible(text))
    except _Refused:
        return True
    return False


def _refused_chart(source):
    """True when a chart's source holds a link, as written or as its JSON escapes read."""
    plain = _ESCAPE_RE.sub(lambda m: chr(int(m[1], 16)) if m[1] else
                           {"n": "\n", "t": "\t", "r": "", "b": "", "f": ""}.get(m[2], m[2]), source)
    plain = plain.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")  # a letter can take two escapes
    return _refused(source) or _refused(plain)


def _chart_text(source, put=None):
    """What stands for one chart: LINK_MARK when it holds a link, so that it is never drawn."""
    return LINK_MARK if _refused_chart(source) else put("grafik", source, CHART_LINE) if put else CHART_LINE


def _stays(line):
    """A refused line that no mark replaces: a card's line goes out as the wire checked it, or not at all, and
    a bot key withholds the reply."""
    folded = unicodedata.normalize("NFKC", _visible(line))
    folded = "".join(c for c in folded if c != "\ufe0f" and unicodedata.category(c)[0] != "M")
    return bool(_card_lines(line) or _KEY_RE.search(folded))


def _outside(lines):
    """The lines that are in no code block, each opening line too, or None when a "```" line does not open or close one
    on a line of its own by the rules of the PC and of the phone, or a block stays open (PK4TGOUT2FIX). Only spaces and
    tabs may stand around the fence, at most 3 spaces before it: more is code in Markdown (PK4TGOUT2FIX2)."""
    out, fence = [], ""  # of the open block
    for line in lines:
        if fence:
            if "```" in line:
                if line.strip(" \t") != fence or not _NEAR_RE.match(line):
                    return None
                fence = ""
            continue
        out.append(line)
        if "```" in line:
            opens = _fence(line)
            if opens is None or not _NEAR_RE.match(line):
                return None
            fence = "`" * opens[1]
    return None if fence else out


def _plain(text):
    """True when a code block in text, a reply as it arrived, may keep two tables apart: each line end is LF or CRLF, no
    character is unseen (PK4TGOUT2FIX3), each block is sure (_outside), and there is no "~~~", which the phone does not
    know as a fence, and no card line, which holds the reply with the table it is in."""
    text = text.replace("\r\n", "\n")
    # an emoji with a variation selector (U+FE0F, which the guard keeps) or a joiner counts: only the relaxation is lost
    return (_visible(text) == text == _flat(text) and "\ufe0f" not in text and "~~~" not in text
            and not _card_lines(text) and _outside(text.split("\n")) is not None)


def _apart(gap):
    """True when gap, the text between two tables, is whole lines with sure code blocks and no cell outside them. Text
    right under the first table is a row of it on the PC. Only spaces and tabs make a line blank, as in Markdown."""
    first, *lines, last = gap.replace("\r\n", "\n").split("\n") if "\n" in gap else (gap, "-")
    lines = _outside(lines)
    return bool(not first and not last and lines and (not lines[0].strip(" \t") or "```" in lines[0])
                and not any("|" in line for line in lines))


def _headed(lines, n):
    """True when line n is the header row of a table and the next line its delimiter row: each starts with a "|" after
    at most 3 spaces, both have as many cells, and the header is no delimiter row itself."""
    pair = lines[n:n + 2]
    return (len(pair) == 2 and all(map(_ROW_RE.match, pair))
            and not _is_rule(pair[0]) and _is_rule(pair[1]) and len(_cells(pair[0])) == len(_cells(pair[1])))


def _table_lines(text, plain):
    """[(first line, line after the last)] of each table in text; the parts of one cut by a code block are one. A code
    block between two refused tables makes them one too, unless the reply is _plain, the block keeps them _apart and
    each table in text, refused or not, is _headed: rows without a header row can be a part of any table around them."""
    lines, spans, line, at = text.split("\n"), [], 0, 0
    for start, (end, pre) in sorted(_tables(text).items()):
        gap = text[at:start]
        first = line + gap.count("\n")
        plain = plain and _headed(lines, first)
        line = first + text.count("\n", start, end)
        at = end
        spans.append((first, line + 1, pre is None, gap))
    out, was = [], False
    for first, end, refused, gap in spans:
        if out and (first < out[-1][1] or was and refused and (
                first == out[-1][1] or "```" in gap and not (plain and _apart(gap)))):
            out[-1] = (out[-1][0], end)
        else:
            out.append((first, end))
        was = refused
    return out


def _read_tables(text, plain):
    """[(first, end)] of _table_lines in the lines of text as written, for each way a line end is read: as written (the
    pictures), a lone CR as LF (the formatter) and each line end as LF (the phone). Tables that share a line are one. The
    tables of text without the characters that the guard does not see are added: a zero-width space hides a delimiter.
    When one stands inside a run of backticks, the two readings can differ on what is code: the whole text is one table."""
    bare = "".join(c for c in text if c in "\n\t" or ord(c) in _BREAKS or not _invisible(c))  # as many lines
    found, lines = [], text.split("\n")
    if bare != text and any("```" in seen and _TICKS_RE.findall(line) != _TICKS_RE.findall(seen)
                            for line, seen in zip(lines, bare.split("\n"))):
        found.append((0, len(lines)))
    for text in dict.fromkeys((text, bare)):
        whole = text  # with its CRLF too: a "\r" left after a closing fence joins block and table
        text = text.replace("\r\n", "\n")  # as many lines
        for reading in {whole, text.replace("\r", "\n"), _flat(text)}:
            if reading == whole:
                found += _table_lines(whole, plain)
                continue
            at, owner = 0, []  # owner[n]: the line of text that line n of this reading is a part of
            for i, line in enumerate(text.split("\n")):
                owner += [i] * (reading.count("\n", at, at + len(line)) + 1)
                at += len(line) + 1
            found += [(owner[first], owner[end - 1] + 1) for first, end in _table_lines(reading, plain)]
    out = []
    for first, end in sorted(found):
        if out and first < out[-1][1]:
            out[-1] = (out[-1][0], max(end, out[-1][1]))
        else:
            out.append((first, end))
    return out


def _links(text, source=None):
    """TGLINKMARK1: text with "a (.py)" for a file name and LINK_MARK for each line, and each whole table, that the
    outbound guard still refuses (pure). Nothing inside a refused line is read; marks in a row are one. source: the reply
    as it arrived, when text is not that: a chart's fence is gone from text."""
    lines = text.split("\n")
    refused = [_refused(line) for line in lines]
    if any(bad and _stays(line) for bad, line in zip(refused, lines)):
        return text  # the guard withholds the reply
    for i, line in enumerate(lines):
        if refused[i]:
            lines[i] = _NAME_RE.sub(r"\1\2 (.\3)\4", line)
            refused[i] = _refused(lines[i])
    for first, end in _read_tables(text, _plain(text if source is None else source)):
        if any(refused[first:end]):
            if any(_card_lines(line) for line in lines[first:end]):
                return text
            refused[first:end] = [True] * (end - first)
    out = []
    for bad, line in zip(refused, lines):
        line = LINK_MARK if bad else line
        if line != LINK_MARK or out[-1:] != [line]:
            out.append(line)
    return "\n".join(out)


def card_text(text, redact):
    """PHONETOGGLE1: the text of a card in the form that may leave, or None (pure). Every line is kept and a file
    name is written "a (.py)"; the card is made with this text, so the PC and the phone show and bind the same one.

    None: held, guarded, split, a line marked as a link or drawn as a chart - he would decide what he cannot read."""
    def made(given):
        got = _call(lambda: _requests(given, "card", 1, redact))
        out = got[0].body.get("text") if type(got) is tuple and len(got) == 1 else None
        return out if type(out) is str else None

    if type(text) is not str:
        return None
    out = made(text)
    if out is None or out in (HELD_LINE, GUARD_LINE) or LINK_MARK in out.split("\n") \
            or out.count("\n") != text.count("\n") or made(out) != out:
        return None
    return out


def _torn(text):
    """True when text has a refused line and a line end that only _charts splits at: the rest of that line, or of its
    table, would pass as lines of their own."""
    text = text.replace("\r\n", "\n")
    return _flat(text) != text and any(map(_refused, text.split("\n")))


def _requests(text, key, chat_id, redact):
    """The send requests for one copy (pure), or None when the copy cannot be built.

    A flagged or unscannable text becomes HELD_LINE alone: no fragment of it leaves.
    Chart fences become CHART_LINE first, so the filter scans the final text.
    TGOUTGUARD1: when the outbound guard refuses any chunk, the whole copy is GUARD_LINE alone (never silence).
    """
    written = _call(lambda: _charts(text, _chart_text))
    clean = _clean(written, redact)
    if clean:
        text = _call(lambda: GUARD_LINE if written is not text and _torn(text) else _links(written, text))
    else:
        text = written
    if text != written:  # a name written another way can show a secret the filter did not see
        clean = _clean(text, redact)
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


def _tail(names):
    return "\nDosya: " + ", ".join(names)


def _defang(names):
    # "a.md" reads as a bare link to the outbound guard (Telegram links ".md"); "a[.]md" does not
    return [n.replace(".", "[.]") for n in names]


def _stated(names, states):
    """The names with the state label behind each workbook, or None when any state is in doubt."""
    if type(states) is not tuple or len(states) != len(names):
        return None
    if not all(type(state) is str and state in _STATE_LABELS for state in states):
        return None
    return tuple(f"{n} ({_STATE_LABELS[state]})" if n.lower().endswith(".xlsx") else n
                 for n, state in zip(names, states))


def _units(text):
    return len(text.encode("utf-16-le", "surrogatepass")) // 2  # Telegram counts offsets in UTF-16 units


def _copy(line, run):
    """TGFMT1B: the plain copy, or the same reply with its markup sent as entities when nothing is in doubt.

    PPTG1: only the first line of a failed reply's word is checked against _WORDS, because its one producer
    (LocalService.fail_word_for) puts nothing but its fixed retry line after it."""
    plain, text, names, tails = _plain_copy(line, run)
    run.shown = names  # the names this copy shows: only these files may follow it
    if line.kind != "reply" or not plain or _held(plain):  # a held or refused copy is never tried again
        return plain
    mark = _mark(line.key, text, tails, run)
    for n in range(0, len(tails), 2):  # a state line that keeps the markup out gives way to the names line
        # the line of the model gives way before the markup does; the text is scanned with and without it
        for ends in ((tuple(t + mark for t in tails[n:]) + tails[n:],) if mark else ()) + (tails[n:],):
            got = _call(lambda: _formatted(line.key, text, ends, plain, run))
            if got:
                return got
    return _marked(line.key, text, tails[0] + mark, plain, run) if mark else plain


def _mark(key, text, tails, run):
    """TGMODELLINE1: the last line naming the model that wrote this reply, or "" when unknown or flagged."""
    mark = brain_sign.sign(_call(lambda: run.models(key)))
    return "\n" + mark if mark and all(_clean(text + tail + "\n" + mark, run.redact) for tail in tails) else ""


def _marked(key, text, end, plain, run):
    """The plain copy with that line, or plain when it is refused, cut or takes one more message."""
    made = _call(lambda: _requests(text + end, key, run.chat_id, run.redact))
    if not made or len(made) != len(plain) or not str(made[-1].body.get("text")).endswith(end):
        return plain
    return made


def _card_lines(text):
    return [line for line in _flat(text).split("\n") if line.startswith(_CARD_LINE)]


def _runs(text, chars):
    """[(start, end)] of each longest run of chars in text."""
    out, i = [], 0
    while i < len(text):
        start = i
        while i < len(text) and text[i] in chars:
            i += 1
        if i > start:
            out.append((start, i))
        i += 1
    return out


def _code_spans(text):
    """[(start, end)] of the code in text by the formatter's rule (a run of backticks closes at the next run of
    its size, one or two on their own line), or None when a backtick may be no markup."""
    runs, later, closing = _runs(text, "`"), {}, {}
    for start, end in reversed(runs):
        closing[start] = later.get(end - start)
        later[end - start] = (start, end)
    spans, done, fence, flat = [], 0, False, _flat(text)
    for start, end in runs:
        if start < done:
            if fence and end - start > 2 and end < done:
                return None  # it may be the real end of the fence, or the start of another
            continue
        size, close = end - start, closing[start]
        lines = close is not None and "\n" in text[end:close[0]]
        if close is None or size < 3 and lines:
            if size > 2:
                return None  # an open fence: the formatter reads its code as markup
            continue
        if text[end:close[0]] != flat[end:close[0]]:
            return None  # a line end in the code that the formatter does not know
        done, fence = close[1], size > 2
        before, after = text[start - 1:start], text[done:done + 1]
        if before == "\\" or size == 1 and before.isalnum():
            return None  # an escaped backtick, or one inside a word
        if text[close[0] - 1].isspace() and after.isalnum():
            return None  # it opens a word: `one' and `two'
        if lines and (flat[flat.rfind("\n", 0, start) + 1:start].strip(" ")
                      or flat[flat.rfind("\n", 0, close[0]) + 1:close[0]].strip(" ")
                      or flat[done:].partition("\n")[0].strip(" ")):
            return None  # a fence not alone on its line: its word may be text, or it opens a fence in a fence
        spans.append((start, done))
    return spans


def _opens(line, start, end):
    """The marks line[start:end] when they stand where bold or italic opens, outermost first, else (); a run with
    an underscore in it is ("_",)."""
    i, run, after = start, line[start:end], line[end:end + 1]
    while i and line[i - 1] in _OPENING:
        i -= 1
    if i and not line[i - 1].isspace() and not (line[i - 1] == "|" and line.startswith("|")):
        return ()
    if not after or after.isspace() or after.isascii() and not after.isalnum() and after not in _INNER_FIRST:
        return ()
    if "_" in run:
        return ("_",)
    return {1: ("*",), 2: ("**",), 3: ("**", "*")}.get(len(run), ())


def _closes(line, start, end):
    """Whether the marks line[start:end] surely close bold or italic."""
    i, before = end, line[start - 1:start]
    if before.isspace() or before.isascii() and not before.isalnum() and before not in _INNER_LAST:
        return False
    if line[end:end + 1] in ("'", "’") and line[end + 1:end + 2].isalpha():
        return True  # a Turkish suffix: **Salih**'in
    if line[end:end + 1] in (".", "?"):  # TGFMT2: the end of a sentence, or a file name or glob that goes on
        while i < len(line) and line[i] in _SENTENCE:
            i += 1
        return ".?" not in line[end:i] and (i == len(line) or line[i].isspace())  # not *report*.???
    while i < len(line) and line[i] in _CLOSING:
        i += 1
    return i == len(line) or line[i].isspace() or line[i] == "|" and line.startswith("|")


def _sure_marks(line, base, spans):
    """The indexes in line of the stars that are surely markup, or None when an underscore stands where a mark
    opens: it may be a name (_refeed), so it is never sure. line starts at base in the text."""
    sure, opened, k = set(), [], 0
    for start, end in _runs(line, "*_"):
        while k < len(spans) and spans[k][1] <= base + start:
            k += 1
        if k < len(spans) and spans[k][0] <= base + start:
            continue  # in code: kept as written
        marks = _opens(line, start, end)
        if marks == ("_",):
            return None
        if marks:
            for mark in marks:
                if mark in [other for other, _ in opened]:
                    return set()  # nested in itself: the formatter pairs the inner two the wrong way
                opened.append((mark, start))
                start += len(mark)
        elif _closes(line, start, end):
            depth, got = len(opened), ""
            while depth and len(got) < end - start:
                depth -= 1
                got += opened[depth][0]
            if got != line[start:end]:
                continue
            for mark, at in reversed(opened[depth:]):
                inner = line[at + len(mark):start]
                # one star around no word is arithmetic: "2 *3* 4", "x *(a+b)* y"
                word = any(a.isalpha() and b.isalpha() for a, b in zip(inner, inner[1:]))
                if mark == "**" or word and inner[0] != "(":
                    sure.update(range(at, at + len(mark)), range(start, start + len(mark)))
                start += len(mark)
            del opened[depth:]
    return sure


def _only_markup_dropped(text, shown):
    """TGFMT1BFIX: whether each character the formatter took out of text is surely markup.

    The formatter also pairs stars inside words, formulas and globs (2*3*4, *.py,*.md). So each star and
    underscore that is not surely markup is swapped for a stand-in; the result must stay the same (it never is
    when the text itself has a stand-in: that one comes back as a star)."""
    spans = _code_spans(text)
    if spans is None:
        return False
    sure, base = set(), 0
    for line in _flat(text).split("\n"):
        if line.expandtabs(4).startswith("    ") and any(c in line for c in "*_`"):
            return False  # indented code: its marks are no markup
        marks = _sure_marks(line, base, spans)
        if marks is None:
            return False
        sure.update(base + i for i in marks)
        base += len(line) + 1
    again, _ = to_entities("".join(c if i in sure else _STAND_IN.get(c, c) for i, c in enumerate(text)))
    for char, stand_in in _STAND_IN.items():
        again = again.replace(stand_in, char)
    return again == shown


def _formatted(key, text, tails, plain, run):
    """The formatted requests, or None on any doubt; the filter has already passed the text as written.

    tails[0] is the "Dosya:" line that is shown ("" for none); the text must pass the filter beside every one."""
    text = _links(_charts(text, _chart_text), text).replace("\r\n", "\n").replace("\r", "\n")  # as the plain copy
    if any((_fence(line) or "`")[0] == "~" for line in _flat(text).split("\n")):
        return None  # the formatter does not know "~~~" fences and would read their code as markup
    shown, entities = to_entities(text)
    if not entities or not _only_markup_dropped(text, shown):
        return None
    if _card_lines(shown) != _card_lines(text):  # an approval card's line goes out exactly as the wire checked it
        return None
    whole = shown + tails[0]  # a file name is never read as markup
    # dropped markup can join a secret the filter did not see ("pass**word**: x"): scan what is shown
    if not all(_clean(shown + tail, run.redact) for tail in tails):
        return None
    actions = plan_mirror({"id": key, "source": "pc", "who": "jarvis", "kind": "text", "needs_you": False,
                           "text": whole, "delivered": {"pc": True}})
    total = len(actions)
    if total > len(plain):  # a padded table never makes the reply take more messages
        return None
    heads = [f"({n}/{total}) " if total > 1 else "" for n in range(1, total + 1)]
    bodies = [action["text"].removeprefix(head) for action, head in zip(actions, heads)]
    if "".join(bodies) != whole:  # the split added fence lines: the offsets no longer hold
        return None
    if not bodies[-1].endswith(tails[0]):
        return None
    out, start, placed = [], 0, 0
    for head, body in zip(heads, bodies):
        end = start + _units(body)
        mine = [dict(e, offset=e["offset"] - start + _units(head)) for e in entities
                if start <= e["offset"] and e["offset"] + e["length"] <= end]
        action = {"chat_id": run.chat_id, "kind": "text", "text": head + body, "silent": True}
        out.append(build_request(dict(action, entities=mine) if mine else action, run.chat_id))
        start, placed = end, placed + len(mine)
    if placed != len(entities):  # one crosses a cut
        return None
    return tuple(out) if all(type(request) is Request for request in out) else None


def _plain_copy(line, run):
    """(requests, text, names on it, tails) with the text as written; tails holds the shown and the raw form of
    the "Dosya:" line, the one with the states first, or "" alone.

    BRAINOUTCHIP1: a clean reply gains one last line naming the written files; a held reply, a flagged
    names line or one the outbound guard refuses leaves the reply's own copy unchanged."""
    text = _FIXED.get(line.kind, line.text)
    if line.kind == "failed" and callable(run.words):  # FAILSHOW1: the window's short word for the kept code
        word = _call(lambda: run.words(line.key))
        if type(word) is str and len(word) <= _WORD_CAP and word.partition("\n")[0] in _WORDS:
            text = word  # PPTG1: an unknown word keeps FAILED_TEXT
    plain = _requests(text, line.key, run.chat_id, run.redact)
    if line.kind != "reply" or type(text) is not str or not callable(run.names) or not plain or _held(plain):
        return plain, text, (), ("",)
    got = _call(lambda: run.names(line.key))
    named = _with_line(line.key, text, got, plain, run) if _names_ok(got) else None
    if named is None:
        return plain, text, (), ("",)
    tails = _tail(_defang(got)), _tail(got)
    # XLSXPHONE1: only a names line that passed may gain the states; a doubt about them keeps it as it is
    items = _stated(got, _call(lambda: run.states(line.key, got)))
    longer = _with_line(line.key, text, items, plain, run) if items else None
    if longer is None:
        return named, text, got, tails
    return longer, text, got, (_tail(_defang(items)), _tail(items)) + tails


def _with_line(key, text, items, plain, run):
    """The requests of text with one last line naming items, or None when it is flagged, refused or longer."""
    tail = _tail(_defang(items))
    # the "[.]" defang can hide a dotted secret (api.key=..., a JWT) from the filter: scan the raw names too
    if not _clean(text + tail, run.redact) or not _clean(text + _tail(items), run.redact):
        return None
    named = _requests(text + tail, key, run.chat_id, run.redact)
    # the names ride whole on the last message and never change how many messages the reply takes
    if (not named or _held(named) or len(named) != len(plain)
            or not str(named[-1].body.get("text")).endswith(tail)):
        return None
    return named


def _names_ok(names):
    """File names only: 1-5 short names of letters, digits and " ._-()", so no path, drive or folder part
    and no look-alike slash or colon."""
    return (type(names) is tuple and 0 < len(names) <= 5
            and all(type(n) is str and 0 < len(n) <= 100 and all(c.isalnum() or c in " ._-()" for c in n)
                    and n.strip(". ") == n for n in names))


def _swap(text, put):
    """text with put(word, source, today's text) in place of each chart and of each table too large for text (pure).

    The order is the same on every call: charts first, then tables."""
    text = _links(_charts(text, lambda source: _chart_text(source, put)), text)  # no table with a link is left
    if any((_fence(line) or "`")[0] == "~" for line in _flat(text).split("\n")):
        return text  # the table scan does not know "~~~" fences and would take their code for a table
    out, at = [], 0
    for start, (end, pre) in sorted(_tables(text).items()):
        source = text[start:end]
        if pre is None and not _card_lines(source):  # an approval card's line always stays text
            out += [text[at:start], put("tablo", source, source)]
            at = end
    return "".join(out) + text[at:]


def _pictures(line, run, base):
    """{place in _swap's order: picture} for a clean reply whose own copy is base. Nothing is sent here."""
    if run.pictures is None or line.kind != "reply" or not base or _held(base) or not _clean(line.text, run.redact):
        return {}  # the whole text as written, chart sources included, has passed the filter
    sources = []

    def note(kind, source, old):
        sources.append(source)
        return old

    _call(lambda: _swap(line.text, note))
    # a picture costs one unit like a message; what one whole step cannot pay for stays text
    picks = sources[:max(0, min(MAX_PHOTOS, run.budget - 3 - len(base)))]
    if picks and run.left < 2 + len(base) + len(picks):
        raise _Stop  # the next step has the budget: nothing is drawn or recorded now
    drawn = {n: _call(lambda: run.pictures.draw(source)) for n, source in enumerate(picks)}
    return {n: picture for n, picture in drawn.items() if type(picture) is bytes and picture}


def _told(line, run, base, sent):
    """The reply's copy with each sent picture named in its place, or base when that copy is refused or longer."""
    places = iter(range(len(line.text)))

    def put(word, _source, old):
        n = next(places)
        return f"[{word}: yukarıda, {sent.index(n) + 1}. resim]" if n in sent else old

    copy = _call(lambda: _copy(replace(line, text=_swap(line.text, put)), run))
    return copy if copy and not _held(copy) and len(copy) <= len(base) else base


def _documents(line, run, base, pictures):
    """The names whose files follow the text of this reply: () for a copy that is held, refused or shows no names."""
    if run.documents is None or line.kind != "reply" or not base or _held(base) or not _clean(line.text, run.redact):
        return ()  # the whole text as written, chart sources included, has passed the filter
    used = 2 + len(base) + len(pictures)
    # a file costs one unit like a message; what one whole step cannot pay for stays a name
    once = {}  # a file named in two letter cases is one file, as Windows compares names; its first spelling goes
    for name in run.shown:
        once.setdefault(normcase(name), name)
    files = tuple(once.values())[:max(0, run.budget - 1 - used)]
    if files and run.left < used + len(files):
        raise _Stop  # the next step has the budget: nothing is recorded or sent now
    return files


def _attempt(run, suffix, requests, line=None, pictures=None, documents=(), still=None):
    """Attempt record first, then the send, then the outcome. None when the record already existed.

    TGPHOTO1: the pictures of line go first; the first one that fails ends them, and the text says which came.
    TGDOC1: the documents go last, after the outcome is recorded, and only behind a text that arrived.
    PHONETOGGLE1: still() is asked after the record, which is a wait too; anything but True sends nothing."""
    pictures = pictures or {}
    got = run.mark("attempt:" + suffix, "attempt", 2 + len(requests or ()))
    if got == "exists":
        return None
    if got != "ok":
        raise _Stop  # no attempt record we can count on: nothing is sent
    if requests is None or still is not None and still() is not True:
        run.mark("failed:" + suffix, FAILED)
        return FAILED
    sent = []
    for n, picture in pictures.items():
        if not run.photo(picture):
            break
        sent.append(n)
    if sent:
        requests = _told(line, run, requests, sent)
    result = SENT
    for request in requests:
        result = run.send(request)
        if result != SENT:
            break
    if result != UNKNOWN:
        run.mark(result + ":" + suffix, result)
    if result == SENT:
        for name in documents:
            run.document(name)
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


def step(reply_lines, delivery_log, client, clock, settings, *, redact=None, names=None, words=None,
         pictures=None, documents=None, states=None, cards=None, models=None):
    """Send the phone copy of each reply without a delivery record, oldest first, within budget.
    words: optional reply key -> short word for a failed reply (FAILSHOW1); None keeps FAILED_TEXT.
    pictures: optional port for charts and large tables (TGPHOTO1); None keeps them text.
    documents: optional port for the files a reply names (TGDOC1); None sends the names only.
    states: optional reply key, names -> a state word per name (XLSXPHONE1); None shows the names alone.
    cards: optional port () -> [(card id, checked text, reply_markup)] of the cards to show on the phone
    (PHONETOGGLE1); each goes out once as a message of its own, after the replies. None sends none.
    models: optional reply key -> (model id, effort) of the call that wrote it (TGMODELLINE1); None adds no line."""
    return _guarded(_step, reply_lines, delivery_log, client, clock, settings, redact, names, words,
                    pictures, documents, states, cards, models)


def _cards(port, run, keys):
    """PHONETOGGLE1: yield the outcome of each open card sent now, one message with its buttons, once per card
    id (record "card:<id>"). A text the filter or the guard refuses or changes, or an odd or failing port, sends nothing.

    The port is asked again right before each send, and it reads the phone switch last: a card it no longer gives
    is not sent. Off after the attempt record: the card counts as failed and does not go out later."""
    def still():
        now = _call(port)
        return type(now) is list and card in now

    got = _call(port)  # no port: None, like a port that raises
    for card in got if type(got) is list else ():
        if type(card) is not tuple or len(card) != 3:
            continue
        card_id, text, markup = card
        if type(card_id) is not str or type(text) is not str or type(markup) is not dict:
            continue
        suffix = "card:" + card_id
        if "attempt:" + suffix in keys:
            continue
        requests = _requests(text, "card", run.chat_id, run.redact)
        # held, split or a link line marked: he would approve what he cannot read
        if not requests or requests[0].body.get("text") != text:
            continue
        if not still():  # off or decided since the port was read: no record, so the card can go out when it is on again
            continue
        request = replace(requests[0], body={**requests[0].body, "reply_markup": markup})
        result = _attempt(run, suffix, (request,), still=still)
        if result is not None:
            yield suffix, result


def _step(reply_lines, delivery_log, client, clock, settings, redact, names=None, words=None, pictures=None,
          documents=None, states=None, cards=None, models=None):
    got = _open(reply_lines, delivery_log, client, clock, settings, redact, names)
    if type(got) is Refusal:
        return got
    replies, run, keys, cap = got
    run.words, run.pictures, run.documents, run.states = words, pictures, documents, states
    run.models = models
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
            base = _copy(replies[k], run)
            drawn = _pictures(replies[k], run, base)
            result = _attempt(run, k, base, replies[k], drawn, _documents(replies[k], run, base, drawn))
            done += 1
            if result is not None:
                outcomes.append((k, result))
        outcomes += _cards(cards, run, keys)
    except _Stop:
        pass
    return StepResult(tuple(outcomes), skipped, notice, len(order) - done)


def resend(key, reply_lines, delivery_log, client, clock, settings, *, redact=None, names=None, words=None,
           pictures=None, documents=None, states=None, models=None):
    """The only way to try a reply again: a numbered new attempt, same order and words as step()."""
    return _guarded(_resend, key, reply_lines, delivery_log, client, clock, settings, redact, names, words,
                    pictures, documents, states, models)


def _resend(key, reply_lines, delivery_log, client, clock, settings, redact, names=None, words=None, pictures=None,
            documents=None, states=None, models=None):
    got = _open(reply_lines, delivery_log, client, clock, settings, redact, names)
    if type(got) is Refusal:
        return got
    replies, run, keys, _ = got
    run.words, run.pictures, run.documents, run.states = words, pictures, documents, states
    run.models = models
    if type(key) is not str or key not in replies:
        return Refusal("no_such_reply")
    n = max(_numbers(key, keys), default=0) + 1
    if len(str(n)) > _MAX_DIGITS:
        return Refusal("attempt_limit")  # status() could not see a longer attempt number
    try:
        base = _copy(replies[key], run)
        drawn = _pictures(replies[key], run, base)
        result = _attempt(run, key if n == 1 else f"{key}#{n}", base, replies[key], drawn,
                          _documents(replies[key], run, base, drawn))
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
