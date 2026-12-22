"""Haiku pre-review (PRESCREEN1): a cheap mechanical check between the deterministic precheck and
the expensive review. build() makes the request, parse() reads a strict verdict, run() sends it
inside the "prescreen" envelope. Sending is injected; this module has no network, no subprocess and
reads no environment. No public function raises; any fault is Refused / Skipped, never a gate.
"""

import fnmatch
import json
import re
import threading
from collections import Counter
from dataclasses import dataclass

MODEL = "claude-haiku-5-5"
MODEL_T2 = "claude-sonnet-5-5"  # PRESCREENSONNET1: the API Sonnet id the api lane already uses; never a Fable id
TEMPERATURE = 0
MAX_TOKENS = 1200
ENVELOPE = "prescreen"  # APIBROKER2's envelope name for the pre-review (scripts/conveyor_api.py)
PRICE_IN, PRICE_OUT = 0.10, 0.50  # USD per Mtok, the Haiku row of conveyor_api.PRICES
PRICES = {MODEL: (PRICE_IN, PRICE_OUT), MODEL_T2: (2.0, 10.0)}  # the matching rows of conveyor_api.PRICES
TIMEOUT_S = 30
CUT = "[kırpıldı]"
CAPS = {"spec": 24_000, "report": 16_000, "diff_stat": 8_000, "precheck": 8_000}
REPLY_MAX = 16_000  # a maximal valid verdict is ~5 KB; anything longer is refused unparsed
MAX_ITEMS = 12
CHECK_MAX, DETAIL_MAX = 40, 300
COUNTERS = Counter()  # the only thing this module records: calls, skipped:<reason>, tokens_in/out, usd

SYSTEM = """You are a mechanical pre-review of one software slice. You get four texts: the slice spec, the lane's report, the git diff --stat and the deterministic precheck output.
Check only these five things:
1. Each acceptance item in the spec has a named test in the report.
2. Each negative test in the spec exists in the report.
3. Every changed file in the diff stat is in the spec's owned_files. An owned file marked "(impact)" and the lane's own build/reports/<id>.md may stay unchanged; any other owned file left unchanged needs a reason line in the report (e.g. "UNTOUCHED OWNED: <path> - <why>").
4. A test durations file is present in the diff stat.
5. The report's test counts are numbers, not words.
Do not judge design, style, naming, readability or code quality. Do not suggest improvements.
Reply with JSON only: exactly one JSON object, no prose before or after it, no code fences, no comments.
Shape: {"status": "pass", "items": []} when all five checks hold, otherwise {"status": "fix", "items": [{"check": "...", "detail": "..."}]}.
"fix" needs at least one item and at most 12 items. Each item has exactly the keys "check" (at most 40 characters) and "detail" (at most 300 characters)."""

_TEMPLATE = "<spec>\n{spec}\n</spec>\n<report>\n{report}\n</report>\n<diff_stat>\n{diff_stat}\n</diff_stat>\n<precheck>\n{precheck}\n</precheck>"


@dataclass(frozen=True)
class Refused:
    reason: str


@dataclass(frozen=True)
class Skipped:
    reason: str  # one of: input, envelope, send, timeout, bad_reply, ledger


@dataclass(frozen=True)
class Request:
    model: str
    system: str
    messages: tuple  # ({"role": "user", "content": str},): the broker's text-message shape
    max_tokens: int
    temperature: int


@dataclass(frozen=True)
class Verdict:
    status: str  # "pass" | "fix"
    items: tuple  # ((check, detail), ...)


def _cut(text, cap):
    return text if len(text) <= cap else text[:cap - len(CUT)] + CUT


def model_for(tier):
    """MODEL_T2 for exactly the str "T2" (backlog.json, an outer boundary); anything else MODEL: fail cheap."""
    return MODEL_T2 if type(tier) is str and tier == "T2" else MODEL


def build(spec_text, report_text, diff_stat, precheck, model=MODEL):
    """Request for the four texts, each cut to its cap (marker included), or Refused("bad_input")."""
    texts = {"spec": spec_text, "report": report_text, "diff_stat": diff_stat, "precheck": precheck}
    if not all(type(t) is str for t in texts.values()) or type(model) is not str or model not in PRICES:
        return Refused("bad_input")
    user = _TEMPLATE.format(**{k: _cut(t, CAPS[k]) for k, t in texts.items()})
    return Request(model, SYSTEM, ({"role": "user", "content": user},), MAX_TOKENS, TEMPERATURE)


def _path(entry):
    """The path an owned or diff-stat entry names: its first token, '\\' as '/', a trailing '.,;' dropped."""
    tokens = entry.split()
    return tokens[0].replace("\\", "/").rstrip(".,;") if tokens else ""


# a slash-free token is a path only with one of these suffixes: "e.g.", "jarvis.memory", "tests.test_x" are prose
_ROOT_SUFFIXES = {"md", "py", "json", "toml", "txt", "yml", "yaml", "ps1", "psm1", "qml", "qrc", "ts", "qm", "js",
                  "mjs", "html", "css", "cfg", "ini", "sh", "bat", "cmd", "lock", "csv", "xml", "svg", "png"}


def _owned_token(tok):
    """A token of the owned text as a lower-case path pattern ('dir/' -> 'dir/*'), or "" when it is no path."""
    p = tok.replace("\\", "/").lstrip("([{<\"'`«“‘").rstrip(".,;:)]}>\"'`»”’").lower()  # a leading '.' is kept: .claude/
    while p.startswith("./"):
        p = p[2:]
    if p.endswith("/") and p.strip("/"):
        return p + "*"
    last = p.rsplit("/", 1)[-1]
    suffix = last.rsplit(".", 1)[1] if "." in last.strip(".") else ""
    if "/" in p and not p.startswith("/") and ("*" in last or suffix):
        return p  # shortcut: a directory named without its trailing '/' is not owned; write it "dir/"
    return p if "/" not in p and suffix in _ROOT_SUFFIXES else ""


# a "(...)" note; brackets inside a path ("dev/(x)/y.py", "a(1).md") are part of the path
_BRACKET = re.compile(r"(?<![/\\])\(([^()]*)\)(?!\.?\w|[/\\])")


def _impact_mark(m):
    """" (impact) " for a note with the whole item impact: "(new, impact)", never "(no impact)" or one naming a path.
    Any other note is only split off its path: "a.py(new)" is a.py."""
    items = [x.strip() for x in re.split("[,;]", m[1])]
    return " (impact) " if "impact" in items and not any(map(_owned_token, m[1].split())) else " " + m[0]


def _owned(spec_text):
    """(required, optional) from the spec's "Owned files:" line (or the indented lines under it), or None when
    there is no such list or it names no path. required is {pattern: marked "(impact)"}; every path-like token
    counts (PRESCREENIMPACT1FIX: not only the first of a comma entry). Text after "stack-only grant" is optional
    (may change, never required); text from "anything else" on is not owned."""
    lines = spec_text.splitlines()
    for i, line in enumerate(lines):
        head, sep, rest = line.strip().partition(":")
        if not sep or head.split("(")[0].strip().lower() != "owned files":
            continue
        parts = [rest] if rest.strip() else []
        for nxt in [] if parts else lines[i + 1:]:
            if not nxt.strip() or not nxt[:1].isspace():
                break
            parts.append(nxt)
        text = " ".join(parts).lower().split("anything else")[0]
        own, _, grant = text.partition("stack-only grant")
        required, last = {}, None
        for tok in _BRACKET.sub(_impact_mark, own).split():
            if tok == "(impact)" and last:
                required[last] = True
            p = _owned_token(tok)
            if p:
                required.setdefault(p, False)
                last = p
        optional = {p for p in map(_owned_token, grant.split()) if p}
        return (required, optional) if required or optional else None
    return None


def _is_report(p):
    return p.startswith("build/reports/") and p.endswith(".md")


def _owned_match(path, pattern):
    """A 'dir/*' entry owns everything below dir/; any other glob stays in its own directory ('*' never crosses '/')."""
    if pattern.endswith("/*") and "*" not in pattern[:-2]:
        return path.startswith(pattern[:-1])
    return path.count("/") == pattern.count("/") and fnmatch.fnmatchcase(path, pattern)


def _reason_paths(line):
    """The paths an "UNTOUCHED OWNED: <path>[, <path>] - <why>" line names, as _owned_token patterns: the leading run
    only. The first other word, a dash or a ": " starts the why, and "a.py - same as b.py" is no reason for b.py."""
    text = re.sub(r"\([^()]*\)", " ", line.partition("UNTOUCHED OWNED:")[2]).split("(")[0].lstrip(" *-")
    paths = set()
    for word in re.split(r"[\s,;]+", re.split(r":\s|[–—]", text)[0]):
        p = _owned_token(word)
        if p:
            paths.add(p)
        elif word not in ("and", "ve"):
            break
    return paths


def owned_check(spec_text, report_text, diff_stat):
    """Check 3 done deterministically (PRESCREENIMPACT1): a list of problems ([] when it holds), or None when
    the spec has no owned list. A changed file outside the list is a problem; an unchanged owned file is one
    unless it is marked "(impact)", is a build/reports/*.md or the report has an "UNTOUCHED OWNED:" line naming it.
    The lane report the conveyor appends to the stat ("(lane report; ...)") is never a changed-not-owned file."""
    parsed = _owned(spec_text)
    if parsed is None:
        return None
    required, optional = parsed
    # a git summary line (" 3 files changed, ...") starts with a number; a conveyor note " (...)" is dropped by _path
    changed = {_path(x) for x in diff_stat.splitlines() if _path(x) and not _path(x).isdigit()
               and not ("(lane report;" in x and _is_report(_path(x).lower()))}
    reasons = {p for x in report_text.splitlines() for p in _reason_paths(x)}
    patterns = set(required) | optional
    problems = [f"changed, not owned: {c}" for c in sorted(changed)
                if not any(_owned_match(c.lower(), p) for p in patterns)]
    for p, impact in required.items():
        if impact or _is_report(p):
            continue
        if p in reasons or any(_owned_match(c.lower(), p) for c in changed):
            continue
        problems.append(f"owned, unchanged, no UNTOUCHED OWNED line: {p}")
    return problems


def _pairs(pairs):
    keys = [k for k, _ in pairs]
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate key")
    return dict(pairs)


def _no_constant(name):
    raise ValueError("non-finite number")


def _item(x):
    if type(x) is not dict or set(x) != {"check", "detail"}:
        return None
    c, d = x["check"], x["detail"]
    if type(c) is not str or type(d) is not str or not 0 < len(c) <= CHECK_MAX or len(d) > DETAIL_MAX:
        return None
    return c, d


def parse(text):
    """Verdict from exactly one JSON object {"status", "items"}; anything else is Refused("bad_reply")."""
    bad = Refused("bad_reply")
    if type(text) is not str or len(text) > REPLY_MAX:
        return bad
    try:
        obj = json.loads(text, object_pairs_hook=_pairs, parse_constant=_no_constant)
    except (ValueError, TypeError, RecursionError):
        return bad
    if type(obj) is not dict or set(obj) != {"status", "items"} or type(obj["items"]) is not list:
        return bad
    status, raw = obj["status"], obj["items"]
    if status not in ("pass", "fix") or type(status) is not str or len(raw) > MAX_ITEMS:
        return bad
    if (status == "fix") != bool(raw):
        return bad
    items = tuple(_item(x) for x in raw)
    return bad if None in items else Verdict(status, items)


def _usd(tokens_in, tokens_out, model=MODEL):
    p_in, p_out = PRICES[model]
    return (tokens_in * p_in + tokens_out * p_out) / 1e6


def _send(send, req, timeout):
    """(reply, failure): send(req) once in a daemon thread; a hang past `timeout` is abandoned."""
    box = []

    def target():
        try:
            box.append(send(req))
        except BaseException:  # noqa: BLE001 - no traceback may reach stderr (nothing logged but counters)
            pass

    t = threading.Thread(target=target, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        return None, "timeout"
    if not box or type(box[0]) is not str:
        return None, "send"
    return box[0], ""


def _skip(reason):
    COUNTERS["skipped:" + reason] += 1
    return Skipped(reason)


def run(spec_text, report_text, diff_stat, precheck, *, send, ledger, timeout=TIMEOUT_S, model=MODEL):
    """Verdict, or Skipped(reason) whenever the pre-review cannot run cleanly: the normal review then
    runs as today. ledger.allows(ENVELOPE, worst_usd) must return True before sending;
    ledger.charge(ENVELOPE, tokens_in, tokens_out, usd) books every attempt after it."""
    req = build(spec_text, report_text, diff_stat, precheck, model)
    # bool, str, complex, nan, +-inf, 0 and anything over TIMEOUT_S are refused before any send
    if isinstance(req, Refused) or type(timeout) not in (int, float) or not 0 < timeout <= TIMEOUT_S:
        return _skip("input")
    # upper bounds, the broker's rule: a token is never less than one UTF-8 byte (request or reply)
    tokens_in = len(json.dumps([req.system, list(req.messages)]).encode("utf-8"))
    try:
        allowed = ledger.allows(ENVELOPE, _usd(tokens_in, MAX_TOKENS, req.model)) is True
    except Exception:
        allowed = False
    if not allowed:
        return _skip("envelope")
    COUNTERS["calls"] += 1
    try:
        reply, failure = _send(send, req, timeout)
    except Exception:  # noqa: BLE001 - e.g. no thread could start; the attempt is still charged below
        reply, failure = None, "send"
    # bytes >= chars, so a long reply is capped without copying it; surrogatepass: a lone surrogate counts 3 bytes
    if reply is None or len(reply) >= MAX_TOKENS:
        tokens_out = MAX_TOKENS
    else:
        tokens_out = min(len(reply.encode("utf-8", "surrogatepass")), MAX_TOKENS)
    usd = _usd(tokens_in, tokens_out, req.model)
    COUNTERS["tokens_in"] += tokens_in
    COUNTERS["tokens_out"] += tokens_out
    COUNTERS["usd"] += usd
    try:
        ledger.charge(ENVELOPE, tokens_in, tokens_out, usd)
    except Exception:
        return _skip("ledger")
    if failure:
        return _skip(failure)
    verdict = parse(reply)
    if isinstance(verdict, Refused):
        return _skip("bad_reply")
    problems = owned_check(spec_text, report_text, diff_stat)
    if problems:  # tighten only: the model may miss a file outside the owned list, it never passes one
        item = ("3. owned_files (deterministic)", _cut("; ".join(problems), DETAIL_MAX))
        return Verdict("fix", verdict.items[:MAX_ITEMS - 1] + (item,))
    return verdict


def run_tier(spec_text, report_text, diff_stat, precheck, *, tier, send, ledger, budget_error=()):
    """(result, fallback) for a slice tier (PRESCREENSONNET1). Not "T2": run() exactly as before, fallback None.
    "T2": run() on MODEL_T2; when its send raised `budget_error` (the broker's refusal: nothing was sent) it
    runs ONCE more on MODEL and fallback is the refusal's text (<= 120 chars); any other outcome is final."""
    if model_for(tier) != MODEL_T2:
        return run(spec_text, report_text, diff_stat, precheck, send=send, ledger=ledger), None
    refusals = []

    def guarded(req):
        try:
            return send(req)
        except budget_error as e:
            refusals.append(str(e)[:120])
            raise

    first = run(spec_text, report_text, diff_stat, precheck, send=guarded, ledger=ledger, model=MODEL_T2)
    if not refusals or first != Skipped("send"):
        return first, None
    return run(spec_text, report_text, diff_stat, precheck, send=send, ledger=ledger), refusals[0]
