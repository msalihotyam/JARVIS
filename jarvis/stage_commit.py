# pyright: strict
"""Commit what an ended worker left in its stage, so the stage diff and the review see it.

``StageManager.diff`` reads only the committed branch tip. The caller is the
live writer (AC2LIVEWRITER1), once, after its worker has ended.

Each committed file is compared with the file on disk. Git may only read CRLF
as LF, where a ``.gitattributes`` says so: such a line-end edit alone is
``changed=False``. No filter runs, and ``ident`` and ``working-tree-encoding``
are off: where the base uses one of these two, the checkout had rewritten the
file, and an unedited stage is committed as it lies on disk.

The worker owned the stage's ``.git``, so its config, hooks, attributes and
index are never consulted: the tree is built in a scratch repository of our own
that borrows the base from the run repository. The stage only receives the
finished pack and one ref update, both through ``stage_git``.

Limits: the caller names the worker and run that wrote this stage; nothing here
can tell a wrong pair, and a process that outlived its worker is not detected.
On Windows a file's executable bit is taken from the base, since the file system
has none, and a rename that only changes the case of a name (a to A) is not seen:
the answer is ``changed=False`` when nothing else changed.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path

from jarvis import stage_git
from jarvis.workers.base import Worker
from jarvis.write_stage import Stage, StageManager

MAX_BYTES = 256 * 1024 * 1024
_ENTRY_COST = 1024  # Each entry counts this much too, so one cap also bounds their number.
_FILE_MODE = "false" if os.name == "nt" else "true"
_MODES = (b"000000", b"100644", b"100755")
_ATTRIBUTES = b"* -filter -ident -working-tree-encoding\n"  # Wins over every .gitattributes.
_MAX_TIMEOUT = 3600
_MESSAGE = "Worker changes, committed by JARVIS after the worker ended"


@dataclass(frozen=True)
class Refused:
    """No commit: ``input``, ``worker``, ``link``, ``nested_git``, ``too_large``, ``mode``, ``tip_moved`` or ``stage``."""

    reason: str
    detail: str = ""


@dataclass(frozen=True)
class Committed:
    commit: str     # The stage tip; the base itself when nothing changed.
    changed: bool


def _is(value: object, kind: type) -> bool:
    """An isinstance check that the declared types do not make look unnecessary."""
    return isinstance(value, kind)


def _files_refusal(root: Path, max_bytes: int) -> int | Refused:
    """The number of files; links, special files, nested repositories and oversize trees are refused, not followed."""
    total = files = 0
    pending = [root]
    while pending:
        folder = pending.pop()
        with os.scandir(folder) as entries:
            for entry in entries:
                if folder == root and entry.name == ".git":
                    continue
                # Git would leave out what lies beside a nested .git, or record a gitlink.
                if entry.name.casefold() == ".git":
                    return Refused("nested_git")
                info = os.lstat(entry.path)  # DirEntry.stat has no link count on Windows.
                total += _ENTRY_COST + info.st_size
                if total > max_bytes:
                    return Refused("too_large")
                if stage_git._linked(info):  # pyright: ignore[reportPrivateUsage]
                    return Refused("link", "symbolic link or junction")
                if stat.S_ISDIR(info.st_mode):
                    pending.append(Path(entry.path))
                elif not stat.S_ISREG(info.st_mode):
                    return Refused("link", "not a regular file")
                elif info.st_nlink != 1:
                    return Refused("link", "hard-linked file")
                else:
                    files += 1
    return files


def _blob_id(data: bytes) -> bytes:
    return hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest().encode()


def _same_content(root: Path, index: bytes, files: int) -> bool:
    """Whether the index (``ls-files -s -z``) holds every file as it is, or with its CRLF read as LF."""
    entries = index.split(b"\0")[:-1]
    if len(entries) != files:
        return False
    for entry in entries:
        meta, name = entry.split(b"\t", 1)
        data = (root / os.fsdecode(name)).read_bytes()
        if meta.split()[1] not in (_blob_id(data), _blob_id(data.replace(b"\r\n", b"\n"))):
            return False
    return True


def _commit(manager: StageManager, stage: Stage, max_bytes: int) -> Committed | Refused:
    git = manager._git  # pyright: ignore[reportPrivateUsage]
    manager._validate(stage)  # pyright: ignore[reportPrivateUsage]
    tip = manager._claim(stage)  # pyright: ignore[reportPrivateUsage]
    # Every stage_git call first refuses a .git that could send Git elsewhere;
    # done here so that a changed .git is refused even when no file changed.
    stage_git.run(stage.path, "cat-file", "-e", stage.base, timeout=manager.timeout)
    files = _files_refusal(stage.path, max_bytes)
    if isinstance(files, Refused):
        return files
    trusted = manager.root.parent / (manager.root.name + "-repos") / stage.branch.split("/")[1]
    stage_git.run(trusted, "cat-file", "-e", stage.base, timeout=manager.timeout)
    with tempfile.TemporaryDirectory(prefix="jarvis-stage-commit-", ignore_cleanup_errors=True) as tmp:
        scratch = Path(tmp).resolve()
        git(scratch, "init", "--template=")
        info = scratch / ".git" / "objects" / "info"
        info.mkdir(exist_ok=True)
        (info / "alternates").write_bytes(os.fsencode((trusted / ".git" / "objects").as_posix()) + b"\n")
        (scratch / ".git" / "info").mkdir(exist_ok=True)
        (scratch / ".git" / "info" / "attributes").write_bytes(_ATTRIBUTES)
        git(scratch, "read-tree", stage.base)
        # -f: an ignore file, which the worker may write, must not hide work from the review.
        # core.longpaths: without it Git for Windows skips a folder whose path is too long and still exits 0.
        git(scratch, "-c", f"core.fileMode={_FILE_MODE}", "-c", "core.longpaths=true",
            f"--work-tree={stage.path}", "add", "-A", "-f")
        tree = git(scratch, "write-tree").decode().strip()
        raw = git(scratch, "diff-tree", "-r", "--raw", "--no-renames", stage.base, tree)
        for line in raw.splitlines():  # The rule of StageManager.diff, before anything is written.
            old, new = line[1:7], line[8:14]
            if old not in _MODES or new not in _MODES or old != new and b"000000" not in (old, new):
                return Refused("mode", line.decode("utf-8", "replace")[-80:])
        # Whatever else Git changes, or leaves out with only a warning, must not get past the review.
        if not _same_content(stage.path, git(scratch, "ls-files", "-s", "-z"), files):
            return Refused("stage", "git changed the content of a file")
        if not raw:
            return Committed(stage.base, False) if tip == stage.base else Refused("tip_moved")
        # The base's own time instead of a clock: a retry after a crash makes the same commit.
        when = git(scratch, "rev-list", "--max-count=1", "--timestamp", stage.base).split()[0].decode()
        who = f"JARVIS <jarvis@localhost> {when} +0000"
        body = f"tree {tree}\nparent {stage.base}\nauthor {who}\ncommitter {who}\n\n{_MESSAGE}\n"
        commit = git(scratch, "hash-object", "-t", "commit", "-w", "--stdin", input=body.encode()).decode().strip()
        if tip not in (stage.base, commit):
            return Refused("tip_moved")
        pack = git(scratch, "pack-objects", "--revs", "--stdout", "-q", input=f"{commit}\n^{stage.base}\n".encode())
    stage_git.run(stage.path, "index-pack", "--strict", f"--max-input-size={max_bytes}", "--stdin",
                  input=pack, timeout=manager.timeout)
    # The old value makes Git refuse a tip that moved since it was read.
    stage_git.run(stage.path, "update-ref", f"refs/heads/{stage.branch}", commit, tip, timeout=manager.timeout)
    return Committed(commit, True)


def commit_stage(manager: StageManager, stage: Stage, worker: Worker, run_id: str,
                 *, max_bytes: int = MAX_BYTES) -> Committed | Refused:
    """Commit the working tree of ``stage`` as one JARVIS commit on its base; never raises.

    Only a worker whose status is exactly ``exited`` is committed: a running or
    stopped one may have left half an edit.
    """
    if (type(manager) is not StageManager or type(stage) is not Stage
            or not _is(stage.path, Path) or not _is(stage.target, Path)
            or type(stage.branch) is not str or type(stage.base) is not str
            or re.fullmatch(r"[0-9a-f]{40}", stage.base) is None
            or not _is(worker, Worker) or type(run_id) is not str
            or type(max_bytes) is not int or max_bytes < 1):
        return Refused("input")
    timeout: object = manager.timeout
    if type(timeout) not in (int, float) or not 0 < manager.timeout <= _MAX_TIMEOUT:
        return Refused("input", "the timeout is no number of seconds up to 3600")
    try:
        status: object = worker.status(run_id)
    except Exception as exc:  # A worker may fail in any way; none of them proves that it ended.
        return Refused("worker", type(exc).__name__)
    if type(status) is not str or status != "exited":
        return Refused("worker", str(status)[:80] if type(status) is str else "no status")
    try:
        return _commit(manager, stage, max_bytes)
    # RuntimeError: StageError, StageGitError and the TrustedExecutableError of a replaced git.
    except (RuntimeError, OSError, ValueError) as exc:
        return Refused("stage", (str(exc) or type(exc).__name__)[:200])
