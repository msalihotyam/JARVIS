"""AC3CARD1: ledger rows of one work run to one bounded, redacted ``job_detail`` row, and its snapshot file.

The work child, which owns the ledger, calls ``build_row`` and ``write_snapshot``; the service only calls
``read_snapshot`` and never opens the ledger. Text safety is ``job_status.build_card`` with an injected redactor
plus the local-path marker of ``contracts``; this module only adds the counts, the caps and the file.
Nothing here raises on bad input, and no path has a default. Not wired yet.
"""

from __future__ import annotations

import json
import os
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

from jarvis import job_registry as jr
from jarvis.contracts import redact_local_paths
from jarvis.job_status import ELLIPSIS, INPUT_LIMIT, SECRET_LINE, Refused, build_card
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


def _stamp(at):
    """The canonical UTC second of an aware datetime; None for anything else."""
    if type(at) is not datetime or at.utcoffset() is None:
        return None
    return at.astimezone(timezone.utc).isoformat(timespec="seconds")


def _safe(texts, redact):
    """Card-safe, capped texts. Each full text is redacted before any cut; what stays doubtful is SECRET_LINE."""
    # An oversize text goes in raw: build_card holds it whole without scanning it.
    marked = {TEXTS[n][1]: t if len(t) > INPUT_LIMIT else redact_local_paths(t) for n, t in texts.items()}
    card = build_card(marked, redact=redact)
    out = {}
    for name in texts:
        cap, field = TEXTS[name]
        text = getattr(card, field) or ""
        if len(text) > cap:
            cut = text[: cap - 1].rstrip()
            # A cut can make a new link or secret shape, so the cut text must pass unchanged too.
            same = getattr(build_card({field: cut}, redact=redact), field) == cut
            text = cut + ELLIPSIS if same else SECRET_LINE
        # build_card drops invisible characters, which can join a split path back together.
        folded = unicodedata.normalize("NFKC", text)
        out[name] = text if redact_local_paths(folded) == folded else SECRET_LINE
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


def write_snapshot(path, run_id, row):
    """Replace the snapshot at ``path`` with a ``build_row`` row; True or Refused. The old file survives a failure."""
    if not jr._id_ok(run_id) or not _row_ok(row):
        return Refused("bad_argument")
    try:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_bytes((json.dumps({"run": run_id, "row": row}) + "\n").encode("ascii"))
        os.replace(tmp, target)
        return True
    except Exception:
        return Refused("snapshot_not_written")


def read_snapshot(path, *, run_id, job_id, now, max_age_s, redact):
    """The row of exactly this run and job, at most ``max_age_s`` old, made safe again; otherwise Refused."""
    try:
        if not jr._id_ok(run_id) or not jr._id_ok(job_id) or _stamp(now) is None:
            return Refused("bad_argument")
        if type(max_age_s) is not int or max_age_s <= 0:
            return Refused("bad_argument")
        try:
            with open(Path(path), "rb") as handle:
                raw = handle.read(SNAPSHOT_CAP + 1)
        except FileNotFoundError:
            return Refused("no_snapshot")
        except OSError:
            return Refused("snapshot_unreadable")
        if len(raw) > SNAPSHOT_CAP:
            return Refused("snapshot_too_large")
        data = json.loads(raw.decode("utf-8"))
        if set(data) != {"run", "row"} or not _row_ok(data["row"]):
            return Refused("snapshot_broken")
        row = data["row"]
        # A resumed run keeps its run id but gets a new job id, so both must match.
        if data["run"] != run_id or row["id"] != job_id:
            return Refused("other_run")
        age = (now - datetime.fromisoformat(row["at"])).total_seconds()
        if age < 0 or age > max_age_s:
            return Refused("snapshot_stale")
        # The file is not trusted: decide its texts again, but keep our own cut mark.
        bodies = {n: row[n].removesuffix(ELLIPSIS) for n in TEXTS}
        safe = _safe(bodies, redact)
        return {**row, **{n: row[n] if safe[n] == bodies[n].rstrip(" ") else safe[n] for n in TEXTS}}
    except Exception:
        return Refused("snapshot_broken")
