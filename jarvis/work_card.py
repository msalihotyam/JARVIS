"""AC3CARD1: ledger rows of one work run to one bounded, redacted ``job_detail`` row, and its snapshot file.

The work child, which owns the ledger, calls ``build_row`` and ``write_snapshot``; the service only calls
``read_snapshot`` and never opens the ledger. Text safety is ``job_status.build_card`` with an injected redactor
plus the local-path marker of ``contracts``; on top, a word with a slash stays only as an https link or "3/5".
Nobody can know where a path with spaces ends, so such a word takes the rest of its line with it, harmless words too.
Only a word that is a plain relative path as a whole ("jarvis/foo.py:12") takes no more than itself; "C++/main.cpp" is
not plain and hides its line.
Nothing here raises on bad input, and no path has a default. Not wired yet.

A text with any control character except tab and line breaks is not shown, so a coloured text is hidden whole. Known
limits: a token cut on purpose with characters that do not belong to it is not seen, nor is a drive letter glued to
other letters ("fileC:x") or a name with spaces that has no slash and no drive. "word/home/Bob Smith" reads as a
relative path, so its last word stays.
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

# Never taken out: nobody can know what the text looked like with it, so one of these holds the whole text.
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_LOOK_ALIKES = "⁄∕∖⧵⧸⧹╱╲⟋⟍"  # of a slash; NFKC keeps them
_LOOK_ALIKES += "\u1735\u2041\u29f6\u2afb\u2afd\u2e4a\u31d3\u31d4\U0001d20f\U0001d23a\U0001d23b"
_SLASH = re.compile(rf"[\\/{_LOOK_ALIKES}]")
_COUNT = re.compile(r"[0-9]+[/⁄][0-9]+")
_HTTPS = re.compile(rf"https://[\w.-]+(?::[0-9]+)?(?:[/?#][^\s\\:{_LOOK_ALIKES}]*)?")
# A relative path is a closed form, as nobody can list every way an absolute one begins: names of letters, digits and
# "_" with single "." or "-" inside, joined by single slashes; ":12:5" and the marks of a sentence may stand around it.
_NAME = r"\.?\w+(?:[.-]\w+)*"
_RELATIVE = re.compile(
    rf"[(\[\"'`]*(?:\.\.?[\\/])*{_NAME}(?:[\\/]{_NAME})*[\\/]?" r"(?::[0-9]+){0,2}[)\]\"'`.,;:!?]*"
)
# redact_local_paths takes "../x/y" and "a_/b/c" for absolute, so this relative word stands in for each one there.
_STAND_IN = "x/x"
# In a word without a slash: a drive prefix, also with a look-alike of ":", or "~", not glued to a letter or a digit.
_DRIVE_OR_HOME = re.compile(r"(?<![^\W_])(?:[a-z][:\u2236\ua789]\S|~)", re.IGNORECASE)
# The letters that show nothing (Hangul fillers); one in front of "/home" or "C:x" would make it look relative.
_FILLERS = "\u115f\u1160\u3164\uffa0"


def _stamp(at):
    """The canonical UTC second of an aware datetime; None for anything else."""
    if type(at) is not datetime or at.utcoffset() is None:
        return None
    return at.astimezone(timezone.utc).isoformat(timespec="seconds")


def _line(line):
    """One line with REDACTED_PATH for each word that can name a local path; all but a relative one end the line."""
    words = re.split(r"(\s+)", line)
    for n, word in enumerate(words):
        if _SLASH.search(word) and _RELATIVE.fullmatch(word) and not _COUNT.fullmatch(word):
            words[n] = _STAND_IN
    out = []
    for word in re.split(r"(\s+)", redact_local_paths("".join(words))):
        if word == _STAND_IN:
            out.append(REDACTED_PATH)
        elif REDACTED_PATH in word:
            return "".join(out) + REDACTED_PATH
        elif _COUNT.fullmatch(word) or _HTTPS.fullmatch(word):
            out.append(word)
        elif _SLASH.search(word) or _DRIVE_OR_HOME.search(word):
            return "".join(out) + REDACTED_PATH
        else:
            out.append(word)
    return "".join(out)


def _clean(name, text, redact):
    """The card-safe form of one text, cut only by build_card; SECRET_LINE for a control character or a secret."""
    field = TEXTS[name][1]

    def card(form):
        return getattr(build_card({field: form}, redact=redact), field) or ""

    if len(text) > INPUT_LIMIT or len(folded := unicodedata.normalize("NFKC", text)) > INPUT_LIMIT:
        return SECRET_LINE
    if _CONTROL.search(text + folded):
        return SECRET_LINE
    # NFKC can put letters in front of a token, so the text as given is decided too. Paths are still in both forms:
    # the path marker can take the first part of a token with it and leave the rest unseen.
    if any(card(form) == SECRET_LINE for form in (text, folded)):
        return SECRET_LINE
    # NFKC writes some accents as a space and a mark, which would cut a name in two; each counts as an apostrophe.
    seen = (c for c in text if c not in _FILLERS)
    whole = "".join("'" if " " in unicodedata.normalize("NFKC", c) and not c.isspace() else c for c in seen)
    plain = unicodedata.normalize("NFKC", _canon(unicodedata.normalize("NFKC", whole)))
    return card("\n".join(_line(line) for line in plain.splitlines()))


def _limit(name):
    return min(TEXTS[name][0], FIELD_LIMIT)


def _stands(name, shown, redact):
    """True when ``shown`` passes ``_clean`` unchanged; our cut mark counts only at the exact limit."""
    cut = len(shown) == _limit(name) and shown.endswith(ELLIPSIS)
    body = shown[:-1].rstrip(" ") if cut else shown
    # In a shown text the marker has already taken what it takes; the break keeps the words after it.
    again = body.replace(REDACTED_PATH + " ", REDACTED_PATH + "\n")
    return not _CONTROL.search(shown) and _clean(name, again, redact) == body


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


# The gate a part of a job stood at, in plain words; every other gate is "kontrol".
GATE_WORDS = {"worker": "yazma", "scope": "kapsam", "checks": "test", "regression": "test", "review": "inceleme",
              "apply": "uygulama", "outage": "bağlantı", "preflight": "hazırlık", "refcheck": "kaynak kontrolü"}


def stuck_words(part, parts, gate):
    """Which part of a job stands and at which gate, in fixed words; "" for anything but two counts and a gate."""
    if type(part) is not int or type(parts) is not int or not 1 <= part <= parts <= 99 or type(gate) is not str:
        return ""
    word = GATE_WORDS.get(gate, "kontrol")
    return word if parts == 1 else f"{part}/{parts}. parça, {word}"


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
            before = os.lstat(path)
            if not _regular(before):
                return Refused("snapshot_unreadable")
            with open(path, "rb") as handle:
                opened = os.fstat(handle.fileno())  # the name may be a link or another file by now
                if not _regular(opened) or not os.path.samestat(before, opened):
                    return Refused("snapshot_unreadable")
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
