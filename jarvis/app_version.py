"""E7VER1: which commit a checkout holds, which one the running service started with, same / old / unknown.

read_commit reads the git files itself (no process): .git as a folder or a worktree pointer file, HEAD on
a branch or detached, a loose ref before packed-refs. Only the exact form git writes is accepted; anything
else is Refused, never guessed. It names the commit only: uncommitted changes in the files are not seen.
A copy made by app_store has no .git: there <commit>/manifest.json beside the code folder names the commit.
record / read_running keep one closed schema-1 record, <realpath(root)>/build/app/running.json. It is not
in build/run: run_registry.read_all refuses that whole folder on a foreign file. A record left by another
process never answers for the one asked about (pid AND creation time, as in run_registry).
The record proves nothing about who wrote it: anyone who can write that file can name any commit.
compare says OLD when both commits are known and differ; it does not know which of them is newer.
Stdlib only, no network, no default path; no public function raises (a typed Refused instead).
"""
from __future__ import annotations

import json
import os
import re
import stat
import uuid
from dataclasses import dataclass
from pathlib import PurePath
from typing import cast

from jarvis.run_registry import BOM, FILETIME_MAX, PID_MAX, PID_MIN, Ok, Refused

SAME, OLD, UNKNOWN = "same", "old", "unknown"
SCHEMA = 1
KEYS = frozenset(("schema", "commit", "pid", "create_time", "root"))
CAP = 4096  # bytes read at most of the record, a pointer file, HEAD or a loose ref
PACKED_CAP = 4 * 1024 * 1024  # bytes read at most of packed-refs
LIST_CAP = 16 * 1024 * 1024  # bytes read at most of a stored copy's list, as in app_store

_SHA = re.compile(r"(?!0{40})[0-9a-f]{40}")  # the all-zero id means "no commit" in git
_HASH = re.compile(r"[0-9a-f]{64}")
#: A name that Windows takes for a device in every folder, also with an ending: "NUL", "con.txt".
_DEVICE = re.compile(r"(?:con|prn|aux|nul|conin\$|conout\$|(?:com|lpt)[1-9¹²³]) *(?:\..*)?", re.IGNORECASE | re.DOTALL)
_PART = rb"(?![^/\n]*\.lock[/\n])[A-Za-z0-9_+@#=-]+(?:\.[A-Za-z0-9_+@#=-]+)*"  # no "..", no edge dot
_HEAD_REF = re.compile(rb"ref: (refs/heads/" + _PART + rb"(?:/" + _PART + rb")*)\n")
_PACKED_LINE = re.compile(rb"([0-9a-f]{40}) (refs/[^\x00-\x20\x7f]+)|\^[0-9a-f]{40}")


@dataclass(frozen=True)
class Commit:
    sha: str


@dataclass(frozen=True)
class Running:
    commit: str
    pid: int
    create_time: int


def _remote(text):
    """Whether text is a share or device path: two separators first, in either spelling."""
    return text[:2].replace("\\", "/") == "//"


def _root(path):
    """The real path of an absolute local str path, else None: a relative one would mean the current folder."""
    try:
        text = os.fspath(path)
        if type(text) is not str or not os.path.isabs(text) or _remote(text):  # before anything is opened
            return None
        real = os.path.realpath(text)
        return None if _remote(real) else real  # a mapped drive or a link can still lead to a share
    except (TypeError, ValueError, OSError):
        return None


def _dangling(path):
    """Whether a missing path is missing because it, or a folder on the way, is a link without a target."""
    for entry in (path, *PurePath(path).parents):
        if os.path.lexists(entry):
            return not os.path.exists(entry)
    return False


def _still(src, path):
    """Whether path still names the file that is open as src."""
    try:
        return os.path.samestat(os.fstat(src.fileno()), os.stat(path))
    except OSError:  # gone meanwhile: not the same as never there
        return False


def _read(path, cap, seen=None):
    """The bytes of a regular file, the one of the stat ``seen`` if given; None when there is none, else Refused."""
    try:
        if not stat.S_ISREG(os.stat(path).st_mode):
            return Refused("not a file")
        with open(path, "rb") as src:
            if seen is not None and not os.path.samestat(os.fstat(src.fileno()), seen):
                return Refused("file changed")
            raw = src.read(cap + 1)
            if not _still(src, path):  # a link that came and went, or another file put in its place
                return Refused("file changed")
    except FileNotFoundError:
        return Refused("dangling link") if _dangling(path) else None
    except (OSError, ValueError) as exc:
        return Refused(f"read: {type(exc).__name__}")
    return raw if len(raw) <= cap else Refused("too large")


def _is_sha(value):
    return type(value) is str and _SHA.fullmatch(value) is not None


def _commit(raw):
    """b"<40 hex>\\n" -> Commit, else None."""
    text = raw.decode("latin-1")
    return Commit(text[:-1]) if text.endswith("\n") and _is_sha(text[:-1]) else None


def _follow(raw, prefix, base):
    """The folder a git pointer file names, seen from base; None unless it is one plain local path."""
    if not raw.startswith(prefix) or not raw.endswith(b"\n"):
        return None
    try:
        text = raw[len(prefix):-1].decode("utf-8")
    except UnicodeDecodeError:
        return None
    if not text or any(ord(char) < 32 for char in text):
        return None
    if _remote(text):
        return None
    if os.path.splitdrive(text)[0] and not os.path.isabs(text):  # "D:meta": the current folder of that drive
        return None
    return os.path.join(base, text)


def read_commit(checkout):
    """The commit HEAD of this checkout names -> Commit | Refused(reason); never raises."""
    try:
        return _read_commit(checkout)
    except Exception as exc:
        return Refused(f"unexpected: {type(exc).__name__}")


def _read_commit(checkout):
    real = _root(checkout)
    if real is None:
        return Refused("root")
    git = os.path.join(real, ".git")
    if not os.path.isdir(git):  # a linked worktree: "gitdir: <folder>"
        raw = _read(git, CAP)
        if type(raw) is not bytes:
            return raw or _stored(real)
        git = _follow(raw, b"gitdir: ", real)
        if git is None:
            return Refused("gitdir")
    head = _read(os.path.join(git, "HEAD"), CAP)
    if type(head) is not bytes:
        return head or Refused("no HEAD")
    detached = _commit(head)
    if detached:
        return detached
    ref = _HEAD_REF.fullmatch(head)
    if ref is None:
        return Refused("HEAD")
    common = git
    raw = _read(os.path.join(git, "commondir"), CAP)  # a linked worktree keeps its branches elsewhere
    if type(raw) is Refused:
        return raw
    if raw is not None:
        common = _follow(raw, b"", git)
        if common is None:
            return Refused("commondir")
    found = _read_ref(common, ref.group(1))
    if type(found) is Commit and _read_ref(common, ref.group(1)) != found:  # a commit or a pack meanwhile
        return Refused("ref changed")
    if type(found) is Commit and _read(os.path.join(git, "HEAD"), CAP) != head:  # another branch meanwhile
        return Refused("HEAD changed")
    return found


def copy_list(body: object, sha: str) -> tuple[int, dict[str, str]] | None:
    """The order and the file hashes of a whole app_store list for sha, else None; app_store reads with it too."""
    if type(body) is not dict:
        return None
    fields = cast("dict[str, object]", body)
    if fields.keys() != {"schema", "commit", "order", "files"}:
        return None
    schema, commit, order, files = fields["schema"], fields["commit"], fields["order"], fields["files"]
    if type(schema) is not int or schema != 1 or type(commit) is not str or commit != sha:
        return None
    if type(order) is not int or order < 1 or type(files) is not dict:
        return None
    hashes = cast("dict[object, object]", files)
    if not all(type(one) is str and _HASH.fullmatch(one) for one in hashes.values()):
        return None
    if not all(type(name) is str and _inside(name) for name in hashes):
        return None
    return order, cast("dict[str, str]", hashes)


def _inside(name: str) -> bool:
    """Whether name is a relative path with "/" that stays in its folder, as Windows reads it too: no device,
    no control character and none that Windows cannot store."""
    return not re.search(r'[\\:*?"<>|\x00-\x1f\x7f-\x9f]', name) and all(
        part and part[-1] not in ". " and not _DEVICE.fullmatch(part) for part in name.split("/"))


def _stored(real):
    """The commit of a finished app_store copy, <commit>/app; an unfinished one has another folder name."""
    copy, name = os.path.split(real)
    sha = os.path.basename(copy)
    if name != "app" or not _is_sha(sha):
        return Refused("no .git")
    path = os.path.join(copy, "manifest.json")
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return Refused("no copy list")
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return Refused("copy list linked")
    raw = _read(path, LIST_CAP, info)
    if type(raw) is not bytes:
        return raw or Refused("no copy list")
    try:
        body = json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs)
    except (ValueError, RecursionError):
        return Refused("copy list")
    return Commit(sha) if copy_list(body, sha) else Refused("copy list")


def _read_ref(common, name):
    loose = _read(os.path.join(common, *name.decode("ascii").split("/")), CAP)
    if type(loose) is Refused:
        return loose
    if loose is not None:  # a broken loose ref is never answered from packed-refs: that value may be older
        return _commit(loose) or Refused("ref")
    packed = _read(os.path.join(common, "packed-refs"), PACKED_CAP)
    if type(packed) is not bytes:
        return packed or Refused("no ref")
    if packed and not packed.endswith(b"\n"):  # cut off: the last name may be only the start of another
        return Refused("packed-refs")
    found = None
    for number, line in enumerate(packed.split(b"\n")[:-1]):
        if number == 0 and line.startswith(b"# pack-refs "):
            continue
        match = _PACKED_LINE.fullmatch(line)
        if match is None:
            return Refused("packed-refs")
        if match.group(2) == name:
            if found is not None:
                return Refused("packed-refs")
            found = match.group(1)
    if found is None:
        return Refused("no ref")
    return _commit(found + b"\n") or Refused("packed-refs")


def _place(real):
    """The record's path under real; None when a link or junction on the way leads elsewhere."""
    path = os.path.join(real, "build", "app", "running.json")
    return path if os.path.normcase(os.path.realpath(path)) == os.path.normcase(path) else None


def _pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    body = dict(pairs)
    if len(body) != len(pairs):
        raise ValueError("duplicate key")
    return body


def _process(pid, create_time):
    """The reason these do not name one process; None when they do."""
    if type(pid) is not int or not PID_MIN <= pid <= PID_MAX:
        return "pid"
    if type(create_time) is not int or not 0 < create_time <= FILETIME_MAX:
        return "create_time"
    return None


def _check(body, real):
    """The reason body is not a valid record of real; None when it is."""
    if type(body) is not dict:
        return "not an object"
    if set(body) != KEYS:
        return "keys"
    if type(body["schema"]) is not int or body["schema"] != SCHEMA:
        return "schema"
    if not _is_sha(body["commit"]):
        return "commit"
    if body["root"] != real:
        return "root"
    return _process(body["pid"], body["create_time"])


def record(root, commit, pid, create_time):
    """Write that this process (pid, creation time) started with commit -> Ok(path) | Refused; never raises.

    commit is read_commit's answer; a Refused one is not recorded."""
    try:
        return _record(root, commit, pid, create_time)
    except Exception as exc:
        return Refused(f"unexpected: {type(exc).__name__}")


def _record(root, commit, pid, create_time):
    real = _root(root)
    if real is None:
        return Refused("root")
    if type(commit) is not Commit:
        return Refused("commit")
    body = {"schema": SCHEMA, "commit": commit.sha, "pid": pid, "create_time": create_time, "root": real}
    why = _check(body, real)
    if why:
        return Refused(why)
    data = json.dumps(body).encode("utf-8")
    if len(data) > CAP:
        return Refused("too large")
    path = _place(real)
    if path is None:
        return Refused("link")
    tmp = f"{path}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "wb") as out:
            out.write(data)
        os.replace(tmp, path)
    except Exception as exc:
        try:
            os.remove(tmp)
        except OSError:  # the tmp file was never created
            pass
        return Refused(f"write: {type(exc).__name__}")
    if _place(real) is None:  # a link was put on the way after the first check
        return Refused("link")
    return Ok(path)


def read_running(root, pid, create_time):
    """The record of exactly this live process -> Running | Refused(reason); never raises.

    pid and create_time are the live service's own (its run_registry record), not taken from this file."""
    try:
        return _read_running(root, pid, create_time)
    except Exception as exc:
        return Refused(f"unexpected: {type(exc).__name__}")


def _read_running(root, pid, create_time):
    real = _root(root)
    if real is None:
        return Refused("root")
    why = _process(pid, create_time)
    if why:
        return Refused(why)
    path = _place(real)
    if path is None:
        return Refused("link")
    raw = _read(path, CAP)
    if _place(real) is None:  # a link was put on the way after the first check
        return Refused("link")
    if type(raw) is not bytes:
        return raw or Refused("no record")
    if raw.startswith(BOM):
        return Refused("bom")
    try:
        body = json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs)
    except (ValueError, RecursionError):  # not UTF-8, not JSON, or a key given twice
        return Refused("bad json")
    why = _check(body, real)
    if why:
        return Refused(why)
    if (body["pid"], body["create_time"]) != (pid, create_time):
        return Refused("other process")
    return Running(body["commit"], pid, create_time)


def compare(running, commit):
    """read_running's and read_commit's answers -> SAME | OLD | UNKNOWN; any doubt is UNKNOWN."""
    if type(running) is not Running or type(commit) is not Commit:
        return UNKNOWN
    if not _is_sha(running.commit) or not _is_sha(commit.sha):
        return UNKNOWN
    if _process(running.pid, running.create_time):  # not from read_running
        return UNKNOWN
    return SAME if running.commit == commit.sha else OLD
