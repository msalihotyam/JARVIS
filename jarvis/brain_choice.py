"""BRAINPICK1: Salih's persisted brain pick, <root>\\talk\\state\\brain_choice.json = {"family", "effort"}.

load() never raises: a missing, unreadable, oversized or refused file is None, which keeps the brain config's
own model / effort (today's defaults, Fable at high). save() refuses (fail closed) anything brain_override.choose
refuses, so a bad pick never replaces the file; the write is a temp file + os.replace in the same folder.
"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from jarvis import brain_override

DEFAULT = ("fable", "high")  # what None means: brain_runtime.MODEL / EFFORT stay in the argv
MAX_BYTES = 4096
KEYS = {"family", "effort"}


def path(root):
    return Path(root, "talk", "state", "brain_choice.json")


def load(root, catalog=None):
    """(alias, effort) from the file, or None: the config's defaults stay."""
    try:
        with open(path(root), "rb") as handle:
            raw = handle.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            return None
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, RecursionError):  # UnicodeDecodeError and JSONDecodeError are ValueErrors
        return None
    if type(data) is not dict or set(data) != KEYS:
        return None
    got = brain_override.choose(data["family"], data["effort"], catalog)
    return None if type(got) is brain_override.Refused else got


def save(root, family, effort, catalog=None):
    """(alias, effort) once written, or the Refused: a refused pick leaves the file, and the default, as they were."""
    got = brain_override.choose(family, effort, catalog)
    if type(got) is brain_override.Refused:
        return got
    target = path(root)
    target.parent.mkdir(parents=True, exist_ok=True)
    handle, temp = tempfile.mkstemp(prefix=".brain_choice.", suffix=".tmp", dir=target.parent)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            json.dump({"family": got[0], "effort": got[1]}, out)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp, target)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise
    return got
