"""N6PUSHREC1: judge one main push candidate and record the answer for the R19R20 shadow inbox.

The rules, their order and their wording are those of ``jarvis.n6_pushgate``;
the git facts that gate reads itself arrive here in the key 2 file. The answer
is one receipt ``<sha>.json`` holding ``{"sha", "status"}``, the shape
``ff_inbox`` of ``scripts/n6_shadow_run.py`` reads. A receipt is an
observation, never a permission: nothing may push because of it.

This module only judges and records. It starts no process, runs no git and
opens no network, and every path is given by the caller. It has no caller yet.
"""
# pyright: strict

from __future__ import annotations

import json
import math
import os
import re
import secrets
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast

from jarvis import n6_pushpaths
from jarvis.n6_ci_watch import _no_duplicates  # pyright: ignore[reportPrivateUsage]
from jarvis.n6_ffrehearse import _linked  # pyright: ignore[reportPrivateUsage]
from jarvis.n6_pushgate import (
    _LANE_RE,  # pyright: ignore[reportPrivateUsage]
    _SHA_RE,  # pyright: ignore[reportPrivateUsage]
    MANUAL_KEY,
    NEVER,
    SCHEMA_LINE,
    _at_epoch,  # pyright: ignore[reportPrivateUsage]
    key1_refusal,
)

MAX_KEY_FILE_BYTES = 64 * 1024  # key 1 may carry a body after its header line
KEY2_KEYS = frozenset({"sha", "main", "author_lane", "commit_time", "fast_forward",
                       "schema_main", "schema_candidate"})
CI_ROW_KEYS = frozenset({"ts", "event", "lane", "sha", "result", "url"})

_CI_RE = re.compile(r"[A-Za-z0-9._-]{1,200}")  # the key 1 file name then fits every file system


@dataclass(frozen=True)
class Candidate:
    """One push candidate; every field is untrusted until judged.

    ``ci`` is the part after ``ci/``; ``ci_row`` the conveyor's ``ci_result`` event;
    ``diff`` and ``tree`` the raw bytes of ``git diff-tree -r -z --raw --no-renames main sha``
    and ``git ls-tree -r -z sha``.
    """
    sha: object
    main: object
    ci: object
    ci_row: object
    diff: object
    tree: object


@dataclass(frozen=True)
class Outcome:
    """``pass`` always means the receipt was written; ``written`` tells a recorded refusal from an unrecorded one."""
    status: Literal["pass", "refused"]
    reason: str
    written: bool


class _Stop(Exception):
    """A typed refusal; the message is the reason."""


def judge_push(root: Path, inbox: Path, receipts: Path, candidate: Candidate,
               now: Callable[[], object]) -> Outcome:
    """Judge ``candidate`` and write its receipt into ``receipts``, once per sha. Never raises.

    ``inbox`` holds key 1 (``push-<sha>-<ci>``) and key 2 (``key2-<sha>.json``, exactly
    ``KEY2_KEYS``); both folders lie under the absolute ``root``. A second call for a sha
    never changes its receipt, so call this once, right before the push.
    """
    try:
        sha = candidate.sha
        if type(sha) is not str or not _SHA_RE.fullmatch(sha):
            raise _Stop("candidate sha malformed")
        _check_folder(root, inbox)
        _check_folder(root, receipts.parent)
        receipts.mkdir(exist_ok=True)
        _check_folder(root, receipts)
        why = _refusal(inbox, candidate, sha, now)
        status = "refused" if why else "pass"
        _publish(receipts, sha, status)
        return Outcome(status, why or "key 1 and key 2 held", True)
    except _Stop as stop:
        return Outcome("refused", str(stop), False)
    except Exception as exc:  # noqa: BLE001 - fail closed: no receipt, no pass
        return Outcome("refused", "receipt failed: " + type(exc).__name__, False)


def _check_folder(root: Path, folder: Path) -> None:
    """Refuse unless every directory from ``root`` down to ``folder`` is real and not a link.

    shortcut: check-then-act, a same-user writer can still swap a folder between this
    check and the use; upgrade to handle-relative opens if that writer is ever untrusted.
    """
    if not root.is_absolute() or str(root).replace("\\", "/").startswith("//"):
        raise _Stop("root is not an absolute local path")
    if ".." in folder.parts or not folder.is_relative_to(root):
        raise _Stop("folder is outside the root")
    for part in (folder, *folder.parents):
        if not stat.S_ISDIR(os.lstat(part).st_mode) or _linked(part):
            raise _Stop("folder is a link or not a directory")
        if part == root:
            break


def _read(path: Path, what: str) -> str | None:
    """The whole text of one key file, ``None`` when absent; anything but a small plain UTF-8 file refuses."""
    try:
        before = os.lstat(path)
        if not stat.S_ISREG(before.st_mode) or _linked(path):
            raise _Stop(what + " is a link or not a plain file")
        with open(path, "rb") as f:
            if not os.path.samestat(before, os.fstat(f.fileno())):
                raise _Stop(what + " changed while it was opened")
            data = f.read(MAX_KEY_FILE_BYTES + 1)
        if len(data) > MAX_KEY_FILE_BYTES:
            raise _Stop(what + " is too large")
        return data.decode("utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as exc:
        raise _Stop(what + " unreadable") from exc


def _key2(inbox: Path, sha: str) -> dict[str, Any]:
    text = _read(inbox / f"key2-{sha}.json", "key 2")
    if text is None:
        raise _Stop("key 2 missing")
    try:
        facts: object = json.loads(text, object_pairs_hook=_no_duplicates)
    except (ValueError, RecursionError) as exc:
        raise _Stop("key 2 unreadable") from exc
    if type(facts) is not dict or cast(dict[str, Any], facts).keys() != KEY2_KEYS:
        raise _Stop("key 2 malformed")
    return cast(dict[str, Any], facts)


def _refusal(inbox: Path, candidate: Candidate, sha: str, now: Callable[[], object]) -> str | None:
    """Why the candidate may not be pushed, ``None`` when both keys hold."""
    try:
        _judge(inbox, candidate, sha, now)
    except _Stop as stop:
        return str(stop)
    except Exception as exc:  # noqa: BLE001 - an input the rules cannot read is a refusal
        return "judge error: " + type(exc).__name__
    return None


def _judge(inbox: Path, candidate: Candidate, sha: str, now: Callable[[], object]) -> None:
    """The gate's rules in the gate's order; raises ``_Stop`` on the first that does not hold."""
    ci, row = candidate.ci, candidate.ci_row
    if type(ci) is not str or not _CI_RE.fullmatch(ci):  # before it becomes part of a file name
        raise _Stop("ci name malformed")
    facts = _key2(inbox, sha)
    if facts["sha"] != sha or facts["main"] != candidate.main:
        raise _Stop("key 2 is for another commit or main")
    author = facts["author_lane"]
    if type(author) is not str or not _LANE_RE.fullmatch(author):
        raise _Stop("author lane malformed")
    # key 1: the approval record; its sha is the file name's, so a key for another commit cannot match
    name = f"push-{sha}-{ci}"
    record = _read(inbox / name, "key 1")
    why, h = key1_refusal(name, None if record is None else record.encode("utf-8"))
    if h is None:
        raise _Stop(why or "key 1 invalid")
    if h["lane"] == author:
        raise _Stop("key 1 lane is the author lane: a lane cannot approve its own commit")
    at, clock = _at_epoch(h["at"]), now()
    if at is None:
        raise _Stop("key 1 at= is not a real time")
    if not isinstance(clock, (int, float)) or isinstance(clock, bool) or not math.isfinite(clock):
        raise _Stop("clock gave no time")
    if at > clock:
        raise _Stop("key 1 at= is in the future")
    committed = facts["commit_time"]
    if type(committed) is not int or committed < 0:
        raise _Stop("commit time unreadable")
    if at < committed:
        raise _Stop("key 1 is stale: written before the commit")
    # key 2: the deterministic checks on the exact commit
    main = candidate.main
    if type(main) is not str or not _SHA_RE.fullmatch(main):
        raise _Stop("main sha malformed")
    if main == sha:
        raise _Stop("candidate is already remote main")
    if facts["fast_forward"] is not True:
        raise _Stop("not a fast-forward of remote main")
    if type(row) is not dict or cast(dict[str, Any], row).keys() != CI_ROW_KEYS:
        raise _Stop("CI row malformed")
    result = cast(dict[str, Any], row)
    if result["event"] != "ci_result" or result["sha"] != sha:
        raise _Stop("CI row is not a result for this sha")
    if type(result["result"]) is not str or result["result"] != "success":
        raise _Stop("CI is not success for this sha")
    paths = n6_pushpaths.decide(candidate.diff, candidate.tree, NEVER, MANUAL_KEY)
    if paths.verdict == n6_pushpaths.NEEDS_MANUAL_KEY:
        if not h["manual"]:
            raise _Stop("needs Salih's manual key 1: " + "; ".join(paths.reasons[:3]))
    elif paths.verdict != n6_pushpaths.ALLOW:
        raise _Stop("path check: " + "; ".join(paths.reasons[:3]))
    if facts["schema_main"] != [SCHEMA_LINE] or facts["schema_candidate"] != [SCHEMA_LINE]:
        raise _Stop("not exactly one " + SCHEMA_LINE + " line in jarvis/memory.py")


def _publish(receipts: Path, sha: str, status: str) -> None:
    """Write the receipt whole or not at all; a hard link never replaces an existing name."""
    tmp = receipts / f".{sha}.{secrets.token_hex(8)}.tmp"
    try:
        with open(tmp, "xb") as f:
            f.write(json.dumps({"sha": sha, "status": status}).encode("ascii"))
            f.flush()
            os.fsync(f.fileno())
        os.link(tmp, receipts / f"{sha}.json")
    except FileExistsError as exc:
        raise _Stop("receipt already exists for this sha") from exc
    finally:
        tmp.unlink(missing_ok=True)  # the reader refuses a receipt that still has a second link
