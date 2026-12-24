"""E7PACK1: delete old face_pack zips; the newest 3 always stay. Nothing calls it yet but its CLI.

Only a regular file directly in the given folder, with exactly the name build.py
writes (face_pack_<12 hex>.zip), is ours; anything else, links and files with a
second hard link included, is neither counted nor deleted. "Newest" is the file's
modification time, because the builder gives every zip entry the same fixed date.
Zips are not opened. Right before each delete the folder and the file are looked
at again: another folder ends the run, another or changed file stays.

Development tool: no product code imports it; no child process, no network.
"""

from __future__ import annotations

import argparse
import os
import re
import stat
import sys
from dataclasses import dataclass
from pathlib import Path

from dev.face_pack.build import Refusal, _out_dir, _say

KEEP = 3
NAME_RE = re.compile(r"face_pack_[0-9a-f]{12}\.zip")


@dataclass(frozen=True)
class Pruned:
    kept: tuple  # zip names, newest first
    removed: tuple
    stuck: tuple  # should go, but the system refused (e.g. the file is open) or it changed since the listing


def _folder(repo_root, folder):
    """The real folder, <repo_root>/build/face_pack or below it, or Refusal."""
    root = Path(repo_root)
    if not root.is_absolute() or root.drive.startswith("\\\\"):
        return Refusal("the repo root must be an absolute local path")
    root = root.resolve()
    real = _out_dir(root, folder)
    if isinstance(real, Refusal):
        return real
    # _out_dir follows a link at build/face_pack to elsewhere in the repo; deleting must not.
    base = root / "build" / "face_pack"
    if real != base and base not in real.parents:
        return Refusal("build/face_pack is a link")
    # Windows paths compare without case; a case-sensitive build folder can hold a second FACE_PACK.
    mine = next(path for path in (real, *real.parents) if path == base)
    if not os.path.samestat(os.lstat(mine), os.lstat(base)):
        return Refusal("the folder is not build/face_pack")
    return real


def _zips(folder):
    """(name, lstat) of our zips, newest first; equal times are ordered by name."""
    found = []
    for name in os.listdir(folder):
        if not NAME_RE.fullmatch(name):
            continue
        info = os.lstat(folder / name)
        if stat.S_ISREG(info.st_mode) and info.st_nlink <= 1:
            found.append((name, info))
    return sorted(found, key=lambda zip_: (zip_[1].st_mtime_ns, zip_[0]), reverse=True)


def _same_folder(folder, seen):
    """True while folder is still the one of ``seen`` and no part of its path became a link."""
    try:
        return os.path.samestat(os.lstat(folder), seen) and Path(os.path.realpath(folder)) == folder
    except OSError:
        return False


def _same_zip(path, seen):
    """True while path is the unchanged file of ``seen`` with no second name; OSError when it is gone."""
    now = os.lstat(path)
    return os.path.samestat(now, seen) and now.st_mtime_ns == seen.st_mtime_ns and now.st_nlink == 1


def prune(repo_root, folder):
    """Delete all but the KEEP newest zips in folder (not in its subfolders); Pruned or Refusal."""
    try:
        real = _folder(repo_root, folder)
        if isinstance(real, Refusal):
            return real
        folder_seen = os.lstat(real)
        zips = _zips(real)
        removed, stuck = [], []
        for name, seen in zips[KEEP:]:
            if not _same_folder(real, folder_seen):
                return Refusal(f"the folder was replaced during the run; zips deleted before that: {len(removed)}")
            try:
                if _same_zip(real / name, seen):
                    os.unlink(real / name)
                    removed.append(name)
                else:
                    stuck.append(name)
            except OSError:
                stuck.append(name)
        return Pruned(tuple(name for name, _ in zips[:KEEP]), tuple(removed), tuple(stuck))
    except Exception as exc:  # noqa: BLE001 - public functions never raise
        return Refusal(f"prune failed: {type(exc).__name__}")


def main(argv=None):
    """CLI: exit 0 when done, 1 when a zip could not be deleted, 2 with the refusal reason."""
    parser = argparse.ArgumentParser(prog="python -m dev.face_pack.prune")
    parser.add_argument("--root", required=True)
    parser.add_argument("--out", required=True)
    try:
        args = parser.parse_args(argv)
    except SystemExit:
        return 2
    except Exception as exc:  # noqa: BLE001 - argparse raises on an argv that is not a list of text
        _say(f"refused: bad arguments: {type(exc).__name__}")
        return 2
    result = prune(args.root, args.out)
    if isinstance(result, Refusal):
        _say(f"refused: {result.reason}")
        return 2
    for label in ("kept", "removed", "stuck"):
        for name in getattr(result, label):
            _say(f"{label}: {name}")
    return 1 if result.stuck else 0


if __name__ == "__main__":
    sys.exit(main())
