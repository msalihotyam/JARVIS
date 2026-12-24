# pyright: strict
"""N6-01: the N6 composition root, read-only sight plus a free-text notes sink.

``compose`` wires the PM26A modules through ``work_ports.build_ports``. ``start`` is the one
N6 entry point; the only mode is ``"sight"``: every port outside ``SIGHT_PORTS`` raises, so N6
acts on nothing and writes nothing but its own notes file. The app never imports this module
(Kit Phase 1 shadow); core policy, protected paths and the two-key main push are untouched.
"""

from __future__ import annotations

import io
import json
import os
import sys
import types
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any, NoReturn

from jarvis import stage_git
from jarvis.memory import SQLiteMemoryStore
from jarvis.memory_import import ProtectedPathError, is_protected_path
from jarvis.memory_import import _final_path  # pyright: ignore[reportPrivateUsage]
from jarvis.work_ports import build_ports

# An allowlist, so a port added to build_ports later is refused until it is judged read-only
# by EFFECT: "applied" is out because work_ports._ref runs update-ref when the ref is absent.
SIGHT_PORTS = frozenset({"clock", "apply_intent", "tree_hash"})
# Most bytes of one file ``N6.read`` takes. A bigger file is refused, the conveyor's event log too (18 MB in
# Dec 2026, about 1.4 MB a day): a lane judged without its oldest events gets KPI rows that are never
# corrected, so a shadow pass that cannot have the whole log judges no lane. Only of N6's own notes, which
# decide no verdict, are the last whole lines in the cap read; a count in them starts at the first line read.
READ_MAX_BYTES = 256 << 20
# The read-only part of stage_git.ALLOWED (update-ref, worktree, pack/index-pack are out).
SIGHT_GIT = frozenset({"rev-parse", "cat-file", "ls-tree", "diff-tree", "for-each-ref",
                       "rev-list", "merge-base"})
# diff-tree may name changes, never print content (-p, --stat, --textconv ... are refused).
_DIFF_TREE_OPTIONS = frozenset({"-r", "-t", "-z", "--root", "--raw", "--name-only",
                                "--name-status", "--no-renames", "--no-commit-id", "--"})
# cat-file only as "cat-file <mode> <object>"; typed modes are out because they peel a tag.
_CAT_FILE_MODES = frozenset({"-t", "-s", "-e", "-p"})


def compose(**wiring: Any) -> types.SimpleNamespace:
    """The full PM26A ports for one run (the write path; N6 itself only ever holds ``sight``)."""
    return build_ports(**wiring)


def _refused(name: str) -> Callable[..., NoReturn]:
    def refuse(*_args: object, **_kwargs: object) -> NoReturn:
        raise PermissionError(f"N6 sight mode is read-only: {name}")
    return refuse


def sight(ports: types.SimpleNamespace) -> types.SimpleNamespace:
    """``ports`` with every port outside ``SIGHT_PORTS`` replaced by one that raises."""
    wired: dict[str, Any] = vars(ports)
    return types.SimpleNamespace(**{name: port if name in SIGHT_PORTS else _refused(name)
                                    for name, port in wired.items()})


def _guard(path: str | os.PathLike[str]) -> Path:
    resolved = Path(path).resolve()
    if is_protected_path(path) or is_protected_path(resolved):
        raise PermissionError(f"N6 sight refuses a protected path: {path}")
    return resolved


def _check_opened(fd: int, path: Path, *, directory: bool = False) -> None:
    """The post-open check on the OPENED handle (memory_import's): ``_guard`` checks the name,
    so a junction swapped in after it, a protected final path or a hardlink shows only here."""
    try:
        final = _final_path(fd, path)
    except ProtectedPathError as exc:
        raise PermissionError(f"N6 cannot verify the opened path: {path}") from exc
    if (os.path.normcase(final) != os.path.normcase(str(path)) or is_protected_path(final)
            or (not directory and os.fstat(fd).st_nlink > 1)):
        raise PermissionError(f"N6 path changed while it was opened: {final}")


def _open_dir(path: Path) -> int:
    """A read-only fd on a directory, no side effect; on Windows it is shared without DELETE,
    so the directory cannot be renamed (or replaced by a junction) while the fd is held. The
    access includes LIST_DIRECTORY: an attributes-only handle is exempt from share checks."""
    if sys.platform == "win32":
        import _winapi
        import msvcrt
        handle = _winapi.CreateFile(str(path), 0x1 | 0x80, 0x1 | 0x2, 0, 3, 0x02000000, 0)
        return msvcrt.open_osfhandle(handle, os.O_RDONLY)
    return os.open(path, os.O_RDONLY)


def _check_operands(repo: Path, args: tuple[str, ...]) -> None:
    """Fail closed on any operand that names, or could peel to, a protected path's content."""
    for arg in args:
        pieces = arg.split(":")[1:]
        # A rev suffix after a path (x.pem^{blob}) hides its name; a %(raw) format prints a blob.
        if "%(" in arg or any(c in piece for piece in pieces for c in "^~{}@"):
            raise PermissionError(f"N6 sight git refuses this operand: {arg}")
        if any(is_protected_path(repo / piece) for piece in (pieces or [arg])):
            raise PermissionError(f"N6 sight git refuses a protected object path: {arg}")
    if args[0] == "diff-tree" and any(a.startswith("-") and a not in _DIFF_TREE_OPTIONS
                                      for a in args[1:]):
        raise PermissionError(f"N6 sight diff-tree prints no content: {args}")
    if args[0] == "cat-file" and (len(args) != 3 or args[1] not in _CAT_FILE_MODES
                                  or args[2].startswith("-")):
        raise PermissionError(f"N6 sight cat-file is only 'cat-file <mode> <object>': {args}")


def _protected_blob(repo: Path, oid: bytes) -> bool:
    """True when HEAD or any ref tip lists ``oid`` under a protected name."""
    # ponytail: ref tips only, not history; walk rev-list --all if a protected blob kept only
    # in an old commit and re-hung under a safe name must also be refused.
    tips = [b"HEAD"] + [line.split()[0] for line in stage_git.run(repo, "for-each-ref").splitlines()]
    for tip in tips:
        try:
            listing = stage_git.run(repo, "ls-tree", "-r", "-z", tip.decode() + "^{tree}")
        except Exception:  # a tip that is not tree-ish (a tag on a blob) lists nothing
            continue
        for entry in listing.split(b"\0"):
            meta, _, name = entry.partition(b"\t")
            if meta.split()[2:3] == [oid] and is_protected_path(repo / name.decode()):
                return True
    return False


class N6:
    """N6 in sight mode: read-only ports, files, reports, events, git and CI files, plus notes."""

    def __init__(self, ports: types.SimpleNamespace, *, store: SQLiteMemoryStore,
                 notes: Path, clock: Callable[[], datetime]) -> None:
        self.ports = ports
        self._store = store
        self._notes = notes
        self._clock = clock

    def read(self, path: str | os.PathLike[str]) -> str:
        """A file, report or local CI result; protected paths and files over the cap are refused, but of
        N6's own notes (READ_MAX_BYTES) the last whole lines within the cap are given."""
        checked = _guard(path)
        cap, data = READ_MAX_BYTES, bytearray()
        # A link can make the notes and the event log one file; that file is the log, whichever name was asked.
        grows = (checked == Path(self._notes).resolve()
                 and not any(name.match("events.jsonl") for name in (Path(path), checked)))
        with checked.open("rb") as source:
            _check_opened(source.fileno(), checked)
            size = os.fstat(source.fileno()).st_size  # the size first, so nothing of a refused file is read
            cut = grows and size > cap
            if cut:
                source.seek(size - cap)
            # A file can grow while it is read: the notes are left there, of any other one byte more tells it.
            room = cap if grows else cap + 1 if size <= cap else 0
            while (left := room - len(data)) > 0 and (piece := source.read(min(1 << 20, left))):
                data += piece
        if grows and size < cap == len(data):
            del data[data.rfind(b"\n") + 1:]  # it grew to the cap meanwhile: its last line can be half read
        if cut:
            del data[:data.find(b"\n") + 1 or None]  # the line the cut went through, or all of it
        if len(data) > cap or (size > cap and not data):
            # Size and cap come last: the runner logs only the end of a failure. Of a file that grew
            # over the cap meanwhile the size is what was read of it.
            raise PermissionError(f"N6 sight refuses {path}: {max(size, len(data))} bytes, over the {cap} byte cap")
        return io.TextIOWrapper(io.BytesIO(data), encoding="utf-8").read()

    def events(self, run_id: str) -> tuple[object, ...]:
        return tuple(self._store.work_events(run_id))

    def git(self, repo: str | os.PathLike[str], *args: str) -> bytes:
        """One read-only plumbing command; stage_git.run still applies its own option checks."""
        if not args or args[0] not in SIGHT_GIT:
            raise PermissionError(f"N6 sight git is read-only: {args[:1]}")
        root = _guard(repo)
        _check_operands(root, args)
        if args[0] != "cat-file":
            return stage_git.run(root, *args)
        # Pin the object once, so the checked name and the read object are the same; a blob is
        # read (any mode) only through a checked <rev>:<path>, never by a bare oid or ref name,
        # and never when a ref tree holds the same blob under a protected name (notes, copies).
        oid = stage_git.run(root, "rev-parse", "--verify", args[2]).decode().strip()
        if stage_git.run(root, "cat-file", "-t", oid).strip() == b"blob" and (
                ":" not in args[2] or _protected_blob(root, oid.encode())):
            raise PermissionError(f"N6 sight refuses this blob: {args[2]}")
        return stage_git.run(root, "cat-file", args[1], oid)

    def note(self, text: str) -> None:
        """Append one free-text note (JSON line, injected clock) to N6's own notes file."""
        if not text.strip():
            raise ValueError("a note needs text")
        notes = _guard(self._notes)
        if notes != self._notes:
            raise PermissionError(f"N6 notes path moved: {notes}")
        # The nearest existing ancestor is pinned and checked by handle BEFORE mkdir/open("a"),
        # so a refused path creates nothing; the file itself is checked again once opened.
        # ponytail: dirs created below the pin (first note only) can still be swapped before
        # the open; the file check then refuses, leaving at most an empty dir/file, never text.
        anchor = next(p for p in notes.parents if p.exists())
        pin = _open_dir(anchor)
        try:
            _check_opened(pin, anchor, directory=True)
            notes.parent.mkdir(parents=True, exist_ok=True)
            with notes.open("a", encoding="utf-8") as sink:
                _check_opened(sink.fileno(), notes)
                sink.write(json.dumps({"at": self._clock().isoformat(), "text": text}) + "\n")
        finally:
            os.close(pin)


def start(*, notes: str | os.PathLike[str], mode: str = "sight", **wiring: Any) -> N6:
    """The N6 entry point. There is no write path: any mode but ``"sight"`` is refused."""
    if mode != "sight":
        raise PermissionError("N6 has no write path; the only mode is sight")
    return N6(sight(compose(**wiring)), store=wiring["store"], notes=_guard(notes),
              clock=wiring["clock"])
