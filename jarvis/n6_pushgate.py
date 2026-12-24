"""N6ROWG24: two-key main push gate (G24 / R19): a local remote or the one pinned URL.

Key 1 is the approval record (a ``KEY1 v1`` header, the format of
``scripts/conveyor.py`` ``key1_validated``); key 2 is the deterministic
re-check of the exact commit right before the push: the candidate ref still
names the approved sha, the remote main fast-forwards to it, CI succeeded for
that sha, no ``uv.lock`` in the diff, ``SCHEMA_VERSION = 10`` at both
revisions, and the path decision of ``jarvis.n6_pushpaths``. Guard, deny,
hook and policy paths need Salih's manual key 1 (``by=manual|hands``).

The push is the last git call that writes to the remote:
``push <remote> <sha>:refs/heads/main``, never ``--force``, never a ``+``
refspec, never a named remote such as origin. ``<remote>`` is an absolute
local path or exactly ``PINNED_REMOTE`` (N6PUSHREMOTE1); for that URL the git
config, read before the fetch and again right before the push, must leave it
the one address origin has and git uses, the remote main the checks start from
is the exact ``ls-remote`` record read after the fetch, never the shared
FETCH_HEAD, the push names the sha as ``<sha>^{commit}`` (git takes a branch
or tag named like the sha first) and switches off tags and submodules, and
after it the remote main must be that sha, or the verdict is not "pushed".
Every failure before the push, exception included, is a refusal or a block
and nothing is pushed; a failure after it started is a block whose reason
names the push. Git runs through an injected runner; this module starts no
process and reads no file or environment. Nothing calls it with the pinned
URL yet: the conveyor gate stays the only live main push path (R19 rollback clause).

What the gate cannot read itself it is told in the required ``facts``
(N6PUSHFACTS1, ``facts_refusal``). Compared with ``push_checks`` and the stop
flags of ``push_gate`` in ``scripts/conveyor.py``:

Same rule here:
- key 1 names exactly this sha; a fast-forward of the remote main read here
- CI success for the sha; no ``uv.lock`` in the diff; the ledger schema version is 10 at both revisions
- a train lands only on the main it was built on (``train_start``)
- no push while PAUSE is set or the breaker is open (``pause``, ``breaker``)
- no push on the CI result of a stacked candidate (``ci_scope``)
- the CI branch key 1 names is the one the lane pushed (``ci_branch``)
Here only:
- protected paths need a manual key; the approving lane is not the author
- key 1 is not from the future and not older than the commit
- the exact remote address and git config, read twice; the path tricks of n6_pushpaths
- the candidate ref is read again before the push, the pinned remote main after it
There only:
- the approval file and its folder are no links (this module reads no file)
- local main holds the candidate, and the local fast-forward before the push
"""
# pyright: strict

from __future__ import annotations

import calendar
import math
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

from jarvis import n6_pushpaths
from jarvis.n6_ffrehearse import Git

Status = Literal["pushed", "refused", "blocked"]

SCHEMA_LINE = "SCHEMA_VERSION = 10"  # jarvis/memory.py; rollback targets read schema 10
# origin of this repository, copied by hand: compared byte for byte, never read from git at run time
PINNED_REMOTE = "https://github.com/msalihotyam/JARVIS.git"
MAX_KEY1_BYTES = 1024
NEVER = ("uv.lock",)
# conveyor PROTECTED_DIRS/FILES, its skip/allow/load-sensitive lists and the state doc, at any depth
MANUAL_KEY = (
    ".github/workflows/", ".claude/", "/scripts/test_parallel.py", "/scripts/ci.ps1",
    "/scripts/quality.ps1", "/scripts/conveyor.py", "/JARVIS_ACTIVE_STATE.md",
    *(f"*{w}{j}{x}*" for w, x in (("skip", "list"), ("allow", "list"), ("load", "sensitive"))
      for j in ("", "_", "-")),
)

_APPROVAL_RE = re.compile(r"push-([0-9a-f]{40})-([A-Za-z0-9._-]+)")
_KEY1_REASON = r"[\x21-\x3c\x3e-\x7e](?:[\x20-\x3c\x3e-\x7e]{0,118}[\x21-\x3c\x3e-\x7e])?"
_KEY1_HEADER_RE = re.compile(
    r"KEY1 v1 sha=(?P<sha>[0-9a-f]{40}) ci=(?P<ci>ci/[A-Za-z0-9._-]+) lane=(?P<lane>[A-Za-z0-9._-]+) "
    rf"by=(?:(?P<by>key1_check|conveyor)|(?P<manual>manual|hands) reason=(?P<reason>{_KEY1_REASON})) "
    r"checks=(?P<checks>[a-z0-9-]+(?:,[a-z0-9-]+)*) at=(?P<at>\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ)")
_REF_RE = re.compile(r"[A-Za-z0-9._][A-Za-z0-9._/-]{0,199}")
_LANE_RE = re.compile(r"[A-Za-z0-9._-]{1,80}")
_SHA_RE = re.compile(r"[0-9a-f]{40}")
# what only the caller can know; every key is required and no other is taken
FACT_KEYS = ("train_start", "pause", "breaker", "ci_scope", "ci_branch")
# one "git ls-remote <url> refs/heads/main" line; group 2 is set when the ref only ends in that name
_MAIN_RECORD_RE = re.compile(r"([0-9a-f]{40})\t(refs/(?:[^\x00-\x20\x7f~^:?*\[\\]+/)?)?refs/heads/main")


@dataclass(frozen=True)
class Verdict:
    status: Status
    reason: str
    sha: str | None = None


class _Stop(Exception):
    def __init__(self, status: Status, reason: str) -> None:
        super().__init__(reason)
        self.status: Status = status
        self.reason = reason


def _refuse(reason: str) -> _Stop:
    return _Stop("refused", reason)


def _block(reason: str) -> _Stop:
    return _Stop("blocked", reason)


def _ci_ref_ok(name: str) -> bool:
    """Whether git takes ``refs/heads/ci/<name>``; the header regex already left only ``[A-Za-z0-9._-]``."""
    return not (name.startswith(".") or name.endswith(".") or ".." in name or name.lower().endswith(".lock"))


def push_args(remote: str, sha: str) -> tuple[str, ...]:
    """What follows ``git push`` for this sha: the one form ``push_main`` sends and its caller lets through."""
    if remote == PINNED_REMOTE:  # flags outrank config that changes even later; "^{commit}" is no ref name
        return "--no-follow-tags", "--no-recurse-submodules", PINNED_REMOTE, sha + "^{commit}:refs/heads/main"
    return remote, sha + ":refs/heads/main"


def key1_refusal(name: object, record: object) -> tuple[str | None, re.Match[str] | None]:
    """-> (None, header) for a valid key 1 record, else (why, None). Never raises."""
    if record is None:
        return "key 1 missing", None
    if type(name) is not str or type(record) is not bytes:
        return "key 1 name or record has the wrong type", None
    m = _APPROVAL_RE.fullmatch(name)
    if not m:
        return "approval name is not push-<sha40>-<ci>", None
    first, nl, _ = record[:MAX_KEY1_BYTES].partition(b"\n")
    if not nl and len(record) >= MAX_KEY1_BYTES:  # the whole first line is validated, never a prefix
        return "first line too long for a KEY1 v1 header", None
    try:
        line = first.decode("ascii").removesuffix("\r")
    except UnicodeDecodeError:
        return "key 1 not ascii", None
    h = _KEY1_HEADER_RE.fullmatch(line)
    if not h:
        return "first line is not a KEY1 v1 header (a worker or template key is refused)", None
    if h["sha"] != m.group(1) or h["ci"] != f"ci/{m.group(2)}":
        return "header sha/ci do not match the approval name", None
    if not _ci_ref_ok(m.group(2)):
        return "ci branch is not a name git takes", None
    return None, h


def facts_refusal(facts: object, ci: str) -> tuple[str | None, str]:
    """-> (None, train start) when every fact is there and clear, else (why, ""). Never raises.

    ``train_start``: the main sha the train was built on (the caller of this
    function compares it with the remote main). ``pause`` and ``breaker``:
    exactly False. ``ci_scope``: ``"alone"``, or ``"stacked"`` when the result
    also rests on a candidate below whose own CI is not success.
    ``ci_branch``: the branch the lane itself pushed; ``ci`` is the one key 1 names.
    """
    if type(facts) is not dict:
        return "facts are missing or not a dict", ""
    given = dict(cast("dict[object, object]", facts))
    if any(type(key) is not str for key in given):
        return "facts: a key the gate does not know", ""
    for key in FACT_KEYS:
        if key not in given:
            return f"facts: {key} is missing", ""
    if len(given) != len(FACT_KEYS):
        return "facts: a key the gate does not know", ""
    start, scope, branch = given["train_start"], given["ci_scope"], given["ci_branch"]
    if type(start) is not str or not _SHA_RE.fullmatch(start):
        return "facts: train_start is not a full sha", ""
    for key in ("pause", "breaker"):
        if type(given[key]) is not bool:
            return f"facts: {key} is not True or False", ""
        if given[key]:
            return f"facts: {key} is set", ""
    if type(scope) is not str or scope not in ("alone", "stacked"):
        return "facts: ci_scope is not alone or stacked", ""
    if scope == "stacked":
        return "facts: ci_scope is stacked: the CI result is not of this candidate alone", ""
    if type(branch) is not str or branch != ci:
        return "facts: ci_branch is not the branch key 1 names", ""
    return None, start


def push_main(git: Git, repo: object, remote: object, candidate: object, approval_name: object,
              approval: object, author_lane: object, ci_state: Callable[[str, str], object],
              now: Callable[[], object], facts: object) -> Verdict:
    """Push ``candidate`` to ``remote`` main only when key 1 and key 2 both hold. Never raises.

    ``remote`` is an absolute local ``Path`` (the temp rehearsal remote) or the
    exact string ``PINNED_REMOTE``, never a named remote or another URL. For the
    pinned URL ``git`` must read the same config for every call and switch off
    hooks and replace refs; the gate cannot see either. For a local remote the
    runner also owes the config pins, the ``<sha>^{commit}`` form of the push and
    the look at the remote after it; the gate then does none of them.
    ``ci_state(sha, ci_branch)`` must return exactly ``"success"``; ``now()`` is
    the clock in epoch seconds. ``facts`` holds exactly ``FACT_KEYS`` as
    ``facts_refusal`` describes them, read by the caller right before this call.
    """
    try:
        sha = _push_main(git, repo, remote, candidate, approval_name, approval, author_lane, ci_state, now,
                         facts)
    except _Stop as stop:
        return Verdict(stop.status, stop.reason)
    except Exception as exc:  # noqa: BLE001 - fail closed; the push and the look after it are wrapped
        return Verdict("blocked", "gate error: " + type(exc).__name__)
    return Verdict("pushed", "key 1 and key 2 held", sha)


def _at_epoch(at: str) -> int | None:
    try:
        return calendar.timegm(time.strptime(at, "%Y-%m-%dT%H:%M:%SZ"))
    except (ValueError, OverflowError):
        return None


def _run(git: Git, repo: Path, *args: str) -> tuple[int, str]:
    rc, out = git(repo, *args)
    if type(rc) is not int or type(out) is not str:
        raise _block("git runner gave the wrong type")
    return rc, out


def _ok(git: Git, repo: Path, *args: str) -> str:
    rc, out = _run(git, repo, *args)
    if rc != 0:
        raise _block(f"git {args[0]} failed")
    return out


def _rev(git: Git, repo: Path, ref: str) -> str:
    out = _ok(git, repo, "rev-parse", "--verify", "--quiet", ref + "^{commit}")
    if not _SHA_RE.fullmatch(out):
        raise _block("rev-parse gave no sha")
    return out


def _z(out: str) -> bytes:
    if "�" in out:  # the runner decodes lossily; never decide on a replaced path
        raise _block("git output is not valid UTF-8")
    return out.encode("utf-8")


def _schema_ok(git: Git, repo: Path, rev: str) -> bool:
    rc, out = _run(git, repo, "show", rev + ":jarvis/memory.py")
    lines = [x.rstrip() for x in out.splitlines() if x.lstrip().startswith("SCHEMA_VERSION")]
    return rc == 0 and lines == [SCHEMA_LINE]


_CONFIG_KEYS = r"^(remote|url|push)\.|^submodule\.recurse$"
_FALSE = ("false", "no", "off", "0", "")  # git's own words for a boolean that is off


def _main_record(out: str) -> str | None:
    """The sha of the one exact refs/heads/main record in an ls-remote answer; None on any doubt."""
    # git also lists refs that only end in that name: they are ignored, any other line is doubt
    records = [_MAIN_RECORD_RE.fullmatch(line) for line in out.split("\n")]
    mains = [r[1] for r in records if r and r[2] is None]
    return mains[0] if None not in records and len(mains) == 1 else None


def _pinned_main(git: Git, repo: Path) -> str:
    """The commit the pinned remote's main names (om); read after the fetch, which must have brought it here.

    Accepted limit: the push does not demand that remote main still is om. If it was rewound since this read:
    - to an ancestor R of om, the push brings R..om, which stood on main until then and passed this gate
      before, plus om..candidate, which is checked now: no unseen change reaches main (the same holds for a
      side commit the candidate merged, and for a deleted main, which the push makes again: whatever is not
      in om's history is in om..candidate);
    - to a commit outside the candidate's history, git refuses the push as no fast-forward.
    A lease is not used: it is a kind of push that may rewrite main, and this project never sends one.
    """
    rc, out = _run(git, repo, "ls-remote", PINNED_REMOTE, "refs/heads/main")
    om = _main_record(out) if rc == 0 else None
    if om is None:
        raise _block("remote main could not be read")
    if _run(git, repo, "rev-parse", "--verify", "--quiet", om + "^{commit}") != (0, om):
        raise _block("remote main commit is not available after the fetch")
    return om


def _confirm_pushed(git: Git, repo: Path, sha: str) -> None:
    """Block unless the pinned remote's main now is ``sha``: git push can exit 0 and send nothing."""
    try:  # not FETCH_HEAD: another fetch in this worktree could write it in between
        rc, out = _run(git, repo, "ls-remote", PINNED_REMOTE, "refs/heads/main")
        main = _main_record(out) if rc == 0 else None
    except Exception as exc:  # noqa: BLE001 - the push ran, so its outcome is unknown
        raise _block("push outcome unknown: remote main could not be read: " + type(exc).__name__) from exc
    if rc != 0:
        raise _block("push outcome unknown: remote main could not be read")
    if main != sha:
        raise _block("push outcome unknown: remote main does not show the approved commit")


def _check_pinned(git: Git, repo: Path) -> None:
    """Refuse unless git, given ``PINNED_REMOTE``, uses that address, and origin is that address too."""
    urls: dict[str, list[str]] = {"url": [], "pushurl": []}
    for entry in _ok(git, repo, "config", "--includes", "-z", "--get-regexp", _CONFIG_KEYS).split("\0"):
        key, given, value = entry.partition("\n")  # git prints section and variable in lower case
        off = bool(given) and value.lower() in _FALSE  # a key without "=" is true in git
        section, _, rest = key.partition(".")
        name, _, var = rest.rpartition(".")
        if section == "url" and var in ("insteadof", "pushinsteadof"):
            raise _refuse("git config rewrites URLs (url.*.insteadOf or pushInsteadOf)")
        if section == "remote" and name == PINNED_REMOTE:  # git reads a URL as a remote name first
            raise _refuse("git config has a remote named like the pinned URL")
        if key == "push.followtags" and not off:
            raise _refuse("git config push.followTags could push more than main")
        if key in ("push.recursesubmodules", "submodule.recurse") and not off:  # "only" sends nothing and exits 0
            raise _refuse("git config makes git push act on submodules")
        if section == "remote" and name == "origin" and var in urls:
            urls[var].append(value)
    if urls["url"] != [PINNED_REMOTE]:
        raise _refuse("origin fetch URL is not exactly the pinned remote")
    if urls["pushurl"] not in ([], [PINNED_REMOTE]):
        raise _refuse("origin push URL is not exactly the pinned remote")


def _push_main(git: Git, repo: object, remote: object, candidate: object, approval_name: object,
               approval: object, author_lane: object, ci_state: Callable[[str, str], object],
               now: Callable[[], object], facts: object) -> str:
    pinned = type(remote) is str and remote == PINNED_REMOTE
    if not isinstance(repo, Path) or not repo.is_absolute() \
            or not (pinned or (isinstance(remote, Path) and remote.is_absolute())):
        raise _refuse("repo and remote must be absolute local paths; a named remote is refused")
    if str(remote).replace("\\", "/").startswith("//"):
        raise _refuse("network remote refused")
    if type(candidate) is not str or not _REF_RE.fullmatch(candidate) or ".." in candidate:
        raise _refuse("candidate ref malformed")
    if type(author_lane) is not str or not _LANE_RE.fullmatch(author_lane):
        raise _refuse("author lane malformed")
    # key 1: the approval record
    why, h = key1_refusal(approval_name, approval)
    if h is None:
        raise _refuse(why or "key 1 invalid")
    if h["lane"] == author_lane:
        raise _refuse("key 1 lane is the author lane: a lane cannot approve its own commit")
    why, train_start = facts_refusal(facts, h["ci"])
    if why is not None:
        raise _refuse(why)
    at, clock = _at_epoch(h["at"]), now()
    if at is None:
        raise _refuse("key 1 at= is not a real time")
    if not isinstance(clock, (int, float)) or isinstance(clock, bool) or not math.isfinite(clock):
        raise _block("clock gave no time")
    if at > clock:
        raise _refuse("key 1 at= is in the future")
    sha = _rev(git, repo, candidate)
    if sha != h["sha"]:
        raise _refuse("key 1 is stale: it approves another commit")
    ct = _ok(git, repo, "show", "-s", "--format=%ct", sha)
    if not re.fullmatch(r"[0-9]{1,12}", ct):
        raise _block("commit time unreadable")
    if at < int(ct):
        raise _refuse("key 1 is stale: written before the commit")
    # key 2: deterministic checks on the exact commit
    if pinned:
        _check_pinned(git, repo)
    if _run(git, repo, "fetch", "--no-tags", str(remote), "refs/heads/main")[0] != 0:
        raise _block("fetch of remote main failed")
    om = _pinned_main(git, repo) if pinned else _rev(git, repo, "FETCH_HEAD")
    if om == sha:
        raise _block("candidate is already remote main")
    rc = _run(git, repo, "merge-base", "--is-ancestor", om, sha)[0]
    if rc != 0:
        raise _block("not a fast-forward of remote main" if rc == 1 else "merge-base failed")
    if train_start != om:
        raise _refuse("facts: train_start is not the remote main")
    state = ci_state(sha, h["ci"])
    if type(state) is not str or state != "success":
        raise _block("CI is not success for this sha")
    diff = _z(_ok(git, repo, "diff-tree", "-r", "-z", "--raw", "--no-renames", om, sha))
    tree = _z(_ok(git, repo, "ls-tree", "-r", "-z", sha))
    paths = n6_pushpaths.decide(diff, tree, NEVER, MANUAL_KEY)
    if paths.verdict == n6_pushpaths.NEEDS_MANUAL_KEY:
        if not h["manual"]:
            raise _refuse("needs Salih's manual key 1: " + "; ".join(paths.reasons[:3]))
    elif paths.verdict != n6_pushpaths.ALLOW:
        raise _block("path check: " + "; ".join(paths.reasons[:3]))
    if not (_schema_ok(git, repo, om) and _schema_ok(git, repo, sha)):
        raise _block("not exactly one " + SCHEMA_LINE + " line in jarvis/memory.py")
    if _rev(git, repo, candidate) != sha:  # race: the ref moved after the checks
        raise _refuse("candidate changed after the checks")
    if pinned:  # race: the config changed after the checks
        _check_pinned(git, repo)
    try:
        rc = _run(git, repo, "push", *push_args(PINNED_REMOTE if pinned else str(remote), sha))[0]
    except Exception as exc:  # noqa: BLE001 - the outcome is unknown, never reported as pushed
        raise _block("push outcome unknown: " + type(exc).__name__) from exc
    if rc != 0 and pinned:  # the runner gives no error text: a refusal and a lost connection look the same
        raise _block("push outcome unknown: git push failed")
    if rc != 0:
        raise _block("push refused by the remote")
    if pinned:
        _confirm_pushed(git, repo, sha)
    return sha
