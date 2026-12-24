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
CI_PENDING_KEYS = frozenset({"ts", "event", "lane", "sha", "branch"})

# The gate has no length limit; 200 is stricter on purpose: with the 46 characters of
# "push-<sha>-" the key 1 file name stays under the 255 a file system allows.
# No dot at the end: Windows opens "x" for "x.", so a second file really named "x." would hide
# from _read that the wrong one was opened; git allows no such branch name either.
_CI_RE = re.compile(r"[A-Za-z0-9._-]{0,199}[A-Za-z0-9_-]")


@dataclass(frozen=True)
class Candidate:
    """One push candidate; every field is untrusted until judged.

    ``ci`` is the part after ``ci/``; ``ci_row`` the conveyor's ``ci_result`` event;
    ``ci_pending`` the ``ci_pending`` event that result answers, because only that one
    names the branch; an optional ``check_names`` in ``ci_row`` is checked for its
    shape only. The rows are matched by lane and sha, not by time: the caller must
    pass the last ``ci_pending`` before the result; ``diff`` and ``tree`` the raw bytes of
    ``git diff-tree -r -z --raw --no-renames main sha`` and ``git ls-tree -r -z sha``.
    """
    sha: object
    main: object
    ci: object
    ci_row: object
    ci_pending: object
    diff: object
    tree: object


@dataclass(frozen=True)
class Outcome:
    """``pass`` always means the receipt was written; ``written`` tells a recorded refusal from an unrecorded one.

    ``written`` is ``None`` when the receipt was published but could not be read back, or read
    back changed, and when the call failed around the rename, so that it may be published. What is
    then on disk stays as it is, may even say ``pass``, and makes every later call for the sha
    refuse. ``False`` means this call published nothing.
    """
    status: Literal["pass", "refused"]
    reason: str
    written: bool | None


class _Stop(Exception):
    """A typed refusal; the message is the reason."""


def judge_push(root: Path, inbox: Path, receipts: Path, candidate: Candidate,
               now: Callable[[], object]) -> Outcome:
    """Judge ``candidate`` and write its receipt into ``receipts``, once per sha. Never raises an ``Exception``.

    ``inbox`` holds key 1 (``push-<sha>-<ci>``) and key 2 (``key2-<sha>.json``, exactly
    ``KEY2_KEYS``); both folders lie under the absolute ``root``. A second call for a sha
    never changes its receipt, so call this once, right before the push.
    """
    written: list[bool | None] = [False]  # a list, so that _publish can change it and still raise
    try:
        sha = candidate.sha
        if type(sha) is not str or not _SHA_RE.fullmatch(sha):
            raise _Stop("candidate sha malformed")
        _check_folder(root, inbox)
        _check_folder(root, receipts.parent)
        try:
            receipts.mkdir()  # not exist_ok: that would follow a link before the check below refuses it
        except FileExistsError:
            pass
        _check_folder(root, receipts)
        why = _refusal(inbox, candidate, sha, now)
        status = "pass" if why is None else "refused"  # not its truth value: an empty reason still refuses
        final, text = _publish(root, receipts, sha, status, written)
        # shortcut: a temp file swapped before the rename is seen here, when a reader may already have the
        # swapped receipt (Windows cannot rename a file Python holds open); upgrade with _check_folder's limit
        if _read(final, "receipt") != text:
            raise _Stop("receipt was changed while it was published")
        return Outcome(status, "key 1 and key 2 held" if why is None else why, True)
    except _Stop as stop:
        return Outcome("refused", str(stop), written[0])
    except Exception as exc:  # noqa: BLE001 - fail closed: no verified receipt, no pass
        return Outcome("refused", "receipt failed: " + type(exc).__name__, written[0])


def _check_folder(root: Path, folder: Path) -> None:
    """Refuse unless every directory from the drive down to ``folder`` is real and not a link.

    shortcut: check-then-act, a same-user writer can still swap a folder in the moment between
    this check and the use; upgrade to handle-relative opens if that writer is ever untrusted.
    shortcut: only a UNC spelling is refused, a drive letter mapped to a share is not noticed;
    upgrade to a drive type check if a caller ever takes the root from outside.
    """
    if not root.is_absolute() or str(root).replace("\\", "/").startswith("//"):
        raise _Stop("root is not absolute or is a UNC path")
    # compared as spelled, below the root too: a Windows path comparison would take "Keys" and "keys" for one
    if ".." in folder.parts or folder.parts[:len(root.parts)] != root.parts:
        raise _Stop("folder is outside the root")
    # Windows drops these when it opens the name, so the folder checked and the folder used could differ
    if any(part.endswith((" ", ".")) for part in folder.parts):
        raise _Stop("folder name ends in a space or a dot")
    for part in (*reversed(folder.parents), folder):  # top down, so no lstat goes through an unchecked link
        if not stat.S_ISDIR(os.lstat(part).st_mode) or _linked(part):
            raise _Stop("folder is a link or not a directory")


def _read(path: Path, what: str) -> str | None:
    """The whole text of one key file, ``None`` when absent; anything but a small plain UTF-8 file refuses."""
    try:
        before = os.lstat(path)
        if not stat.S_ISREG(before.st_mode) or _linked(path):
            raise _Stop(what + " is a link or not a plain file")
        with open(path, "rb") as f:
            opened = os.fstat(f.fileno())
            if not os.path.samestat(before, opened) or opened.st_nlink != 1:
                raise _Stop(what + " changed while it was opened")
            # Windows also opens "KEY" for "key", but the gate judges the name in the listing;
            # looked up while the file is open, because an open file cannot be renamed
            if path.name not in os.listdir(path.parent):
                raise _Stop(what + " is spelled differently on disk")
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


def _ci_row(row: object) -> dict[str, Any] | None:
    """A copy of the ``ci_result`` event; ``check_names``, which the conveyor adds to a success, is checked and dropped.

    It must be a plain list of plain strings and is not used for the decision. Any other extra key: ``None``.
    """
    copy = _row(row, CI_ROW_KEYS | {"check_names"})
    if copy is None:
        return _row(row, CI_ROW_KEYS)
    names = copy.pop("check_names")
    if type(names) is not list or any(type(name) is not str for name in list(cast(list[object], names))):
        return None
    return copy


def _row(row: object, keys: frozenset[str]) -> dict[str, Any] | None:
    """A copy of one conveyor event, ``None`` unless it is a plain dict with exactly ``keys``, each a plain str."""
    if type(row) is not dict:
        return None
    copy = dict(cast(dict[object, Any], row))
    if any(type(key) is not str for key in copy):  # a subclass can equal the name and still be another key
        return None
    return cast(dict[str, Any], copy) if copy.keys() == keys else None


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
    ci, main = candidate.ci, candidate.main
    # copied before now() runs: the caller's dicts may change while they are judged
    result, pending = _ci_row(candidate.ci_row), _row(candidate.ci_pending, CI_PENDING_KEYS)
    if type(ci) is not str or not _CI_RE.fullmatch(ci):  # before it becomes part of a file name
        raise _Stop("ci name malformed")
    facts = _key2(inbox, sha)
    if facts["sha"] != sha or facts["main"] != main:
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
    if type(committed) is not int or not 0 <= committed <= 999_999_999_999:  # the gate reads twelve digits
        raise _Stop("commit time unreadable")
    if at < committed:
        raise _Stop("key 1 is stale: written before the commit")
    # key 2: the deterministic checks on the exact commit
    if type(main) is not str or not _SHA_RE.fullmatch(main):
        raise _Stop("main sha malformed")
    if main == sha:
        raise _Stop("candidate is already remote main")
    if facts["fast_forward"] is not True:
        raise _Stop("not a fast-forward of remote main")
    if result is None:
        raise _Stop("CI row malformed")
    # exact types: a subclass of str can answer a comparison as it likes
    if type(result["event"]) is not str or type(result["sha"]) is not str \
            or result["event"] != "ci_result" or result["sha"] != sha:
        raise _Stop("CI row is not a result for this sha")
    if type(result["result"]) is not str or result["result"] != "success":
        raise _Stop("CI is not success for this sha")
    if pending is None:
        raise _Stop("CI pending row malformed")
    if any(type(x) is not str for x in (pending["event"], pending["sha"], pending["lane"], result["lane"])) \
            or pending["event"] != "ci_pending" or pending["sha"] != sha or pending["lane"] != result["lane"]:
        raise _Stop("CI pending row is not the one this result answers")
    if type(pending["branch"]) is not str or pending["branch"] != "ci/" + ci:
        raise _Stop("CI ran on another branch than key 1 approves")
    for raw in (candidate.diff, candidate.tree):  # the gate decodes both this way and blocks U+FFFD
        if type(raw) is not bytes:  # a subclass can answer len() and decode() as it likes
            raise _Stop("path check: input is not bytes")
        # an oversized input is not decoded: decide() below refuses it
        if len(raw) <= n6_pushpaths.MAX_INPUT_BYTES and "\ufffd" in raw.decode("utf-8", "replace"):
            raise _Stop("path check: a path is not valid UTF-8 or holds U+FFFD")
    paths = n6_pushpaths.decide(candidate.diff, candidate.tree, NEVER, MANUAL_KEY)
    if paths.verdict == n6_pushpaths.NEEDS_MANUAL_KEY:
        if not h["manual"]:
            raise _Stop("needs Salih's manual key 1: " + "; ".join(paths.reasons[:3]))
    elif paths.verdict != n6_pushpaths.ALLOW:
        raise _Stop("path check: " + "; ".join(paths.reasons[:3]))
    if facts["schema_main"] != [SCHEMA_LINE] or facts["schema_candidate"] != [SCHEMA_LINE]:
        raise _Stop("not exactly one " + SCHEMA_LINE + " line in jarvis/memory.py")


def _publish(root: Path, receipts: Path, sha: str, status: str, written: list[bool | None]) -> tuple[Path, str]:
    """Write the receipt whole or not at all, under a name that is never replaced; returns its path and text.

    ``written[0]`` is ``None`` from just before the rename, and ``False`` again when the rename says no.
    """
    if os.name != "nt":  # elsewhere a rename replaces the file that is there
        raise _Stop("receipts need the Windows rename, which never replaces a file")
    _check_folder(root, receipts)  # again: the judging, and the caller's now(), ran since the first check
    final, tmp = receipts / f"{sha}.json", receipts / f".{sha}.{secrets.token_hex(8)}.tmp"
    text = json.dumps({"sha": sha, "status": status})
    f = open(tmp, "xb")  # before the try: a file that already had this name is not ours to remove
    try:
        with f:
            f.write(text.encode("ascii"))
            f.flush()
            os.fsync(f.fileno())
        written[0] = None
        try:
            os.rename(tmp, final)  # one step, so no crash or failed cleanup leaves a half-published receipt
        except OSError as exc:
            written[0] = False
            if isinstance(exc, FileExistsError):
                raise _Stop("receipt already exists for this sha") from exc
            raise
    except BaseException:
        try:
            tmp.unlink()
        except OSError:  # a leftover temp name is never read; the first error is the reason
            pass
        raise
    return final, text
