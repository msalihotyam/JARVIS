"""Talk box store (BRAINTOOLSRV1B): the brain tool server's ``propose`` writer.

``store_for(layout)`` returns ``store(data) -> name``: the record bytes land as
``<inbox>/<name>.json``, written first to ``<name>.part`` (opened "xb") and
published with ``os.link``, so an existing file or link at the target name is
never overwritten or followed. Only bytes up to the brain tool server's record
cap are accepted. A refusal is a ``Refused`` value; the one raise is after
three name collisions in a row (the tool server turns it into store_failed).
"""

from __future__ import annotations

import collections
import hashlib
import json
import os
import re
import stat
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from jarvis import brain_tools, talk_home

TRIES = 3
_NAME = re.compile(r"[A-Za-z0-9_.-]{1,64}")
# PROPOSEDEDUPE1: (turn id, sha256 of the record bytes) -> first record name; dot-named, outside "<name>.json"
STATE = ".propose-dedupe"
MAX_STATE_BYTES = 64 * 1024
MAX_ENTRIES = 128  # oldest rows drop first; a turn proposes at most brain_tools.MAX_PROPOSALS
MAX_TURN_CHARS = 256
_SHA = re.compile(r"[0-9a-f]{64}")
_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


@dataclass(frozen=True)
class Refused:
    reason: str


def new_name() -> str:
    return "rec-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:8]


def open_box(root, *, turn=None):
    """talk_home.ensure(root) then store_for: a store callable or a Refused, never a raise."""
    try:
        home = talk_home.ensure(root)
    except Exception:  # ensure is guarded; fail closed anyway
        return Refused("HOME_FAILED")
    if type(home) is not talk_home.Layout:
        return Refused(str(getattr(home, "code", "HOME_REFUSED")))
    return store_for(home, turn=turn)


def store_for(home, *, name=new_name, turn=None):
    """A store writing only inside home.inbox, or Refused if home is not a real talk_home Layout.

    PROPOSEDEDUPE1: with ``turn`` (a callable answering the turn id str, or a refusal), the same
    bytes proposed again in the same turn store nothing and answer the first record's name.
    ``store.failed`` counts state files that could not be read or written (dedupe then off)."""
    try:
        ok = type(home) is talk_home.Layout and talk_home.layout(home.root) == home
    except Exception:
        ok = False
    if not ok:
        return Refused("not_a_layout")
    inbox = home.inbox
    state = os.path.join(inbox, STATE)

    def store(data):
        if type(data) is not bytes or len(data) > brain_tools.MAX_RECORD_BYTES:
            return Refused("bad_record")
        key = _turn_of(turn)
        entries = None
        if key is not None:
            digest = hashlib.sha256(data).hexdigest()
            entries = _load(state)
            if entries is None:
                store.failed["state_unreadable"] += 1
                entries = []
            for row in entries:
                if row["turn"] == key and row["sha256"] == digest:
                    return row["name"]
        for _ in range(TRIES):
            stem = name()
            if type(stem) is not str or not _NAME.fullmatch(stem) or stem.startswith("."):
                return Refused("bad_name")
            outcome = _publish(inbox, stem, data)
            if outcome is not None:
                if entries is not None and type(outcome) is str:  # the record first, then the state
                    rows = (entries + [{"turn": key, "sha256": digest, "name": outcome}])[-MAX_ENTRIES:]
                    if not _save(inbox, state, rows):
                        store.failed["state_write_failed"] += 1
                return outcome
        raise FileExistsError("no free record name after %d tries" % TRIES)

    store.failed = collections.Counter()
    return store


def _turn_of(turn):
    """The turn id str, or None (no turn callable, a refusal, a raise or a bad id): no dedupe."""
    if turn is None:
        return None
    try:
        got = turn()
    except Exception:
        return None
    return got if type(got) is str and 0 < len(got) <= MAX_TURN_CHARS else None


def _load(state):
    """The state's entries ([] when absent), or None when it is not a plain, small, well-formed file."""
    try:
        st = os.lstat(state)
    except FileNotFoundError:
        return []
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or getattr(st, "st_file_attributes", 0) & _REPARSE or st.st_size > MAX_STATE_BYTES:
        return None  # a link, junction, folder or oversized file is never read
    try:
        with open(state, "rb") as fh:
            raw = fh.read(MAX_STATE_BYTES + 1)
    except OSError:
        return None
    if len(raw) > MAX_STATE_BYTES:
        return None
    try:
        doc = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    if type(doc) is not dict or set(doc) != {"version", "entries"} or type(doc["version"]) is not int or doc["version"] != 1:
        return None
    rows = doc["entries"]
    if type(rows) is not list or len(rows) > MAX_ENTRIES or not all(_row(r) for r in rows):
        return None
    return rows


def _unique(pairs):
    """A JSON object with no repeated key (any depth); a repeat raises ValueError, so the state is unreadable."""
    doc = dict(pairs)
    if len(doc) != len(pairs):
        raise ValueError("duplicate key")
    return doc


def _row(row):
    return (type(row) is dict and set(row) == {"turn", "sha256", "name"}
            and all(type(v) is str for v in row.values())
            and 0 < len(row["turn"]) <= MAX_TURN_CHARS and _SHA.fullmatch(row["sha256"]) is not None
            and _NAME.fullmatch(row["name"]) is not None and not row["name"].startswith("."))


def _save(inbox, state, rows):
    """Write the state whole via a new .part and os.replace (replaces a link, never follows it)."""
    part = os.path.join(inbox, "." + uuid.uuid4().hex + ".part")
    data = json.dumps({"version": 1, "entries": rows}, ensure_ascii=True).encode("ascii")
    try:
        with open(part, "xb") as fh:
            fh.write(data)
        os.replace(part, state)
    except OSError:
        _drop(part)
        return False
    return True


def _publish(inbox, stem, data):
    """stem on success, a Refused on an I/O error, None when the name is taken."""
    part = os.path.join(inbox, stem + ".part")
    try:
        fh = open(part, "xb")  # O_EXCL: never opens an existing file or link
    except FileExistsError:
        return None
    except OSError:
        return Refused("write_failed")  # not created by us: nothing to remove
    try:
        with fh:
            fh.write(data)
        os.link(part, os.path.join(inbox, stem + ".json"))  # fails if anything (file or link) is there
    except FileExistsError:
        _drop(part)
        return None
    except OSError:
        _drop(part)
        return Refused("write_failed")
    _drop(part)  # the record is published either way; a stray .part is only litter
    return stem


def _drop(part):
    try:
        os.unlink(part)
    except OSError:
        pass
