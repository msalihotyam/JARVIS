"""AC3CARD1: ledger rows of one work run to one bounded, redacted ``job_detail`` row, and its snapshot file.

The work child, which owns the ledger, calls ``build_row`` and ``write_snapshot``; the service only calls
``read_snapshot`` and never opens the ledger. Text safety is ``job_status.build_card`` with an injected redactor
plus the local-path marker of ``contracts``; on top, a word with a slash stays only as an https link or "3/5".
Nothing here raises on bad input, and no path has a default. Not wired yet.

Only whole colour codes are taken out of a text; any other control character except tab and line breaks holds all
of it. Known limits: a token cut on purpose with characters that do not belong to it is not seen, nor one cut both by
a real colour code and by a code made of its own characters; and once the codes are out a token right after a letter
or digit is seen only as far as the redactor sees it there.
"""

from __future__ import annotations

import json
import os
import re
import stat
import tempfile
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

from jarvis import job_registry as jr
from jarvis.contracts import REDACTED_PATH, redact_local_paths
from jarvis.job_status import ELLIPSIS, FIELD_LIMIT, INPUT_LIMIT, SECRET_LINE, Refused, _canon, build_card
from jarvis.work_ledger import (
    TERMINAL_RUN_STATES,
    TERMINAL_STEP_STATES,
    WAIT_RUN_STATES,
    StepState,
    WorkRun,
    WorkStep,
)

# Row text field -> (cap, the build_card field that makes it safe).
TEXTS = {
    "step": (120, "last_verified_step"),
    "next": (120, "next_step"),
    "blocked": (120, "current_blocker"),
    "preview": (600, "latest_output"),
}
ROW_KEYS = frozenset(TEXTS) | {"id", "done", "total", "at", "openable"}
MAX_STEPS = 999
# A row at every cap in \uXXXX form is about 12 KB, so a valid row always fits.
SNAPSHOT_CAP = 16 * 1024
# Windows refuses a replace while a reader holds the file, so it is tried again after these waits.
REPLACE_WAITS = (0.01, 0.02, 0.05, 0.1, 0.2)

# The one colour code our tools write. Any other code is never repaired: what is left of it holds the whole text.
_COLOUR = re.compile(r"\x1b\[([0-9;]{0,16})m")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_LOOK_ALIKES = "⁄∕∖⧵⧸⧹╱╲⟋⟍"  # of a slash; NFKC keeps them
_SLASH = re.compile(rf"[\\/{_LOOK_ALIKES}]")
_COUNT = re.compile(r"[0-9]+[/⁄][0-9]+")
_HTTPS = re.compile(rf"https://[\w.-]+(?::[0-9]+)?(?:[/?#][^\s\\:{_LOOK_ALIKES}]*)?")
_DRIVE = re.compile(r"\W*[a-z]:.", re.IGNORECASE)


def _stamp(at):
    """The canonical UTC second of an aware datetime; None for anything else."""
    if type(at) is not datetime or at.utcoffset() is None:
        return None
    return at.astimezone(timezone.utc).isoformat(timespec="seconds")


def _word(match):
    """The word itself when it cannot name a local path, else REDACTED_PATH for all of it."""
    word = match[0]
    if REDACTED_PATH in word:
        stays = False
    elif _SLASH.search(word):
        stays = _COUNT.fullmatch(word) or _HTTPS.fullmatch(word)
    else:
        stays = not _DRIVE.match(word)
    return word if stays else REDACTED_PATH


def _clean(name, text, redact):
    """The card-safe form of one text, cut only by build_card; SECRET_LINE when any form of it reads as a secret."""
    field = TEXTS[name][1]

    def card(form):
        return getattr(build_card({field: form}, redact=redact), field) or ""

    if len(text) > INPUT_LIMIT or len(folded := unicodedata.normalize("NFKC", text)) > INPUT_LIMIT:
        return SECRET_LINE
    codeless = _COLOUR.sub("", folded)
    if _CONTROL.search(codeless):
        return SECRET_LINE
    # A code can stand inside a token, part it from a word, or be made of its own digits and "m" (then only the
    # opener goes). NFKC can put letters in front of a token, so the text as given is decided too. Paths are still in
    # these forms: the path marker can take the first part of a token with it and leave the rest unseen.
    ways = ("", " ", lambda code: code[1].replace(";", "") + "m")
    forms = {_COLOUR.sub(way, base) for base in (text, folded) for way in ways}
    if any(card(form) == SECRET_LINE for form in forms):
        return SECRET_LINE
    plain = unicodedata.normalize("NFKC", _canon(codeless))
    return card(re.sub(r"\S+", _word, redact_local_paths(plain)))


def _limit(name):
    return min(TEXTS[name][0], FIELD_LIMIT)


def _stands(name, shown, redact):
    """True when ``shown`` passes ``_clean`` unchanged; our cut mark counts only at the exact limit."""
    cut = len(shown) == _limit(name) and shown.endswith(ELLIPSIS)
    body = shown[:-1].rstrip() if cut else shown
    return _clean(name, body, redact) == body


def _safe(texts, redact):
    """Card-safe, capped texts. Each full text is decided before any cut; what stays doubtful is SECRET_LINE."""
    out = {}
    for name, text in texts.items():
        shown = _clean(name, text, redact)
        if len(shown) > _limit(name):
            body = shown[: _limit(name) - 1]
            shown = body + ELLIPSIS
            head, _, last = body.rpartition(" ")
            if _SLASH.search(last) and not _stands(name, shown, redact):  # a link or count cut in two goes
                shown = head + "..."
        # A cut can make a new link or secret shape, so the shown text must pass unchanged too.
        out[name] = shown if _stands(name, shown, redact) else SECRET_LINE
    return out


def _row_ok(row):
    """True only for exactly ROW_KEYS, exact types, texts within the caps and a canonical time."""
    try:  # a row that is no dict, or a time that is no text, raises below and is refused
        return (
            set(row) == ROW_KEYS
            and jr._id_ok(row["id"])
            and all(type(row[n]) is str and len(row[n]) <= cap for n, (cap, _) in TEXTS.items())
            and type(row["openable"]) is bool
            and type(row["done"]) is int
            and type(row["total"]) is int
            and 0 <= row["done"] <= row["total"] <= MAX_STEPS
            and _stamp(datetime.fromisoformat(row["at"])) == row["at"]
        )
    except Exception:
        return False


def build_row(run, steps, *, job_id, at, redact, blocked="", preview="", openable=False):
    """One job_detail row from a WorkRun and its latest WorkStep rows, or Refused.

    ``at`` is when the row is true: a run's own ``updated_at`` stands still while its steps advance.
    ``blocked`` is the caller's reason; without one a waiting run shows its state.
    """
    try:
        if type(run) is not WorkRun or type(steps) not in (list, tuple):
            return Refused("bad_ledger_rows")
        steps = tuple(steps)  # the caller's list may change while it is checked
        if any(type(s) is not WorkStep or s.run_id != run.run_id for s in steps):
            return Refused("bad_ledger_rows")
        if len({s.key for s in steps}) != len(steps):
            return Refused("bad_ledger_rows")
        steps = sorted(steps, key=lambda s: s.ordinal)
        live = [] if run.state in TERMINAL_RUN_STATES else steps
        open_steps = [s for s in live if s.state not in TERMINAL_STEP_STATES]
        if blocked == "" and run.state in WAIT_RUN_STATES:
            blocked = run.state.value.replace(":", " ")
        texts = {
            "step": next((s.slug for s in open_steps if s.state is not StepState.PENDING), ""),
            "next": next((s.slug for s in open_steps if s.state is StepState.PENDING), ""),
            "blocked": blocked,
            "preview": preview,
        }
        if any(type(t) is not str for t in texts.values()):
            return Refused("bad_text")
        row = {
            "id": job_id,
            **_safe(texts, redact),
            "done": sum(s.state is StepState.ACCEPTED for s in steps),
            "total": len(steps),
            "at": _stamp(at),
            "openable": openable,
        }
        return row if _row_ok(row) else Refused("bad_row")
    except Exception:
        return Refused("build_failed")


def _replace(temp, target):
    for wait in REPLACE_WAITS:
        try:
            return os.replace(temp, target)
        except PermissionError:
            time.sleep(wait)
    return os.replace(temp, target)


def write_snapshot(path, run_id, row):
    """Replace the snapshot at ``path`` with a ``build_row`` row; True or Refused. The old file survives a failure."""
    row = dict(row) if type(row) is dict else None  # the caller's row may change while it is checked
    if not jr._id_ok(run_id) or not _row_ok(row):
        return Refused("bad_argument")
    try:
        target = Path(path)
        if not target.name:
            return Refused("snapshot_not_written")
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(prefix=".", suffix=".tmp", dir=target.parent)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write((json.dumps({"run": run_id, "row": row}) + "\n").encode("ascii"))
            _replace(temp, target)
        finally:
            Path(temp).unlink(missing_ok=True)
        return True
    except Exception:
        return Refused("snapshot_not_written")


def _regular(st):
    """A regular file that is no link and no other Windows reparse point."""
    reparse = getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    return stat.S_ISREG(st.st_mode) and not reparse


def _no_dupes(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("duplicate key")
    return data


def read_snapshot(path, *, run_id, job_id, now, max_age_s, redact):
    """The row of exactly this run and job, at most ``max_age_s`` old, checked again; otherwise Refused."""
    try:
        if not jr._id_ok(run_id) or not jr._id_ok(job_id) or _stamp(now) is None:
            return Refused("bad_argument")
        if type(max_age_s) is not int or max_age_s <= 0:
            return Refused("bad_argument")
        try:
            path = Path(path)
            if not _regular(os.lstat(path)):
                return Refused("snapshot_unreadable")
            with open(path, "rb") as handle:
                raw = handle.read(SNAPSHOT_CAP + 1)
        except FileNotFoundError:
            return Refused("no_snapshot")
        except OSError:
            return Refused("snapshot_unreadable")
        if len(raw) > SNAPSHOT_CAP:
            return Refused("snapshot_too_large")
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_dupes)
        if set(data) != {"run", "row"} or not _row_ok(data["row"]):
            return Refused("snapshot_broken")
        row = data["row"]
        # A resumed run keeps its run id but gets a new job id, so both must match.
        if data["run"] != run_id or row["id"] != job_id:
            return Refused("other_run")
        age = (now - datetime.fromisoformat(row["at"])).total_seconds()
        if age < 0 or age > max_age_s:
            return Refused("snapshot_stale")
        # The file is not trusted: a text that build_row would not have shown is refused, not repaired.
        return row if all(_stands(n, row[n], redact) for n in TEXTS) else Refused("snapshot_broken")
    except Exception:
        return Refused("snapshot_broken")
