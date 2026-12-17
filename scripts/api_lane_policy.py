"""APILANE1: the pure decision for the API overflow lane (unknown input = closed).

decide(state) -> Decision OPEN(model, effort, slice) | CLOSED(reason) | STOP(reason).
eligible(slice) -> True only for a tier T1 (class B/C) or T2 slice whose files touch no protected
or STRICT path. Pure: no I/O, no clock (today and the reading age are injected), no
network, no subprocess, no credential access. Models are an allowlist by construction:
only MODEL_SONNET, and MODEL_OPUS within OPUS_DAYS of a December 2026 credit's expiry.
K28 (Salih, 2026-12-03): from EARLY_FROM the lane may open while the subscription runs, under the
broker's daily target; a running lane stops at 2x that target.
"""

import math
import posixpath
import re
import unicodedata
from datetime import date
from typing import NamedTuple

MODEL_SONNET, MODEL_OPUS, EFFORT = "sonnet", "opus", "high"
PER_SLICE_CAP_MAX_USD = 20.0  # ON default until the 2026-12-03 review
MAX_OVERFLOW_LANES = 4  # APIPAR1 hard ceiling (Salih 16 Dec 13:34); the configured max_lanes is 1..4
SNAPSHOT_MAX_S = 14 * 86400  # APICREDIT3: a hand credit snapshot older than 14 days closes
MARGIN_SHARE, MARGIN_MIN_USD = 0.05, 2.00  # APICREDIT3: mirror of conveyor_api.margin (a test proves it)
MONTH_END_DAYS = 5  # the pre-EARLY_FROM month-end rule only
MONTH_END_LAST_DAY = date(2026, 12, 27)  # from this day the month-end/K28 open rule is inert
EARLY_FROM = date(2026, 12, 3)  # K28 (Salih, 2026-12-03): the month-end rule pulled forward
OPUS_DAYS = 3  # K28: opus only within 3 days of a December 2026 credit's expiry
KEYS = frozenset({"subscription_blocked", "ready_slices", "envelope_remaining_usd", "per_slice_cap_usd",
                  "lanes_open", "running_cost_usd", "credits", "ledger_ok", "snapshot_age_s", "today",
                  "today_spent_usd", "daily_target_usd", "max_lanes"})
CREDIT_KEYS = frozenset({"remaining_usd", "expires"})


class Decision(NamedTuple):
    kind: str  # "OPEN" | "CLOSED" | "STOP"
    reason: str = ""
    model: str = ""
    effort: str = ""
    slice_id: str = ""


def margin(left):
    """max(5% of the credit total, 2.00 USD), taken off before any comparison."""
    return max(MARGIN_SHARE * left, MARGIN_MIN_USD)


def closed(reason):
    return Decision("CLOSED", reason)


def stop(reason):
    return Decision("STOP", reason)


# --- protected set: mirror of scripts/conveyor.py (importing it would load subprocess/socket);
# tests/test_api_lane_policy.py proves the mirror agrees with the conveyor on a path corpus.
PROTECTED_DIRS = (".github/workflows/", ".claude/")
PROTECTED_FILES = {"scripts/test_parallel.py", "scripts/ci.ps1", "scripts/quality.ps1", "scripts/conveyor.py"}
ALIAS_DIRS = (".claude", ".github", "workflows", "data", ".jarvis")
WIN_DEVICES = {"con", "prn", "aux", "nul", "conin$", "conout$", *(f"{d}{i}" for d in ("com", "lpt") for i in range(1, 10))}
CODEX_VETO = ("scripts/", ".claude/", ".github/", "data/")
# the conveyor's R1 security list (GRANT_DENY), lowercase substrings
GRANT_DENY = ("policy", "approv", "authori", "auth", "credential", "secret", "redact", "token",
              "password", "api_key", "apikey", "memory.py", "schema", "trusted_exec", "conveyor",
              "push", "release", "uv.lock", ".env", "scripts/", ".github/", ".claude/", "build/",
              "data/")
SKIPLIST_RE = re.compile(r"(skip|allow)[_-]?list|load[_-]?sensitive", re.I)
GRANT_PATH_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]*")  # conveyor grant gate: a file, never a folder
ID_RE = re.compile(r"[A-Za-z0-9_-]+")  # conveyor slice id
SLICE_ID_RE = re.compile(r"[A-Z][A-Z0-9-]{0,63}")  # fullmatch only; ids whose bookkeeping files are exempt
# APILANET2 (Salih 2026-12-03): security/approval/keys/conveyor-core files never run off-subscription, any tier.
# Regexes fullmatched on the lowercased path; ".*" also crosses "/" (a folder entry covers its whole subtree).
STRICT = (r"scripts/conveyor.*\.py", r"scripts/api_lane_policy\.py", r"scripts/conveyor_api\.py", r"scripts/orchbot\.py",
          r"jarvis/n6_gate\.py", r"jarvis/dora_screen\.py", r"jarvis/brain_port\.py", r"jarvis/brain_runtime\.py",
          r"jarvis/brain_session\.py", r"jarvis/risk_table\.py", r"jarvis/card_grant\.py", r"jarvis/phone_approve\.py",
          r"jarvis/workers/.*", r".*key.*", r".*credential.*", r".*approv.*", r".*claude\.md", r".*lane_rules.*",
          r"\.claude/.*", r"tests/test_load_sensitive\.py")
STRICT_RE = re.compile("(?s)" + "|".join(STRICT))
# mirror of conveyor INT_RE / CDX_DRY_RE: review and integration slices are refused at launch, so never eligible
REVIEW_ID_RE = re.compile(r"(?i)^int(?![a-z])|CDX|DRY|CLREV")


def strict(p):
    """True when p matches STRICT (non-str = strict); "a//b" and "a/./b" are normalized first."""
    return type(p) is not str or bool(STRICT_RE.fullmatch(posixpath.normpath(p.replace("\\", "/")).lower()))


def _hidden_char(ch):
    o = ord(ch)
    return (unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp") or o in (0x34F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x3164, 0xFFA0)
            or 0x180B <= o <= 0x180F or 0xFE00 <= o <= 0xFE0F or 0xE0000 <= o <= 0xE0FFF)


def _alias_suspect(p):
    if re.match(r"[\\/]{2}", p):
        return "UNC or device path"
    for c in re.split(r"[\\/]", p):
        n = unicodedata.normalize("NFKC", c).casefold()
        if re.search(r"~\d", c):
            return f"8.3 short name {c!r}"
        if ":" in c:
            return f"stream or drive {c!r}"
        if c.endswith(".") or c[-1:].isspace():
            return f"Win32-trimmed name {c!r}"
        if any(_hidden_char(ch) for ch in c):
            return f"hidden character in {c!r}"
        if n.split(".")[0].rstrip(" ") in WIN_DEVICES:
            return f"reserved device name {c!r}"
        if not c.isascii() and any(n == d or (len(n) == len(d) and all(not a.isascii() or a == b for a, b in zip(n, d)))
                                   for d in ALIAS_DIRS):
            return f"look-alike of a protected dir {c!r}"
    return None


def protected_path(p):
    if _alias_suspect(p):
        return True
    p = p.replace("\\", "/").lower()
    base = p.rsplit("/", 1)[-1]
    return (base == "uv.lock" or base.startswith(".env") or p.startswith(("data/", "dev/dashboard/"))
            or p.startswith(PROTECTED_DIRS) or "/.jarvis/" in "/" + p
            or any(s.startswith("riot") for s in p.split("/"))
            or base.endswith((".pem", ".key", ".p12", ".pfx", ".crt", ".cer", ".db", ".sqlite", ".sqlite3")))


def codex_veto(p):
    q = posixpath.normpath(p.replace("\\", "/").strip()).lower() if isinstance(p, str) and p.strip() else ""
    base = q.rsplit("/", 1)[-1]
    return (q in ("", ".", "..") or any(c in q for c in "*?[~") or ":" in q or q.startswith(("/", "../"))
            or any(s.endswith((".", " ")) for s in q.split("/"))
            or (q + "/").startswith(CODEX_VETO) or base in ("claude.md", "agents.md") or protected_path(q))


def protected(p):
    """The API lane's protected set: the conveyor's codex veto (covers protected_path, PROTECTED_DIRS,
    PROTECTED_FILES via scripts/) plus its skip/allow/load-sensitive list names, and stricter than the
    conveyor where it normalizes silently: padded names, backslashes and a bare .jarvis segment, plus
    the R1 security list (GRANT_DENY) and any non-ASCII path (homoglyphs of R1 words).
    Non-str (exact type) = protected."""
    if type(p) is not str or p != p.strip() or "\\" in p or not p.isascii():
        return True
    if not GRANT_PATH_RE.fullmatch(p) or ".." in p.split("/") or "." not in p.rsplit("/", 1)[-1].strip("."):
        return True  # a folder or extensionless name would cover the R1 files in it (conveyor grant gate)
    return (codex_veto(p) or bool(SKIPLIST_RE.search(p)) or ".jarvis" in p.casefold().split("/")
            or any(d in p.lower() for d in GRANT_DENY))


def eligible(s):
    """True only for a dict slice with tier exactly T1, a non-empty list of str files (conveyor key
    "files", plus "owned_files" if given) touching nothing protected, and class B or C (the classes
    Conveyor.route sends off-subscription; absent = unmarked = not eligible). Exact built-in types only.
    APIELIGIBLE1: the slice's own scripts/test_durations.d/<id>.json and build/reports/<id>.md (exact
    strings, id matching SLICE_ID_RE, report path not codex-vetoed) are bookkeeping and exempt; at least one
    other file is still required.
    APILANET2: tier T2 too, with no class mark needed (absent or A/B/C; anything else closes), unless the id
    is not a conveyor id (ID_RE) or is a review/integration id (REVIEW_ID_RE, refused at launch). Any tier: no non-bookkeeping file in STRICT.
    APIGUARD1 (K219 routing rule, ÖN K250-2): fail closed - (1) "api_ok" must be exactly True (absent, None,
    "true", 1, ... = not eligible); (2) no non-bookkeeping file under jarvis/face/ and no .qml or .js file under
    jarvis/ (case-insensitive, backslashes unified, normpath'd as strict() does), even with api_ok True."""
    if type(s) is not dict or type(s.get("tier")) is not str or s["tier"] not in ("T1", "T2"):
        return False
    if s.get("api_ok") is not True:  # APIGUARD1 (K219/K250): absent no longer admits
        return False
    files = []
    for key in ("files", "owned_files"):
        v = s.get(key, [])
        if type(v) is not list:
            return False
        files += v
    cls = s.get("class")
    sid = s.get("id")
    if s["tier"] == "T1":
        if type(cls) is not str or cls not in ("B", "C"):
            return False
    elif ("class" in s and (type(cls) is not str or cls not in ("A", "B", "C"))) or type(sid) is not str \
            or len(sid) > 64 or not ID_RE.fullmatch(sid) or REVIEW_ID_RE.search(sid):  # 64: conveyor_api CUSTOM_ID_RE
        return False
    rep = f"build/reports/{sid}.md" if type(sid) is str and SLICE_ID_RE.fullmatch(sid) else ""
    # APIELIGIBLE1FIX: an id whose report name the codex veto refuses (CON, NUL, CLAUDE, AGENTS, ...) exempts nothing
    own = (f"scripts/test_durations.d/{sid}.json", rep) if rep and not codex_veto(rep) else ()
    rest = [f for f in files if not (type(f) is str and f in own)]  # exact str: no __eq__ spoofing
    return bool(rest) and not any(protected(f) or strict(f) or _face_owner(f) for f in rest)


def _face_owner(p):
    """APIGUARD1 (K219): a window-layer file (under jarvis/face/, or .qml/.js under jarvis/); non-str = True."""
    if type(p) is not str:
        return True
    q = posixpath.normpath(p.replace("\\", "/")).lower()
    return q.startswith("jarvis/face/") or (q.startswith("jarvis/") and q.endswith((".qml", ".js")))


EPOCH = date(2026, 11, 26)  # the rule was approved on this day; an earlier "today" means the clock went back


def _num(x):
    """A finite non-negative number as float, else None (bool, subclass, str, None, NaN, inf, -0.0, huge int)."""
    if type(x) not in (int, float):
        return None
    try:
        f = float(x)
    except OverflowError:
        return None
    return f if math.isfinite(f) and f >= 0 and math.copysign(1.0, f) > 0 else None


def _credits(v):
    if type(v) is not list:
        return None
    out = []
    for c in v:
        if type(c) is not dict or set(c) != CREDIT_KEYS or type(c["expires"]) is not date:
            return None
        r = _num(c["remaining_usd"])
        if r is None:
            return None
        out.append((r, c["expires"]))
    return out


def month_end(credits, today, margin):
    """December 2026 only: a lot expiring within MONTH_END_DAYS with more than the margin left.
    Inert after MONTH_END_LAST_DAY."""
    return today <= MONTH_END_LAST_DAY and any(
        exp.year == 2026 and exp.month == 12 and 0 <= (exp - today).days <= MONTH_END_DAYS and left > margin
        for left, exp in credits)


def early_window(credits, today, margin):
    """K28: from EARLY_FROM until before MONTH_END_LAST_DAY, an unexpired December 2026 lot with more than
    the margin left (the same per-lot cap margin as month_end and opus_ok)."""
    return EARLY_FROM <= today < MONTH_END_LAST_DAY and any(
        exp.year == 2026 and exp.month == 12 and exp >= today and left > margin for left, exp in credits)


def opus_ok(credits, today, margin):
    """K28: a December 2026 credit expiring within OPUS_DAYS with more than the margin left."""
    return any(exp.year == 2026 and exp.month == 12 and 0 <= (exp - today).days <= OPUS_DAYS and left > margin
               for left, exp in credits)


HOLD = "overflow lane already open"


def max_lanes(v):
    """APIPAR1: the configured lane count is an exact int 1..MAX_OVERFLOW_LANES; anything else (bool too) is 1."""
    return v if type(v) is int and 1 <= v <= MAX_OVERFLOW_LANES else 1


def decide(state):
    """Unknown input = CLOSED while no overflow lane runs; once lanes_open is anything but exact int 0
    (a lane runs, or the count is unreadable) every unknown/clock-backwards/error result is STOP."""
    try:
        d = _decide(state)
    except Exception:  # never raise into the caller
        d = closed("internal error")
    try:
        lanes = state.get("lanes_open") if type(state) is dict else None
    except Exception:  # a hostile key can raise on lookup: unreadable count
        lanes = None
    if d.kind == "CLOSED" and d.reason != HOLD and not (type(lanes) is int and lanes == 0):
        return stop(d.reason)
    return d


def is_api_first(s):
    """APIFIRST1: the backlog key "api_first" is exactly the bool True (False, 1, "true", ... are not)."""
    try:
        v = s.get("api_first") if type(s) is dict else None
    except Exception:  # a hostile key can raise on lookup
        return False
    return type(v) is bool and v is True


def _decide(st):
    if type(st) is not dict or set(st) != KEYS:
        return closed("unknown state shape")
    quota, today = st["subscription_blocked"], st["today"]
    if type(quota) is not str or quota not in ("yes", "no", "unknown"):
        return closed("quota line unreadable")
    if type(today) is not date:
        return closed("today unreadable")
    if today < EPOCH:
        return closed("clock went backwards")
    age = st["snapshot_age_s"]
    if type(age) in (int, float) and age < 0:
        return closed("clock went backwards")
    if st["ledger_ok"] is not True:  # APICREDIT3: freshness comes from a readable ledger
        return closed("ledger unreadable")
    age, env, cap, cost, spent, target = (_num(st[k]) for k in (
        "snapshot_age_s", "envelope_remaining_usd", "per_slice_cap_usd", "running_cost_usd", "today_spent_usd",
        "daily_target_usd"))
    lanes = st["lanes_open"]
    credits = _credits(st["credits"])
    slices = st["ready_slices"]
    if None in (age, env, cap, cost, spent, target) or credits is None:
        return closed("number or credit unreadable")
    if type(lanes) is not int or _num(lanes) is None:
        return closed("lane count unreadable")
    if not 0 < cap <= PER_SLICE_CAP_MAX_USD:
        return closed("per-slice cap out of range")
    if type(slices) is not list:
        return closed("ready slices unreadable")
    old = age > SNAPSHOT_MAX_S
    usable = sum(left for left, exp in credits if exp >= today)
    usable -= margin(usable)
    if cost >= cap:  # spend at the cap never (re)opens, whatever the lane count says
        return stop("per-slice cap reached")
    no = closed
    if lanes > 0:  # an overflow lane is running: STOP, hold, or (APIPAR1, below max_lanes) one more OPEN
        if lanes > MAX_OVERFLOW_LANES or lanes > max_lanes(st["max_lanes"]):  # max 1: identical to main
            return stop("too many overflow lanes")
        if env <= 0:
            return stop("envelope exhausted")
        if usable <= 0:
            return stop("credit exhausted")
        if old:
            return stop("credit snapshot older than 14 days")
        if spent >= 2 * target:  # K28: past 1x only blocks the next OPEN; the running slice finishes
            return stop("daily stop: 2x target")
        if lanes >= max_lanes(st["max_lanes"]):
            return closed(HOLD)
        no = lambda _why: closed(HOLD)  # noqa: E731 - a closed open path must never STOP the running lanes
    if old:
        return no("credit snapshot older than 14 days")
    need = (lanes + 1) * cap  # APIPAR1FIX: each running lane may still spend its full cap, unbooked
    if env < need:
        return no("envelope below per-slice cap")
    if usable < need:
        return no("credit below per-slice cap")
    ready = [s for s in slices if eligible(s) and type(s.get("id")) is str and ID_RE.fullmatch(s["id"])]
    if not ready:
        return no("no eligible slice")
    ready.sort(key=lambda s: not is_api_first(s))  # APIFIRST1: api_first first; sort is stable
    late = early_window(credits, today, cap) if today >= EARLY_FROM else month_end(credits, today, cap)
    if quota == "unknown":
        return no("quota line unknown")
    if quota == "no" and not late:
        return no("subscription running")
    if not target > 0 or spent >= target:
        return no("daily target reached")
    s = ready[0]
    asks_opus = type(s.get("model")) is str and s["model"] == MODEL_OPUS
    model = MODEL_OPUS if asks_opus and opus_ok(credits, today, cap) else MODEL_SONNET
    return Decision("OPEN", "", model, EFFORT, s["id"])
