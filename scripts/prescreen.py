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
MODEL_T2 = "claude-sonnet-5-6"  # PRESCREENSONNET1: the API Sonnet id the api lane already uses; never a Fable id
TEMPERATURE = 0
MAX_TOKENS = 1200
ENVELOPE = "prescreen"  # APIBROKER2's envelope name for the pre-review (scripts/conveyor_api.py)
PRICE_IN, PRICE_OUT = 0.10, 0.50  # USD per Mtok, the Haiku row of conveyor_api.PRICES
PRICES = {MODEL: (PRICE_IN, PRICE_OUT), MODEL_T2: (2.0, 10.0)}  # the matching rows of conveyor_api.PRICES
TIMEOUT_S = 30
CUT = "[kırpıldı]"
CAPS = {"spec": 24_000, "report": 16_000, "diff_stat": 8_000, "precheck": 8_000}
REPLY_MAX = 16_000  # a maximal valid verdict is ~7 KB; anything longer is refused unparsed
MAX_ITEMS = 12
CHECK_MAX, DETAIL_MAX, FILE_MAX = 40, 300, 200
FILE_RE = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*")  # PRESREPORT2: relative; no drive letter, backslash, blank or brace
COUNTERS = Counter()  # the only thing this module records: calls, skipped:<reason>, tokens_in/out, usd

SYSTEM = """You are a mechanical pre-review of one software slice. You get four texts: the slice spec, the lane's report, the git diff --stat and the deterministic precheck output.
Check only these five things:
1. Each acceptance item in the spec has a named test in the report.
2. Each negative test in the spec exists in the report.
3. Every changed file in the diff stat is in the spec's owned_files; a test durations file and a file under build/reports/ are always allowed. An owned file that did not change is not a problem and needs no reason.
4. A test durations file is present in the diff stat.
5. The report's test counts are numbers, not words.
Do not judge design, style, naming, readability or code quality. Do not suggest improvements.
Reply with JSON only: exactly one JSON object, no prose before or after it, no code fences, no comments.
Shape: {"status": "pass", "items": []} when all five checks hold, otherwise {"status": "fix", "items": [{"check": "...", "detail": "..."}]}.
"fix" needs at least one item and at most 12 items. Each item has exactly the keys "check" (at most 40 characters) and "detail" (at most 300 characters), plus optionally the key "file": the repo-relative path, with forward slashes, of the one file the item is about. Leave "file" out when the item is about no single file."""

# for a slice whose owned files owned_check() decides: SYSTEM without check 3; the other checks keep their numbers
SYSTEM_NO_OWNED = "\n".join(line for line in SYSTEM.split("\n") if not line.startswith("3. ")).replace(
    "these five things", "these four things").replace("all five checks", "all four checks")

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
    items: tuple  # ((check, detail) or (check, detail, file), ...): the third only for a usable "file" (_item)


def _cut(text, cap):
    return text if len(text) <= cap else text[:cap - len(CUT)] + CUT


def model_for(tier):
    """MODEL_T2 for exactly the str "T2" (backlog.json, an outer boundary); anything else MODEL: fail cheap."""
    return MODEL_T2 if type(tier) is str and tier == "T2" else MODEL


def build(spec_text, report_text, diff_stat, precheck, model=MODEL, ask_owned=True):
    """Request for the four texts, each cut to its cap (marker included), or Refused("bad_input").
    Only ask_owned=False leaves out check 3 (owned files)."""
    texts = {"spec": spec_text, "report": report_text, "diff_stat": diff_stat, "precheck": precheck}
    if not all(type(t) is str for t in texts.values()) or type(model) is not str or model not in PRICES:
        return Refused("bad_input")
    user = _TEMPLATE.format(**{k: _cut(t, CAPS[k]) for k, t in texts.items()})
    system = SYSTEM_NO_OWNED if ask_owned is False else SYSTEM
    return Request(model, system, ({"role": "user", "content": user},), MAX_TOKENS, TEMPERATURE)


def _path(entry):
    """The path a diff-stat line names: its first token, '\\' as '/', a trailing '.,;' dropped."""
    tokens = entry.split()
    return tokens[0].replace("\\", "/").rstrip(".,;") if tokens else ""


def owned_check(files, diff_stat):
    """Check 3 done deterministically: ["changed, not owned: <path>", ...] for the changed files that no entry of
    `files` (the backlog row's "files" list) covers, or None when that list or the diff stat is unusable: it never
    guesses. An entry is an exact path; "dir/" and globs own the files under them ('*' crosses '/'). A durations
    file and anything under build/reports/ are always allowed; an owned file that did not change is no problem."""
    if type(diff_stat) is not str or type(files) is not list or not all(type(f) is str for f in files):
        return None
    owned = [f.strip().replace("\\", "/").removeprefix("./").lower() for f in files if f.strip()]
    if not owned:
        return None
    globs = [f + "*" if f.endswith("/") else f for f in (*owned, "scripts/test_durations.d/", "build/reports/")
             if f.endswith("/") or "*" in f]
    # a git summary line (" 3 files changed, ...") starts with a number
    changed = {p for p in map(_path, diff_stat.splitlines()) if p and not p.isdigit()}
    return [f"changed, not owned: {c}" for c in sorted(changed)
            if c.lower() not in owned and not any(fnmatch.fnmatchcase(c.lower(), g) for g in globs)]


def _pairs(pairs):
    keys = [k for k, _ in pairs]
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate key")
    return dict(pairs)


def _no_constant(name):
    raise ValueError("non-finite number")


def _item(x):
    """(check, detail), with the file as a third entry when "file" is a usable path; None for a bad item.
    PRESREPORT2: a missing or strange "file" is no file, never a bad reply: the verdict must still count."""
    if type(x) is not dict or set(x) - {"file"} != {"check", "detail"}:
        return None
    c, d = x["check"], x["detail"]
    if type(c) is not str or type(d) is not str or not 0 < len(c) <= CHECK_MAX or len(d) > DETAIL_MAX:
        return None
    f = x.get("file")
    if type(f) is not str or len(f) > FILE_MAX or ".." in f or not FILE_RE.fullmatch(f):
        return c, d
    return c, d, f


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


def run(spec_text, report_text, diff_stat, precheck, *, send, ledger, timeout=TIMEOUT_S, model=MODEL,
        ask_owned=True):
    """Verdict, or Skipped(reason) whenever the pre-review cannot run cleanly: the normal review then
    runs as today. ledger.allows(ENVELOPE, worst_usd) must return True before sending;
    ledger.charge(ENVELOPE, tokens_in, tokens_out, usd) books every attempt after it. ask_owned: see build()."""
    req = build(spec_text, report_text, diff_stat, precheck, model, ask_owned)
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
    return verdict


def _tighten(result, problems):
    """`result`, or a "fix" when owned_check found `problems`. Tighten only; a Skipped stays Skipped."""
    if not problems or not isinstance(result, Verdict):
        return result
    item = ("3. owned_files (deterministic)", _cut("; ".join(problems), DETAIL_MAX))
    return Verdict("fix", result.items[:MAX_ITEMS - 1] + (item,))


def run_tier(spec_text, report_text, diff_stat, precheck, *, tier, send, ledger, budget_error=(), files=None):
    """(result, fallback) for a slice tier (PRESCREENSONNET1). Not "T2": run() exactly as before, fallback None.
    "T2": run() on MODEL_T2; when its send raised `budget_error` (the broker's refusal: nothing was sent) it
    runs ONCE more on MODEL and fallback is the refusal's text (<= 120 chars); any other outcome is final.
    `files` is the backlog row's "files" list: a changed file outside it turns the verdict into "fix", and the
    model is asked about owned files only when that list cannot decide it."""
    problems = owned_check(files, diff_stat)
    texts, ask = (spec_text, report_text, diff_stat, precheck), problems is None
    if model_for(tier) != MODEL_T2:
        return _tighten(run(*texts, send=send, ledger=ledger, ask_owned=ask), problems), None
    refusals = []

    def guarded(req):
        try:
            return send(req)
        except budget_error as e:
            refusals.append(str(e)[:120])
            raise

    first = run(*texts, send=guarded, ledger=ledger, model=MODEL_T2, ask_owned=ask)
    if not refusals or first != Skipped("send"):
        return _tighten(first, problems), None
    second = run(*texts, send=send, ledger=ledger, ask_owned=ask)
    return _tighten(second, problems), refusals[0]
