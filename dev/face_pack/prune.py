"""E7PACK1: delete old face_pack zips; the newest 3 always stay. Nothing calls it yet but its CLI.

Only a regular file directly in the given folder, with exactly the name build.py
writes (face_pack_<12 hex>.zip), is ours; anything else, links included, is
neither counted nor deleted. "Newest" is the file's modification time, because
the builder gives every zip entry the same fixed date. Zips are not opened.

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
    stuck: tuple  # should go, but the system refused (e.g. the file is open)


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
    return real


def _zips(folder):
    """Names of our zips, newest first; equal times are ordered by name."""
    found = []
    for name in os.listdir(folder):
        if not NAME_RE.fullmatch(name):
            continue
        info = os.lstat(folder / name)
        if stat.S_ISREG(info.st_mode):
            found.append((info.st_mtime_ns, name))
    return [name for _, name in sorted(found, reverse=True)]


def prune(repo_root, folder):
    """Delete all but the KEEP newest zips in folder (not in its subfolders); Pruned or Refusal."""
    try:
        real = _folder(repo_root, folder)
        if isinstance(real, Refusal):
            return real
        names = _zips(real)
        removed, stuck = [], []
        for name in names[KEEP:]:
            try:
                os.unlink(real / name)
                removed.append(name)
            except OSError:
                stuck.append(name)
        return Pruned(tuple(names[:KEEP]), tuple(removed), tuple(stuck))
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
