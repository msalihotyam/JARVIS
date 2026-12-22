"""Acceptance jobs for computer-use trials: a pure, fail-closed loader.

Reads dev/cuse/jobs.json (or the path it is given) and the task catalog, and
returns frozen Job records or a typed Refused. Stdlib only; it reads those two
files and nothing else, and never raises.
"""

import json
import re
from dataclasses import dataclass
from pathlib import Path

MAX_BYTES = 64 * 1024
MAX_TEXT = 200
MAX_TITLE = 80
MAX_ID = 48
METHOD = "reread_after_action"
TRIAL = "%USERPROFILE%\\Documents\\jarvis-cuse-trial"
PARENT = "%USERPROFILE%\\Documents"
DEFAULT_CATALOG = Path(__file__).resolve().parents[1] / "dev" / "cuse" / "catalog.json"

TOP_KEYS = frozenset({"version", "jobs"})
JOB_KEYS = frozenset({"id", "target_window", "end_state", "verify"})
WINDOW_KEYS = frozenset({"app", "title_pattern"})
VERIFY_KEYS = frozenset({"method", "kind", "target", "expect"})
CATALOG_VERIFY_KEYS = ("kind", "target", "expect")

# Same rules as the catalog's own validator: ASCII allowlist, clean segments.
ID_RE = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*")
TEXT_RE = re.compile(r"[A-Za-z0-9 .,:;'%\\+*=()_-]+")
SEGMENT_RE = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_. -]*")
DEVICE_RE = re.compile(r"(?:con|prn|aux|nul|com\d|lpt\d)(?:\..*)?", re.IGNORECASE)
PATHLIKE_RE = re.compile(r"\\|%[^%\s]+%|(?:^|[^A-Za-z])[A-Za-z]:")
FORBIDDEN = re.compile(
    r"\b(?:pass[ ._-]?w|credential|log[ ._-]?(?:in|on)|sign[ ._-]?(?:in|on|up)|token"
    r"|api[ ._-]?key|otp|2[ ._-]?fa|pay|card|credit|bank|iban|check[ ._-]?out|purchas|buy"
    r"|wallet|sifre|parola|odeme|kredi|kart|satin)",
    re.IGNORECASE,
)
PROTECTED = re.compile(r"jarvis\.db|\.jarvis|\.env|(?:^|\\)data\\", re.IGNORECASE)
# The Dora apps are never a target; any "dora" anywhere refuses (fail closed).
DORA = re.compile(r"dora", re.IGNORECASE)


@dataclass(frozen=True)
class TargetWindow:
    app: str
    title_pattern: str


@dataclass(frozen=True)
class Verify:
    method: str
    kind: str
    target: str
    expect: str


@dataclass(frozen=True)
class Job:
    id: str
    target_window: TargetWindow
    end_state: str
    verify: Verify


@dataclass(frozen=True)
class Refused:
    reason: str


class _Stop(Exception):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def _pairs(pairs):
    keys = [key for key, _ in pairs]
    if len(keys) != len(set(keys)):
        raise _Stop("dup_key")
    return dict(pairs)


def _no_number(text):
    raise _Stop("bad_json")


def _read(path, prefix):
    """Strict byte-level JSON read, size-capped before parsing."""
    if hasattr(path, "__index__"):  # int / bool: open() would take it as a file descriptor
        raise _Stop(prefix + "read_error")
    try:
        with open(path, "rb") as fh:
            raw = fh.read(MAX_BYTES + 1)
    except FileNotFoundError:
        raise _Stop(prefix + "missing")
    except (OSError, TypeError, ValueError):
        raise _Stop(prefix + "read_error")
    if len(raw) > MAX_BYTES:
        raise _Stop(prefix + "too_big")
    if raw.startswith(b"\xef\xbb\xbf"):
        raise _Stop(prefix + "bom")
    try:
        text = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        raise _Stop(prefix + "bad_utf8")
    try:
        return json.loads(
            text, object_pairs_hook=_pairs, parse_float=_no_number, parse_constant=_no_number
        )
    except _Stop as stop:
        raise _Stop(prefix + stop.reason)
    except (ValueError, RecursionError):
        raise _Stop(prefix + "bad_json")


def _in_trial(path):
    if path == TRIAL:
        return True
    if not path.startswith(TRIAL + "\\"):
        return False
    for seg in path[len(TRIAL) + 1:].split("\\"):
        if not SEGMENT_RE.fullmatch(seg) or seg[-1] in ". " or DEVICE_RE.fullmatch(seg):
            return False
    return True


def _text(value, limit, parent_ok):
    if len(value) > limit:
        raise _Stop("too_long")
    if not TEXT_RE.fullmatch(value) or value != value.strip():
        raise _Stop("bad_text")
    if DORA.search(value):
        raise _Stop("dora")
    if FORBIDDEN.search(value) or PROTECTED.search(value):
        raise _Stop("forbidden")
    tokens = value.split()
    for k, token in enumerate(tokens):
        if PATHLIKE_RE.search(token):
            path = token.rstrip(",;)")
            path = path[:-1] if k == len(tokens) - 1 and path.endswith(".") else path
            if path == PARENT and not parent_ok:
                raise _Stop("parent_not_allowed")
            if not (_in_trial(path) or (parent_ok and path == PARENT)):
                raise _Stop("outside_trial")


def _obj(value, keys):
    if type(value) is not dict:
        raise _Stop("bad_type")
    if set(value) != keys:
        raise _Stop("fields")
    return value


def _catalog(path):
    """Catalog tasks as (id, app, (kind, target, expect)) in file order."""
    doc = _read(path, "catalog_")
    tasks = doc.get("tasks") if type(doc) is dict else None
    if type(tasks) is not list or not tasks:
        raise _Stop("catalog_shape")
    out = []
    for task in tasks:
        verify = task.get("verify") if type(task) is dict else None
        if type(verify) is not dict:
            raise _Stop("catalog_shape")
        fields = (task.get("id"), task.get("app")) + tuple(verify.get(k) for k in CATALOG_VERIFY_KEYS)
        if any(type(f) is not str for f in fields):
            raise _Stop("catalog_shape")
        out.append((fields[0], fields[1], fields[2:]))
    return out


def _job(raw, catalog, last):
    _obj(raw, JOB_KEYS)
    window = _obj(raw["target_window"], WINDOW_KEYS)
    verify = _obj(raw["verify"], VERIFY_KEYS)
    job_id, end_state = raw["id"], raw["end_state"]
    if type(job_id) is not str or type(end_state) is not str:
        raise _Stop("bad_type")
    if any(type(v) is not str for v in tuple(window.values()) + tuple(verify.values())):
        raise _Stop("bad_type")
    if len(job_id) > MAX_ID or not ID_RE.fullmatch(job_id):
        raise _Stop("bad_id")
    if verify["method"] != METHOD:
        raise _Stop("bad_method")
    parent_ok = job_id == catalog[0][0]  # only the first task may name the parent folder
    _text(window["app"], MAX_TITLE, False)
    _text(window["title_pattern"], MAX_TITLE, False)
    if PATHLIKE_RE.search(window["title_pattern"]):
        raise _Stop("bad_text")  # a title pattern is a plain substring, never a path
    _text(end_state, MAX_TEXT, parent_ok)
    _text(verify["target"], MAX_TEXT, parent_ok)
    _text(verify["expect"], MAX_TEXT, parent_ok)
    index = next((i for i, task in enumerate(catalog) if task[0] == job_id), None)
    if index is None:
        raise _Stop("not_in_catalog")
    if index <= last:
        raise _Stop("order")
    _, app, expected = catalog[index]
    if window["app"] != app:
        raise _Stop("app_mismatch")
    if tuple(verify[k] for k in CATALOG_VERIFY_KEYS) != expected:
        raise _Stop("verify_mismatch")
    job = Job(
        job_id,
        TargetWindow(window["app"], window["title_pattern"]),
        end_state,
        Verify(verify["method"], verify["kind"], verify["target"], verify["expect"]),
    )
    return job, index


def _load(path, catalog_path):
    doc = _read(path, "")
    if type(doc) is not dict:
        raise _Stop("bad_type")
    if set(doc) != TOP_KEYS:
        raise _Stop("fields")
    if type(doc["version"]) is not int:
        raise _Stop("bad_type")
    if doc["version"] != 1:
        raise _Stop("bad_version")
    if type(doc["jobs"]) is not list:
        raise _Stop("bad_type")
    if not doc["jobs"]:
        raise _Stop("empty")
    catalog = _catalog(catalog_path)
    jobs, last = [], -1
    for raw in doc["jobs"]:
        job, last = _job(raw, catalog, last)
        jobs.append(job)
    return tuple(jobs)


def read_jobs(path, catalog_path=DEFAULT_CATALOG):
    """tuple[Job, ...] when every job passes, else Refused(reason code); never raises."""
    try:
        return _load(path, catalog_path)
    except _Stop as stop:
        return Refused(stop.reason)
    except Exception:  # backstop: a refusal, never a raise
        return Refused("internal")
