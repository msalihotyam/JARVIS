"""G22 CI watch decision: one run's shard results against the KNOWN-RED list.

Pure: the decision depends only on the arguments; it never guesses.
"""

import re
from dataclasses import dataclass

MAX_SHARDS = 64
MAX_FAILED = 2000
MAX_KNOWN_RED = 200
STATUSES = ("pass", "fail", "cancelled", "missing")
_SHARD_KEYS = {"id", "status", "failed"}
_TEST_ID = re.compile(r"[A-Za-z0-9_.:\[\]/-]{1,200}")
# shortcut: k and n capped at 4 digits (anything longer is "shape"); enough for MAX_SHARDS.
_SHARD_ID = re.compile(r"([1-9][0-9]{0,3})/([1-9][0-9]{0,3})")
_INF = float("inf")


@dataclass(frozen=True)
class Decision:
    kind: str
    new_failures: tuple
    known_failures: tuple
    expired: tuple
    problems: tuple


def _is_int(value):
    return type(value) is int


def _is_finite(value):
    if _is_int(value):
        return True
    return type(value) is float and value == value and value not in (_INF, -_INF)


def _exact_keys(value, names):
    """Exact dict with exactly these exact-str keys; key type is checked before any key compare or lookup."""
    return type(value) is dict and all(type(k) is str for k in value) and value.keys() == names


def _is_test_id(value):
    return type(value) is str and len(value) <= 200 and _TEST_ID.fullmatch(value) is not None


def _known_entries(known_red, problems):
    """Well-formed (test, until) pairs; anything malformed adds bad_known_red."""
    if type(known_red) is not list or len(known_red) > MAX_KNOWN_RED:
        problems.add("bad_known_red")
        return []
    entries = []
    for entry in known_red:
        if (
            _exact_keys(entry, {"test", "until", "reason"})
            and _is_test_id(entry["test"])
            and _is_finite(entry["until"])
            and type(entry["reason"]) is str
        ):
            entries.append((entry["test"], entry["until"]))
        else:
            problems.add("bad_known_red")
    return entries


def _check_run(run, causes):
    """Failed test ids of failing shards, or None when the run is unknown (causes filled)."""
    if not (
        _exact_keys(run, {"expected_shards", "shards"})
        and _is_int(run["expected_shards"])
        and 1 <= run["expected_shards"] <= MAX_SHARDS
        and type(run["shards"]) is list
        and len(run["shards"]) <= MAX_SHARDS
    ):
        causes.add("shape")
        return None
    expected, shards = run["expected_shards"], run["shards"]
    total = 0
    for shard in shards:
        if _exact_keys(shard, _SHARD_KEYS) and type(shard["failed"]) is list:
            total += len(shard["failed"])
    if total > MAX_FAILED:  # size guard first: no per-id work on an oversized run
        causes.add("shape")
        return None
    if len(shards) != expected:
        causes.add("count")
    seen, failed = set(), set()
    for shard in shards:
        if not (
            _exact_keys(shard, _SHARD_KEYS)
            and type(shard["id"]) is str
            and type(shard["status"]) is str
            and shard["status"] in STATUSES
            and type(shard["failed"]) is list
            and all(type(t) is str for t in shard["failed"])
        ):
            causes.add("shape")
            continue
        match = _SHARD_ID.fullmatch(shard["id"])
        if match is None or int(match.group(1)) > int(match.group(2)):
            causes.add("shape")
            continue
        if int(match.group(2)) != expected:
            causes.add("count")
        if shard["id"] in seen:
            causes.add("duplicate")
        seen.add(shard["id"])
        status, tests = shard["status"], shard["failed"]
        if not all(_is_test_id(t) for t in tests):
            causes.add("test_id")
        if status in ("cancelled", "missing"):
            causes.add("incomplete")
        elif status == "fail" and not tests:
            causes.add("no_cause")
        elif status == "pass" and tests:
            causes.add("contradiction")
        if status == "fail":
            failed.update(tests)
    return None if causes else failed


def decide(run, known_red, now):
    """Decision for one CI run: green, known_red, red (new failures) or unknown."""
    problems = set()
    entries = _known_entries(known_red, problems)
    causes = set()
    if not _is_finite(now):
        causes.add("now")
    failed = _check_run(run, causes)
    if causes:
        return Decision("unknown", (), (), (), tuple(sorted(problems | causes)))
    problems = tuple(sorted(problems))
    if not failed:
        return Decision("green", (), (), (), problems)
    live = {test for test, until in entries if until > now}
    known = tuple(sorted(failed & live))
    new = failed - live
    if not new:
        return Decision("known_red", (), known, (), problems)
    expired = tuple(sorted({test for test, until in entries if test in new and until <= now}))
    return Decision("red", tuple(sorted(new)), known, expired, problems)
