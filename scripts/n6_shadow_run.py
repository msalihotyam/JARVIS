"""N6-SHADOW1: the N6 shadow runner, Phase 1 (N6_KIT section 1, N6-PLAN2 B1/B2).

``judge`` runs only when ``build/n6/SHADOW_ON`` exists, and it checks that before any read or
write. It composes ``n6_root.N6`` in sight mode and runs ``n6_shadow.compare`` over the
conveyor snapshot. For each lane judged agree, disagree or false_pass that has no rows yet, it
appends the verdict and reason to the N6 notes (``build/n6/notes.jsonl``) and records one
KpiRow per source in ``build/n6/kpi.db``. The rows in kpi.db are the cursor, so a re-run writes
nothing twice. The runner never touches ``data/jarvis.db`` and never acts on a lane.

``--live N`` is read-only and ignores the switch. It prints the newest streak of at most N
judged slices. An excluded lane neither counts nor breaks the streak; any other finished lane
without both rows breaks it. It also prints agreement, false PASS and the overhead fields.

Row fields (B1), per source:
  passed:              the side's verdict is pass.
  post_accept_defects: FIX lanes and blocked INT lanes of the slice, counted only if that side passed.
  salih_interventions: needs_salih reader events; the n6 row counts only those that name N6.
  quota_tokens:        build/ledger/usage.json by_lane total for conveyor; 0 for n6, which makes no model call.
  finish_seconds:      the lane's finished_ts - started_ts for conveyor; the compare time per lane for n6.
  security_incidents:  0 for conveyor; for n6, its "<lane> refused:" notes.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import importlib.util
import json
import math
import os
import re
import stat
import subprocess
import sys
import threading
import time
import traceback
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))  # CLI: make ``jarvis`` importable
from jarvis.n6_kpi import SOURCES, KpiError, KpiRow, record, rows as read_rows  # noqa: E402
from jarvis.n6_root import N6, _check_opened, _guard, _open_dir  # noqa: E402  # pyright: ignore[reportPrivateUsage]
from jarvis.n6_shadow import BLOCK, Snapshot, TornSnapshot, compare, conveyor_verdict, load  # noqa: E402
from jarvis.n6_shadow import SNAP_MAX_BYTES, chain_index, snap_id_ok  # noqa: E402
from jarvis.n6_ci_watch import ci_verdict, compare_finish  # noqa: E402
from jarvis.n6_cleanup import compare as cleanup_compare  # noqa: E402
from jarvis.n6_intseq import _REQUIRED as INTSEQ_FIELDS  # noqa: E402  # pyright: ignore[reportPrivateUsage]
from jarvis.n6_intseq import compare_dispatch, sequence  # noqa: E402
from jarvis.n6_presence import AWAY, PRESENT, State, read_pace, sense, shadow_compare, state_from_events  # noqa: E402
from jarvis.n6_reader import valid as reader_valid  # noqa: E402
from jarvis.n6_reader2 import compare as reader_compare  # noqa: E402
from jarvis.trusted_exec import NO_CONSOLE_WINDOW, TrustedExecutableError  # noqa: E402
from jarvis.trusted_exec import resolve_trusted_executable, trusted_environment  # noqa: E402

JUDGED = ("agree", "disagree", "false_pass")


def _paths(root: Path) -> tuple[Path, Path, Path]:
    n6 = root / "build" / "n6"
    return n6 / "SHADOW_ON", n6 / "kpi.db", n6 / "notes.jsonl"


def _read(n6: N6, path: Path) -> str:
    try:
        return n6.read(path)
    except FileNotFoundError:
        return ""


def _defects(snap: Snapshot, lane: str) -> int:
    """FIX lanes of the slice, plus its INT lanes that finished blocked."""
    fix = re.compile(re.escape(lane) + r"-?FIX\d*")
    integ = re.compile("INT-" + re.escape(lane) + r"(-R\d+)?")
    return sum(1 for other, state in snap.lanes.items()
               if fix.fullmatch(other) or (integ.fullmatch(other) and state.get("status") in BLOCK))


_LANE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*(\.[A-Za-z0-9_-]+)*")
_TIP = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def _git_dir(root: Path) -> Path:
    """The repo's .git directory; a missing one or a reftable store fails the whole run."""
    git_dir = root / ".git"
    if not git_dir.is_dir():
        raise RuntimeError(f"N6 head: {git_dir} is not a git directory")
    if (git_dir / "reftable").exists():
        raise RuntimeError("N6 head: reftable ref storage is not read")
    return git_dir


def branch_tip(n6: N6, root: Path, lane: str, *,
               packed: Callable[[], str] | None = None) -> str | None:
    """The sha of ``refs/heads/worktree-<lane>``, read from the ref files through ``n6.read``.

    No git process: stage_git refuses the live repo (it has a multi-pack-index) and walks all
    of .git per call. None only when neither a loose nor a packed ref exists (branch deleted)
    or the lane name cannot be a plain ref file; any other oddity raises (``judge`` makes a
    bad ref that lane's unknown; a missing .git or a reftable store fails the run). ``packed``
    returns the packed-refs text the caller caches per pass; it is called only when no loose
    ref answers, so a packed-refs failure never hides a loose ref. None reads it here.
    """
    if not _LANE.fullmatch(lane) or lane.endswith(".lock"):
        return None  # no such branch can be read as one plain file under refs/heads
    return _ref_tip(n6, root, f"refs/heads/worktree-{lane}", packed)


def _ref_tip(n6: N6, root: Path, name: str, packed: Callable[[], str] | None) -> str | None:
    """The sha of one full ref name, by the rules of ``branch_tip``; the caller checked the name."""
    git_dir = _git_dir(root)
    loose = git_dir / name
    if not loose.is_dir():  # a directory there holds <name>/... refs, not this one
        try:
            text: str | None = n6.read(loose)
        except FileNotFoundError:
            text = None
        except UnicodeDecodeError as error:  # one lane's garbage ref, not a git-wide fault
            raise RuntimeError(f"N6 head: {name} is not text: {error}") from error
        if text is not None:
            sha = text.strip()
            if not _TIP.fullmatch(sha):
                raise RuntimeError(f"N6 head: {name} does not hold a sha: {sha[:80]!r}")
            return sha
    for line in (_read(n6, git_dir / "packed-refs") if packed is None else packed()).splitlines():
        if line.startswith(("#", "^")) or not line.strip():
            continue
        sha, _, ref = line.strip().partition(" ")
        if ref == name:
            if not _TIP.fullmatch(sha):
                raise RuntimeError(f"N6 head: packed {name} is not a sha: {sha[:80]!r}")
            return sha
    return None


_LINK_MAX_BYTES = 4096  # a worktree's .git file and HEAD hold one line; git's own writes stay far below


def _child_of(path: Path, parent: Path) -> bool:
    """True when path is written directly under parent and also resolves to that place: a link, a
    junction or ".." leads somewhere else. The written form is judged first, so a share is refused
    before anything asks the network. Windows paths: the case of the letters does not matter."""
    written = os.path.normcase(parent / path.name)
    return os.path.normcase(os.path.abspath(path)) == written and os.path.normcase(path.resolve()) == written


def _one_line(n6: N6, path: Path) -> str:
    """The line of a one-line git file. A link, a folder, no text, more than the cap or more than one
    line raises; only a file that is not there is a FileNotFoundError."""
    if not _child_of(path, path.parent):
        raise RuntimeError(f"N6 head: {path} is a link")
    found = path.stat()
    if not stat.S_ISREG(found.st_mode) or found.st_size > _LINK_MAX_BYTES:
        raise RuntimeError(f"N6 head: {path} is no file of at most {_LINK_MAX_BYTES} bytes")
    try:
        line = n6.read(path).removesuffix("\n")
    except UnicodeDecodeError as error:
        raise RuntimeError(f"N6 head: {path} is not text: {error}") from error
    if not line.isprintable():
        raise RuntimeError(f"N6 head: {path} is not one plain line")
    return line


def worktree_tip(n6: N6, root: Path, lane: str, worktree: object, *,
                 packed: Callable[[], str] | None = None) -> str | None:
    """N6ROWS1: the sha the lane's own worktree has checked out, whatever its branch is called (a FIX
    lane works on its lane name in lower case). ``worktree`` is the path the conveyor keeps in
    lanes.json. Read like ``branch_tip``: its .git file, the HEAD of that entry under .git/worktrees,
    then the ref. No path, or a worktree or entry that is gone, is answered by ``branch_tip``;
    everything odd raises, so this one lane is unknown."""
    if worktree is None:
        return branch_tip(n6, root, lane, packed=packed)
    if type(worktree) is not str or not worktree.isprintable():
        raise RuntimeError(f"N6 head: the worktree of {lane} is no path")
    tree, base = Path(worktree), root.resolve()
    try:
        if not _child_of(tree, base / ".claude" / "worktrees"):
            raise RuntimeError(f"N6 head: the worktree of {lane} is not under .claude/worktrees: {worktree[:80]!r}")
        link = _one_line(n6, tree / ".git")
        entry = Path(link.removeprefix("gitdir: "))
        if not link.startswith("gitdir: ") or not _child_of(entry, base / ".git" / "worktrees"):
            raise RuntimeError(f"N6 head: the .git file of {lane} names no worktree entry of this repo: {link[:80]!r}")
        line = _one_line(n6, entry / "HEAD")
    except FileNotFoundError:
        return branch_tip(n6, root, lane, packed=packed)
    except PermissionError:
        raise  # a refusal of the N6 path guard stays one
    except OSError as error:  # a path Windows cannot even look up
        raise RuntimeError(f"N6 head: the worktree of {lane} cannot be read: {error}") from error
    if _TIP.fullmatch(line):
        return line  # detached
    ref = line.removeprefix("ref: ")
    name = ref.removeprefix("refs/heads/")
    if line != f"ref: refs/heads/{name}" or not _LANE.fullmatch(name) or name.endswith(".lock"):
        raise RuntimeError(f"N6 head: the HEAD of {lane} names no plain branch: {line[:80]!r}")
    return _ref_tip(n6, root, ref, packed)


RETRY_BACKOFF = (0.2, 0.5, 1.0)  # N6TORN1: pauses before re-reading a torn snapshot (1.7 s max)
RETRY_BUDGET_S = 2.0  # N6TORN1RFIX: pauses + rereads after the first tear (spec LIMITS: <= 2 s per pass)
PASSES = "passes.jsonl"  # N6TORN1R: one line per pass under build/n6
PASSES_OLD = "passes.1.jsonl"
PASSES_CAP = 1 << 20  # over this many bytes the file is rotated once to PASSES_OLD
PASS_LINE_MAX = 512


def _record_pass(root: Path, *, at: datetime, origin: str, judged: bool, torn_retries: int,
                 run_id: str | None = None) -> None:
    """Append {at, origin, judged, torn_retries} (+ N6RUNLOG1 "run" when main gives one) to
    build/n6/passes.jsonl."""
    fields: dict[str, object] = {"at": at.isoformat(), "origin": origin, "judged": judged,
                                 "torn_retries": torn_retries}
    if run_id is not None:
        fields["run"] = run_id
    _append_pass(root, fields)


def _record_exit(root: Path, *, at: datetime, run_id: str, code: int) -> None:
    """N6RUNLOG1: the exit code is known only after the pass line, so a second line
    {at, run, exit} keyed to the same run goes beside it in passes.jsonl."""
    _append_pass(root, {"at": at.isoformat(), "run": run_id, "exit": code})


def _append_pass(root: Path, fields: dict[str, object]) -> None:
    """Append one JSON line to build/n6/passes.jsonl through the N6 path guard (N6.note's pin +
    opened-handle checks), capped at PASS_LINE_MAX; a refusal is one stderr line, never a raise."""
    try:
        n6_dir = _guard(root / "build" / "n6")
        target = _guard(n6_dir / PASSES)
        if target.parent != n6_dir:
            raise PermissionError(f"N6 pass record outside build/n6: {target}")
        line = json.dumps(fields) + "\n"
        if len(line.encode("utf-8")) > PASS_LINE_MAX:
            raise ValueError(f"N6 pass record over {PASS_LINE_MAX} bytes")
        anchor = next(p for p in target.parents if p.exists())
        pin = _open_dir(anchor)
        try:
            _check_opened(pin, anchor, directory=True)
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.is_file() and target.stat().st_size > PASSES_CAP:
                old = _guard(n6_dir / PASSES_OLD)  # resolve() follows a planted symlink out
                if old.parent != n6_dir:
                    raise PermissionError(f"N6 pass record outside build/n6: {old}")
                target.replace(old)  # keeps one old file: the previous passes.1.jsonl is dropped
            with target.open("a", encoding="utf-8") as sink:
                _check_opened(sink.fileno(), target)
                sink.write(line)
        finally:
            os.close(pin)
    except (OSError, ValueError) as error:  # PermissionError is an OSError
        print(f"n6_shadow: pass record refused: {error}", file=sys.stderr)


def _read_capped(path: Path) -> bytes:
    """N6SNAP1: a report's bytes, read once through the N6 path guard, capped at SNAP_MAX_BYTES + 1
    (one byte over is enough to tell an oversize report)."""
    target = _guard(path)
    with target.open("rb") as source:
        _check_opened(source.fileno(), target)
        return source.read(SNAP_MAX_BYTES + 1)


def _keep(root: Path, lane: str, data: bytes | None) -> str:
    """N6SNAP1: keep the judged report bytes once at build/n6/snap/<lane>-<sha[:16]>.md (create
    only) and return the note marker. An existing file is verified by hash and never overwritten;
    a refusal is one stderr line, never a raise."""
    if data is None:
        return ""
    if not snap_id_ok(lane):
        return " [snap=snap_bad_id]"
    if len(data) > SNAP_MAX_BYTES:
        return " [snap=snap_oversize]"
    sha = hashlib.sha256(data).hexdigest()
    mark = f" [report_sha256={sha}]"
    try:
        snap_dir = _guard(root / "build" / "n6") / "snap"
        target = _guard(snap_dir / f"{lane}-{sha[:16]}.md")
        if target.parent != snap_dir:
            raise PermissionError(f"N6 snapshot outside build/n6/snap: {target}")
        anchor = next(p for p in target.parents if p.exists())
        pin = _open_dir(anchor)
        try:
            _check_opened(pin, anchor, directory=True)
            snap_dir.mkdir(parents=True, exist_ok=True)
            try:
                with target.open("xb") as sink:
                    _check_opened(sink.fileno(), target)
                    sink.write(data)
            except FileExistsError:
                with target.open("rb") as kept:
                    _check_opened(kept.fileno(), target)
                    if hashlib.sha256(kept.read(SNAP_MAX_BYTES + 1)).hexdigest() != sha:
                        return mark + " [snap=snap_conflict]"
        finally:
            os.close(pin)
    except (OSError, ValueError) as error:  # PermissionError is an OSError
        print(f"N6 {lane}: snapshot refused: {error}", file=sys.stderr)
    return mark


def judge(root: Path, *, clock: Callable[[], datetime],
          timer: Callable[[], float] = time.perf_counter,
          head: Callable[[str], str | None] | None = None, origin: str = "live",
          sleep: Callable[[float], None] | None = None, run_id: str | None = None) -> int:
    """Judge every finished lane that has no rows yet; returns the number of rows written.

    ``origin`` (live | sweep | replay) is stamped on each note and KPI row for Gate B counting;
    the conveyor spawns this with no arguments, so a plain run is "live". A torn snapshot is
    re-read after each RETRY_BACKOFF pause (``sleep``, default time.sleep) while the pause and
    the reread fit RETRY_BUDGET_S on ``timer``; still torn or out of budget -> raised. Only the
    reports of lanes with a missing row and a final conveyor verdict are opened; a lane that moved
    in lanes.json during the read, or leans on one that did, waits for a later pass (N6SNAPFAST1)."""
    if origin not in ("live", "sweep", "replay"):
        raise ValueError(f"origin must be live, sweep or replay, got {origin!r}")
    switch, db, notes_path = _paths(root)
    if not switch.is_file():
        return 0  # off: nothing is read or written
    n6 = N6(SimpleNamespace(clock=clock), store=cast(Any, None), notes=notes_path.resolve(),
            clock=clock)
    tally = {"judged": False, "torn_retries": 0}  # N6TORN1R: this pass's record, written in finally
    try:
        return _judge_pass(root, n6, db, notes_path, tally, clock=clock, timer=timer, head=head,
                           origin=origin, sleep=sleep)
    finally:
        _record_pass(root, at=clock(), origin=origin, judged=bool(tally["judged"]),
                     torn_retries=int(tally["torn_retries"]), run_id=run_id)


def _judge_pass(root: Path, n6: N6, db: Path, notes_path: Path, tally: dict[str, Any], *,
                clock: Callable[[], datetime], timer: Callable[[], float],
                head: Callable[[str], str | None] | None, origin: str,
                sleep: Callable[[float], None] | None) -> int:
    packed: list[str] = []  # packed-refs read at most once per pass, and only if a lane needs it

    def read_packed() -> str:
        if not packed:
            packed.append(_read(n6, _git_dir(root) / "packed-refs"))
        return packed[0]

    def git_head(lane: str) -> str | None:
        try:
            return worktree_tip(n6, root, lane, snap.lanes[lane].get("worktree"), packed=read_packed)
        except PermissionError as error:
            n6.note(f"{lane} refused: {error}")
            return None
        except RuntimeError as error:  # one lane's bad ref: that lane is unknown, the pass goes on
            print(f"N6 {lane}: {error}", file=sys.stderr)
            return None

    _read(n6, notes_path)  # over the read cap it fails the pass here, before a lane is judged, noted or printed
    if head is None:
        _git_dir(root)  # global git trouble fails the run once, not as a per-lane unknown

    def recorded() -> set[tuple[str, str]]:
        return {(r.slice_id, r.source) for r in read_rows(db)} if db.is_file() else set()

    def due(seen: Snapshot) -> list[str]:
        """The lanes this pass can still judge: a row is missing and the conveyor's verdict is final."""
        chains = chain_index(seen)
        return [lane for lane in seen.lanes if any((lane, s) not in before for s in SOURCES)
                and conveyor_verdict(seen, lane, chains=chains)[0] != "excluded"]

    before = recorded()
    deadline: float | None = None
    cost = 0.0
    for retry, pause in enumerate((*RETRY_BACKOFF, None)):
        tally["torn_retries"] = retry  # rereads actually done before this load
        started = timer()
        try:
            snap = load(root, read=n6.read, read_bytes=_read_capped, wanted=due)  # once per try: a second load doubled the torn window
            break
        except TornSnapshot:
            now = timer()  # only a tear reads the timer again: the clean path keeps two reads
            deadline = now + RETRY_BUDGET_S if deadline is None else deadline  # set on the first tear
            cost = max(cost, now - started)  # a reread is estimated at the slowest load seen
            if pause is None or now + pause + cost > deadline:
                raise  # N6TORN1RFIX: never start a pause + reread that cannot finish in budget
            (sleep or time.sleep)(pause)
    result = compare(root, clock=clock, read=n6.read, head=head or git_head, snap=snap)
    tally["judged"] = True
    took = (timer() - started) / max(len(result["records"]), 1)  # of the lanes this pass judged
    for number in snap.padded:
        print(f"n6_shadow: events.jsonl line {number}: dropped NUL fill from a crashed append",
              file=sys.stderr)
    if snap.left:
        print(f"n6_shadow: {len(snap.left)} lanes left for a later pass: "
              "lanes.json or events.jsonl changed while the snapshot was read", file=sys.stderr)
    for lane, why in sorted(snap.unreadable.items()):
        print(f"N6 {lane}: report unreadable: {why}", file=sys.stderr)
    usage_text = _read(n6, root / "build" / "ledger" / "usage.json")
    try:
        usage = json.loads(usage_text).get("by_lane", {}) if usage_text else {}
    except (ValueError, RecursionError, AttributeError):  # RecursionError: deep nesting
        usage = None
    if not isinstance(usage, dict):
        print("n6_shadow: usage.json unreadable: no lane has a token reading this pass",
              file=sys.stderr)
        usage = {}  # R32: every lane's tokens read as missing, so none is judged; retried next pass
    notes = _read(n6, notes_path)  # again: git_head may have noted a refusal in this pass
    done = recorded()  # again: another run may have written rows meanwhile
    written = 0
    for rec in result["records"]:
        lane, verdict = rec["lane"], rec["verdict"]
        missing = [s for s in SOURCES if (lane, s) not in done]
        state = snap.lanes.get(lane)
        if verdict not in JUDGED or not missing or state is None:
            continue
        entry = usage.get(lane)
        tokens = entry.get("total_tokens") if isinstance(entry, dict) else None
        try:
            seconds = float(state["finished_ts"]) - float(state["started_ts"])
        except (KeyError, TypeError, ValueError):
            continue
        if (isinstance(tokens, bool) or not isinstance(tokens, int)
                or not math.isfinite(seconds) or seconds < 0):
            continue  # R32: a missing reading is never a zero; --live shows the lane as a breaker
        asks = [e["reading"] for e in snap.events
                if e.get("event") == "reader" and e.get("lane") == lane
                and isinstance(e.get("reading"), dict) and e["reading"].get("kind") == "needs_salih"]
        # ponytail: "caused by N6" is a word match on the reader's text; tag the reading if N6 ever acts.
        by_n6 = sum(1 for a in asks if re.search(
            r"\bN6\b", f"{a.get('summary', '')} {a.get('next', '')}".replace(lane, "")))
        defects = _defects(snap, lane)
        passed = {s: rec[s]["verdict"] == "pass" for s in SOURCES}
        values = {"conveyor": (len(asks), tokens, seconds, 0),
                  "n6": (by_n6, 0, took, notes.count(f'"text": "{lane} refused:'))}
        # N6RUNLOG1: both durations are the KpiRow finish_seconds; repr round-trips the float
        n6.note(f"{lane} {verdict}: conveyor {rec['conveyor']['verdict']} "
                f"({rec['conveyor']['reason']}); n6 {rec['n6']['verdict']} ({rec['n6']['reason']}){_keep(root, lane, snap.raw.get(lane))}"
                f" [conveyor_s={float(seconds)!r}] [n6_s={float(took)!r}] [origin={origin}]")
        for source in missing:
            salih, quota, finish, security = values[source]
            row = KpiRow(lane, source, passed[source], defects if passed[source] else 0, salih,
                         quota, float(finish), security, clock(), origin)
            try:
                record(db, row)
                written += 1
            except KpiError:  # already recorded by an earlier run
                pass
    return written


def streak(items: list[tuple[str, bool, bool]], window: int) -> tuple[list[str], str | None]:
    """(lanes counted, lane that broke it). ``items`` = (lane, excluded, both rows), newest first."""
    run: list[str] = []
    for lane, excluded, paired in items:
        if len(run) >= window:
            break
        if paired:
            run.append(lane)
        elif not excluded:
            return run, lane
    return run, None


def _finished_ts(state: dict[str, Any]) -> float:
    try:
        return float(state.get("finished_ts") or 0)
    except (TypeError, ValueError):
        return 0.0


def live(root: Path, window: int) -> str:
    """The window report: the newest consecutive judged slices, read-only."""
    snap = load(root, read=lambda p: p.read_text(encoding="utf-8"))
    db = _paths(root)[1]
    pairs: dict[str, dict[str, KpiRow]] = {}
    for row in read_rows(db) if db.is_file() else ():
        pairs.setdefault(row.slice_id, {})[row.source] = row
    order = sorted(snap.lanes, key=lambda lane: _finished_ts(snap.lanes[lane]), reverse=True)
    chains = chain_index(snap)  # once per snapshot, not once per lane
    run, broke = streak([(lane, conveyor_verdict(snap, lane, chains=chains)[0] == "excluded",
                          len(pairs.get(lane, {})) == 2) for lane in order], window)
    got = [pairs[lane] for lane in run]
    agree = [lane for lane, p in zip(run, got) if p["n6"].passed == p["conveyor"].passed]
    false_pass = [lane for lane, p in zip(run, got) if p["n6"].passed
                  and (not p["conveyor"].passed or p["n6"].post_accept_defects > 0)]

    def ratio(field: str) -> str:
        n6 = sum(getattr(p["n6"], field) for p in got)
        base = sum(getattr(p["conveyor"], field) for p in got)
        return f"{n6 / base:.1%}" if base else "n/a"

    lines = [f"WINDOW: {window}",
             f"STREAK: {len(run)}" + (f" (broken by {broke})" if broke else ""),
             f"SLICES: {' '.join(run) or 'none'}",
             f"AGREEMENT: {len(agree) / len(run):.1%}" if run else "AGREEMENT: n/a",
             f"DISAGREEMENTS: {' '.join(lane for lane in run if lane not in agree) or 'none'}",
             f"FALSE PASS: {len(false_pass)} {' '.join(false_pass)}".rstrip(),
             f"N6 SALIH INTERVENTIONS: {sum(p['n6'].salih_interventions for p in got)}",
             f"N6 SECURITY INCIDENTS: {sum(p['n6'].security_incidents for p in got)}",
             f"OVERHEAD QUOTA: {ratio('quota_tokens')}",
             f"OVERHEAD TIME: {ratio('finish_seconds')}"]
    return "\n".join(lines) + "\n"


def _diff_write(root: Path, day: Any, until: datetime) -> Any:
    """scripts/n6_shadow_diff.write, loaded from this file's folder (scripts/ is no package)."""
    spec = importlib.util.spec_from_file_location("n6_shadow_diff", Path(__file__).with_name("n6_shadow_diff.py"))
    if spec is None or spec.loader is None:
        raise ImportError("scripts/n6_shadow_diff.py not found")
    module = importlib.util.module_from_spec(spec)
    cache, sys.dont_write_bytecode = sys.dont_write_bytecode, True  # no scripts/__pycache__: writes only build/n6/daily/
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = cache
    return module.write(root, day, until=until)


def daily(root: Path, *, clock: Callable[[], datetime], writer: Callable[..., Any] = _diff_write) -> bool:
    """N6DAILY1: after a completed shadow pass, write the daily diff of the previous local day
    (``clock``'s own zone) once: skipped when its .json and .md exist or the switch is off.
    It never raises; a failure is appended to build/n6/daily/errors.log (stderr is DEVNULL
    under the conveyor) and the pass result stands. True when a report was written."""
    out = root / "build" / "n6" / "daily"
    if not (root / "build" / "n6" / "SHADOW_ON").is_file():
        return False
    day = now = None
    try:
        now = clock()
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        day = midnight.date() - timedelta(days=1)
        if all((out / f"{day.isoformat()}{ext}").is_file() for ext in (".json", ".md")):
            return False
        writer(root, day, until=midnight)  # notes from today stay out of yesterday's report
        return True
    except Exception as error:  # a diff failure must never fail the shadow pass
        line = f"{now.isoformat() if now else '?'} day={day} {error!r}"
        print(f"N6 daily: {line}", file=sys.stderr)
        try:
            out.mkdir(parents=True, exist_ok=True)
            with (out / "errors.log").open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError:
            pass
        return False


# N6PHASE4FEED1: Phase 4 ports, judged read-only per finished event, one gate row each
PHASE4 = "phase4.jsonl"  # rows in scripts/n6_group_gate.py's shape (+ port)
PHASE4_INBOX = "phase4_inbox.jsonl"  # finished events: {event_id, origin, inputs: {port: {...}}}
PHASE4_ERRORS = "phase4_errors.log"
Judged = tuple[str, Any, Any] | None  # (agree | disagree | other, n6, conveyor); None = not judged


# compare_finish's only CI judgements; finish_* / events_malformed / sha_unbound / n6_* and any
# unknown reason are not judgements (allowlist: a new reason code stays unjudged until listed here)
CI_JUDGEMENTS = {"both_green": "agree", "both_red": "agree", "false_red": "disagree", "false_green": "disagree"}


def _ci_watch(i: dict[str, Any]) -> Judged:
    if "required" not in i:  # written before N6P4REQ1; its <id>#required twin is judged instead
        return None
    verdict = ci_verdict(i["sha"], required=i["required"], events=i["events"], checks=i.get("checks"))
    rec = compare_finish(verdict, i["finish"], events=i["events"])
    reason = rec.reason if isinstance(rec.reason, str) else ""
    if CI_JUDGEMENTS.get(reason) != rec.agreement:
        return None  # not judged: no row, retried next pass
    return rec.agreement, rec.n6, rec.conveyor


_SHA40 = re.compile(r"[0-9a-f]{40}")


def _cleanup(i: dict[str, Any]) -> Judged:
    raw = i["main_shas"]  # JSON gives a list; cleanup_compare needs a set
    if type(raw) is not list or not all(type(s) is str and _SHA40.fullmatch(s) for s in raw):
        return None  # malformed main_shas: not judged, not counted
    now = datetime.fromisoformat(i["now"])
    out = cleanup_compare(i["lanes"], frozenset(raw), i["evidence"], i["events"], clock=lambda: now,
                          timeout=timedelta(seconds=i["timeout_s"]), root=i["root"])
    if out.get("error") or len(out["records"]) != 1:
        return None
    rec = out["records"][0]
    verdict = "disagree" if rec["verdict"] == "false_remove" else rec["verdict"]  # excluded/unknown: no row
    return verdict, rec["n6"]["verdict"], rec["conveyor"]["verdict"]


def _intseq(i: dict[str, Any]) -> Judged:
    seq = sequence(i["candidates"], i["main_sha"])
    # an unknown candidate (malformed, duplicate, unreadable main_sha) is not judged, and it also
    # holds every auto-key INT (O13), so no verdict of this sequence is a judgement
    if any(v == "unknown" for _, v, _ in seq.verdicts):
        return None
    shadow = compare_dispatch(seq, i["events"])
    if shadow.verdict not in ("agree", "disagree"):
        return None
    return shadow.verdict, shadow.n6, shadow.conveyor


def _presence(i: dict[str, Any]) -> Judged:
    if type(i["prior"]) is not list or type(i["events"]) is not list:
        return None  # a malformed container ({} / "" iterate as empty) is not a no-change signal
    state = state_from_events(i["prior"])
    if state is None:
        return None
    if "pending_since" in i:  # N6P4INBOX4: the conveyor's hold start; sense's _valid refuses a bad one (unknown)
        state = State(state.presence, AWAY if state.presence == PRESENT else PRESENT, i["pending_since"])
    signal, _ = sense(state, i["idle_s"], read_pace(i["pace"]), i["now"])
    events = i["events"]
    # shadow_compare agrees on unknown vs presence_unknown (and no-change vs only presence_unknown):
    # either side unknown means the event was not judged
    if signal.presence not in (PRESENT, AWAY) or any(
            isinstance(e, dict) and e.get("event") == "presence_unknown" for e in events):
        return None
    comps = shadow_compare([(signal, events)])
    verdicts = {c.verdict for c in comps}
    if not comps or verdicts - {"agree", "disagree"}:
        return None  # any unknown tick: N6 did not judge this event
    return ("disagree" if "disagree" in verdicts else "agree"), [c.n6 for c in comps], [c.conveyor for c in comps]


# "refused" is also a sandbox/target refusal and the receipt carries no step, so only "pass" is an
# N6 decision; the conveyor side must use the same vocabulary or it could never agree
FF_DECISIONS = frozenset({"pass"})
FF_CONVEYOR = frozenset({"pass", "refused"})


def _ffrehearse(i: dict[str, Any]) -> Judged:
    # rehearse() runs git in a sandbox the running repo refuses under build/n6/: read its receipt only
    status, conveyor = i.get("status"), i.get("conveyor")
    if not (isinstance(status, str) and status in FF_DECISIONS
            and isinstance(conveyor, str) and conveyor in FF_CONVEYOR):
        return None  # unknown / unjudged / malformed: no row, retried next pass
    return ("agree" if status == conveyor else "disagree"), status, conveyor


def _reader(i: dict[str, Any]) -> Judged:
    return reader_compare(i)  # N6R26JUDGE2RL: only BLOCKED / STUCK are judged; else None, no row


# N6P4FF1FIX: a pushgate receipt names a real gate decision (not a sandbox refusal), so both count;
# the conveyor side of a real push row is always "pass"
FFPUSH_DECISIONS = frozenset({"pass", "refused"})


def _ffpush(i: dict[str, Any]) -> Judged:
    status, conveyor = i.get("status"), i.get("conveyor")
    if not (isinstance(status, str) and status in FFPUSH_DECISIONS and conveyor == "pass"):
        return None  # no independent N6 decision: no row
    return ("agree" if status == conveyor else "disagree"), status, conveyor


PORTS: tuple[tuple[str, str, Callable[[dict[str, Any]], Judged]], ...] = (
    ("ci_watch", "R17R18", _ci_watch), ("cleanup", "R21", _cleanup), ("intseq", "R31", _intseq),
    ("presence", "R10", _presence), ("ffrehearse", "R19R20", _ffrehearse), ("reader", "R26", _reader),
    ("ffpush", "R19R20", _ffpush))  # N6P4FF1: real push/fast_forward rows (ff_inbox) vs an N6 receipt
REHEARSAL_PORTS = frozenset({"ffrehearse"})  # never a real event, whatever the event says


def _text(value: Any) -> str:
    text = " ".join(str(v) for v in value) if isinstance(value, (list, tuple)) else str(value)
    return text or "-"


def _jsonl_rows(path: Path, *, strict: bool = False) -> list[dict[str, Any]] | None:
    """The JSON-object lines of ``path``: [] when absent, None when it exists but is unreadable
    (``strict``: also when a line nests too deep to parse, as it may hide a noted row)."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    except (OSError, ValueError):  # ValueError: UnicodeDecodeError on non-UTF-8 bytes
        return None
    out: list[dict[str, Any]] = []
    for line in lines:
        try:
            item = json.loads(line)
        except RecursionError:  # a deeply nested line: not a ValueError
            if strict:
                return None
            continue
        except ValueError:
            continue
        if isinstance(item, dict):
            out.append(cast("dict[str, Any]", item))
    return out


def _jsonl(path: Path) -> list[dict[str, Any]]:
    return _jsonl_rows(path) or []


def shadow_rows(root: Path) -> list[dict[str, Any]]:
    """The Phase 4 rows for n6_group_gate's ``--input`` ``shadow`` list."""
    return _jsonl(root / "build" / "n6" / PHASE4)


HOPELESS = "phase4_hopeless.json"  # N6SHADOWLOG1: a cache; lost or damaged = everything is judged again
HOPELESS_MAX_BYTES = 1024 * 1024
_SHA256 = re.compile(r"[0-9a-f]{64}")
STEPS = "shadow_steps.log"  # N6SHADOWLOG1: one line per run under build/n6
STEPS_OLD = "shadow_steps.1.log"
STEPS_CAP = 1 << 20  # over this many bytes the file is rotated once to STEPS_OLD


class _Steps:
    """N6SHADOWLOG1: the seconds of each step of one run, as one line in build/n6/shadow_steps.log.
    A step's name is written before it starts and its seconds after it, so a run the conveyor
    killed ends in ``name=``: the step it was in. A write failure is ignored."""

    def __init__(self, path: Path | None = None, timer: Callable[[], float] = time.perf_counter) -> None:
        self.path, self.timer, self.line = path, timer, ""
        self.began: float | None = None

    def start(self, head: str) -> None:
        size = 0
        try:
            if self.path is not None:
                size = self.path.stat().st_size
                if size > STEPS_CAP:
                    os.replace(self.path, self.path.with_name(STEPS_OLD))
                    size = 0
        except OSError:
            pass
        self.line = head
        self._append(("\n" if size else "") + head)  # a killed run left its line open

    def add(self, text: str) -> None:
        self.line += text
        self._append(text)

    def mark(self, name: str | None) -> None:
        """End the open step with its seconds, then open ``name`` (None: only end)."""
        now = self.timer()
        done = "" if self.began is None else f"{now - self.began:.3f}"
        self.began = None if name is None else now
        self.add(done + ("" if name is None else f" {name}="))

    def _append(self, text: str) -> None:
        if self.path is None:
            return
        try:
            with self.path.open("ab") as out:
                out.write(text.encode("ascii", "backslashreplace"))
        except OSError:
            pass


def _lacks_field(port: str, given: dict[str, Any]) -> bool:
    """True when a field is absent without which ``port``'s adapter always answers None. Only such
    an event is ever remembered or skipped. An adapter that learns to judge without the field must
    drop it here (test_a_missing_field_really_means_no_verdict holds the two together). An event
    without ``checks`` is not one: its red verdict needs none."""
    if port == "ci_watch":
        return "required" not in given
    if port == "intseq":
        rows = given.get("candidates")
        return isinstance(rows, list) and any(isinstance(c, dict) and not INTSEQ_FIELDS <= c.keys() for c in rows)
    return False


def _hopeless_key(port: str, eid: str, given: dict[str, Any]) -> str:
    """Bound to the whole input: the same id with a completed input is another key, so it is judged."""
    return hashlib.sha256(json.dumps([port, eid, given], sort_keys=True).encode("ascii")).hexdigest()


def _hopeless(path: Path) -> set[str]:
    """The remembered keys; empty (judge everything) when the file is absent, over the cap or damaged."""
    try:
        with path.open("rb") as src:
            raw = src.read(HOPELESS_MAX_BYTES + 1)
        if len(raw) > HOPELESS_MAX_BYTES:
            return set()
        keys = json.loads(raw.decode("ascii"))
    except (OSError, ValueError, RecursionError):
        return set()
    if type(keys) is not list or not all(type(k) is str and _SHA256.fullmatch(k) for k in keys):
        return set()
    return set(keys)


def _save_hopeless(path: Path, keys: set[str]) -> bool:
    """Whether the file now holds ``keys``. A list ``_hopeless`` would refuse to read is not written: the
    old one stays, its keys are bound to their inputs."""
    raw = json.dumps(sorted(keys)).encode("ascii")
    if len(raw) > HOPELESS_MAX_BYTES:
        return False
    tmp = path.with_suffix(".tmp")
    try:
        tmp.write_bytes(raw)
        os.replace(tmp, path)
    except OSError:
        return False  # only a cache: the next pass judges these events again
    return True


def feed(root: Path, events: list[dict[str, Any]], *, clock: Callable[[], datetime],
         ports: tuple[tuple[str, str, Callable[[dict[str, Any]], Judged]], ...] = PORTS,
         origin: str = "live", steps: _Steps | None = None) -> int:
    """One row per (port, finished event) not yet noted; returns rows written. Never raises.
    N6SHADOWLOG1: an event that lacks a field its port cannot judge without (``_lacks_field``) and
    got no verdict is remembered in HOPELESS and not judged again while its input stays the same."""
    steps = steps or _Steps()
    switch, _, _ = _paths(root)
    if not switch.exists():
        return 0
    base = root / "build" / "n6"
    steps.mark("read_history")
    history = _jsonl_rows(base / PHASE4, strict=True)
    known = _hopeless(base / HOPELESS)
    kept: set[str] = set()  # only what this pass still holds, so the file cannot outgrow the inbox
    spent = dict.fromkeys((port for port, _, _ in ports), 0.0)
    rows_out: list[dict[str, Any]] = []
    errors: list[str] = []
    if history is None:  # an unreadable history would re-append every noted event
        errors.append(f"{PHASE4} unreadable: pass skipped")
        events = []
    elif not isinstance(events, list):
        errors.append(f"events is not a list: {type(events).__name__}")
        events = []
    seen ={(r["group"], r["event_id"]) for r in history or []
            if isinstance(r.get("group"), str) and isinstance(r.get("event_id"), str)}
    steps.mark("judge")
    for event in events:
        if not isinstance(event, dict):
            errors.append(f"event is not an object: {type(event).__name__}")
            continue
        eid = event.get("event_id")
        if not isinstance(eid, str) or not eid.strip():
            errors.append(f"event without event_id: {str(eid)[:80]!r}")
            continue
        raw = event.get("origin")
        label = raw if isinstance(raw, str) and raw else "unknown"
        if label == "live":
            label = origin  # a sweep or replay pass never stamps live
        inputs = event.get("inputs")
        for port, group, adapter in ports:
            given = inputs.get(port) if isinstance(inputs, dict) else None
            if (group, eid) in seen or not isinstance(given, dict):
                continue
            began = steps.timer()
            try:
                key = _hopeless_key(port, eid, given) if _lacks_field(port, given) else None
                if key is not None and key in known:
                    kept.add(key)
                    continue
                judged = adapter(cast("dict[str, Any]", given))
            except Exception as exc:  # noqa: BLE001 - one port never fails the pass
                errors.append(f"{port} {eid!r}: {type(exc).__name__}")
                continue
            finally:
                spent[port] += steps.timer() - began
            if judged is None or judged[0] not in ("agree", "disagree"):
                if judged is None and key is not None:
                    kept.add(key)
                continue  # not judged: no row, retried next pass (unless remembered)
            verdict, n6, conveyor = judged
            n6_text, conveyor_text = _text(n6), _text(conveyor)
            if verdict == "agree":
                n6_text = conveyor_text
            elif n6_text == conveyor_text:
                n6_text = f"disagree: {n6_text}"
            seen.add((group, eid))
            rows_out.append({"group": group, "event_id": eid, "n6_decision": n6_text,
                             "conveyor_decision": conveyor_text, "safe": False,
                             "origin": "rehearsal" if port in REHEARSAL_PORTS else label, "port": port})
    steps.mark(None)
    steps.add("".join(f" judge_{port}={seconds:.3f}" for port, seconds in spent.items()) + " remembered=")
    # saved first: the line says what the file holds, not what was meant
    saved = kept == known or _save_hopeless(base / HOPELESS, kept)
    steps.add(str(len(kept if saved else known)))
    steps.mark("write")
    try:
        base.mkdir(parents=True, exist_ok=True)
        with (base / PHASE4).open("a", encoding="utf-8") as out:
            out.writelines(json.dumps(r, sort_keys=True) + "\n" for r in rows_out)
        if errors:
            _log_errors(base, errors, clock())
    except OSError:
        return 0
    return len(rows_out)


ERRORS_TAIL_BYTES = 1024 * 1024  # N6P4REQ1: the window of phase4_errors.log the daily dedup reads


def _log_errors(base: Path, errors: list[str], now: datetime) -> None:
    """N6P4REQ1 R2: append each error text at most once per call and once per clock-day (the
    stamp's date): a text the log's tail already holds under today's date is not written again.
    Raises OSError; the caller decides."""
    stamp = now.isoformat()
    day = stamp[:10]
    path = base / PHASE4_ERRORS
    done: set[str] = set()
    if path.exists():
        with path.open("rb") as source:
            size = os.fstat(source.fileno()).st_size
            source.seek(max(0, size - ERRORS_TAIL_BYTES))
            lines = source.read(ERRORS_TAIL_BYTES).decode("utf-8", errors="replace").split("\n")
        # shortcut: a day with over 1 MiB of distinct errors may repeat an older text; still bounded by the distinct set
        for line in lines[1:] if size > ERRORS_TAIL_BYTES else lines:
            when, _, text = line.rstrip("\r").partition(" ")  # text-mode append writes \r\n on Windows
            if when[:10] == day:
                done.add(text)
    fresh = [e for e in dict.fromkeys(errors) if e not in done]
    if fresh:
        with path.open("a", encoding="utf-8") as log:
            log.writelines(f"{stamp} {e}\n" for e in fresh)


# N6P4INBOX1: the conveyor ledger is ~12 MB and grows, so a pass reads only its tail window
CI_LEDGER_TAIL_BYTES = 4 * 1024 * 1024
INBOX_MAX_BYTES = 8 * 1024 * 1024  # over this the inbox is not re-read: append nothing (no duplicates)
CI_EVENT_MAX_BYTES = 64 * 1024  # F3: one encoded inbox event; a real (lane, sha) holds a few rows
_LOCK_OFFSET = 1 << 30  # F1: the nt lock byte, far past INBOX_MAX_BYTES of content
_CI_ROWS = ("ci_pending", "ci_rerun", "ci_result")
CONVEYOR_MAX_BYTES = 4 * 1024 * 1024  # N6P4REQ1: scripts/conveyor.py is ~0.6 MB
_REQ_NAME = "REQUIRED_WORKFLOWS"
REQ_UNREADABLE = "ci_inbox: required-check source unreadable (scripts/conveyor.py REQUIRED_WORKFLOWS)"
REEMIT_SUFFIX = "#required"


def required_workflows(root: Path) -> list[str] | None:
    """N6P4REQ1 R1: the conveyor's own required workflow set (the one it waits for), read from
    scripts/conveyor.py without importing it: bytes, size-capped, ast-parsed. Exactly one binding of
    REQUIRED_WORKFLOWS in the file, a top-level plain assignment of a tuple/list of non-empty,
    unique str literals; anything else is None (the caller fails closed)."""
    try:
        with (root / "scripts" / "conveyor.py").open("rb") as source:
            data = source.read(CONVEYOR_MAX_BYTES + 1)
        if len(data) > CONVEYOR_MAX_BYTES:
            return None
        tree = ast.parse(data)
    except (OSError, SyntaxError, ValueError, RecursionError, MemoryError):
        return None
    binds = [n for n in ast.walk(tree)
             if (isinstance(n, ast.Name) and n.id == _REQ_NAME and not isinstance(n.ctx, ast.Load))
             or (isinstance(n, (ast.Global, ast.Nonlocal)) and _REQ_NAME in n.names)
             or (isinstance(n, ast.alias) and (n.asname or n.name) == _REQ_NAME)
             or (isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.name == _REQ_NAME)]
    assign = next((s for s in tree.body if isinstance(s, ast.Assign) and s.targets == binds), None)
    if len(binds) != 1 or assign is None or not isinstance(assign.value, (ast.Tuple, ast.List)):
        return None
    elts = assign.value.elts
    names = [e.value for e in elts if isinstance(e, ast.Constant) and isinstance(e.value, str)]
    if not names or len(names) != len(elts) or len(set(names)) != len(names) or not all(n.strip() for n in names):
        return None
    return names


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """json pairs hook: a key said twice has no one meaning, so the whole record is refused."""
    record = dict(pairs)
    if len(record) != len(pairs):
        raise ValueError("duplicate JSON key")
    return record


def _object_lines(path: Path, cap: int, *, tail: bool,
                  pairs_hook: Callable[[list[tuple[str, Any]]], Any] | None = None) -> list[dict[str, Any]] | None:
    """Complete JSON-object lines, read as bytes and capped; None when missing, unreadable or (not
    ``tail``) over ``cap``. A cut first line (tail window) is dropped; an unterminated last line is
    dropped from the ledger (``tail``: a writer may be mid-line) but kept from the inbox (F2)."""
    try:
        with path.open("rb") as source:
            size = os.fstat(source.fileno()).st_size
            if size > cap and not tail:
                return None
            start = max(0, size - cap)
            source.seek(max(0, start - 1))  # F5: one byte more, so a window starting on a row keeps it
            pieces = source.read(cap + (start > 0)).split(b"\n")
    except OSError:
        return None
    if start:
        pieces = pieces[1:]  # b"" when the byte before the window is LF, else the cut line
    rows: list[dict[str, Any]] = []
    for piece in pieces[:-1] if tail else pieces:
        try:
            row = json.loads(piece.decode("utf-8"), object_pairs_hook=pairs_hook)
        except (ValueError, RecursionError):
            continue
        if isinstance(row, dict):
            rows.append(cast("dict[str, Any]", row))
    return rows


CHECK_NAMES_MAX = 32  # N6P4CHECKS1: the conveyor records len(REQUIRED_WORKFLOWS) names
CHECK_NAME_MAX_CHARS = 100


def _check_names(row: dict[str, Any]) -> list[str] | None:
    """N6P4CHECKS1: the check names a success ci_result row recorded, or None (red row, no names,
    or a malformed list: not a list, empty, over the cap, a non-str/empty/overlong or repeated name)."""
    names = row.get("check_names")
    if row.get("result") != "success" or type(names) is not list or not 0 < len(names) <= CHECK_NAMES_MAX:
        return None
    if not all(type(n) is str and 0 < len(n) <= CHECK_NAME_MAX_CHARS and n.strip() for n in names):
        return None
    return names if len(set(names)) == len(names) else None


def ci_inbox(root: Path, *, clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> int:
    """N6P4INBOX1: ci_watch inbox events built only from build/conveyor/events.jsonl rows; returns
    events appended to phase4_inbox.jsonl. One event per distinct (lane, 40-hex sha) ci_result with
    a str ts that the lane's next finish row closes (F4, F9). ``events`` is bounded (F3): the lane's
    ci rows for that sha, then the lane's last ci_result when it is another sha, so compare_finish
    still sees which sha the finish closed (sha_unbound stays truthful). N6P4REQ1: every event
    carries ``required`` = the conveyor's REQUIRED_WORKFLOWS (required_workflows); an unreadable
    source writes no event and logs one line (fail closed). Inbox events from before this carry
    none and is never judged: _append_new re-emits each once with it."""
    switch, _, _ = _paths(root)
    if not switch.is_file():  # F8: main()'s switch test; a directory named SHADOW_ON is OFF
        return 0
    rows = _object_lines(root / "build" / "conveyor" / "events.jsonl", CI_LEDGER_TAIL_BYTES, tail=True,
                         pairs_hook=_no_duplicate_keys)
    inbox = root / "build" / "n6" / PHASE4_INBOX
    if not rows and not inbox.exists():  # nothing to build or re-emit: the source is not read
        return 0
    required = required_workflows(root)
    if required is None:
        try:
            _log_errors(root / "build" / "n6", [REQ_UNREADABLE], clock())
        except OSError:
            pass
        return 0
    mine: dict[tuple[str, Any], list[dict[str, Any]]] = {}  # (lane, sha) -> its ci rows, never pruned
    last: dict[str, dict[str, Any]] = {}  # lane -> its last ci_result row
    waiting: dict[str, dict[str, str]] = {}  # lane -> sha -> event_id, closed by the next finish
    out: list[tuple[str, bytes]] = []
    for row in rows or []:
        kind, lane = row.get("event"), row.get("lane")
        if not isinstance(lane, str) or not lane:
            continue
        sha, ts = row.get("sha"), row.get("ts")
        if kind in _CI_ROWS:
            if isinstance(sha, str):
                mine.setdefault((lane, sha), []).append(row)
            if kind == "ci_result":
                last[lane] = row
                if isinstance(sha, str) and _SHA40.fullmatch(sha) and isinstance(ts, str) and ts:
                    waiting.setdefault(lane, {})[sha] = f"ci_watch:{lane}:{sha}:{ts}"
        elif kind == "finish" and lane in waiting:
            for want, eid in waiting.pop(lane).items():
                bound = mine[(lane, want)] + ([last[lane]] if last[lane].get("sha") != want else [])
                given: dict[str, Any] = {"sha": want, "finish": row, "required": list(required)}
                checks = _check_names(next(r for r in reversed(mine[(lane, want)]) if r.get("event") == "ci_result"))
                if checks:  # N6P4CHECKS1: a green row's names as a check-runs document; else no checks, as before
                    given["checks"] = json.dumps({"total_count": len(checks), "check_runs": [
                        {"name": n, "head_sha": want, "status": "completed", "conclusion": "success"} for n in checks]})
                try:  # F7: one row that cannot be encoded is skipped alone
                    given["events"] = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in bound)
                    event = {"event_id": eid, "origin": "live", "inputs": {"ci_watch": given}}
                    json.dumps(event, sort_keys=True, ensure_ascii=False).encode("utf-8")  # raises on a lone surrogate
                    # ASCII on disk: U+2028/NEL never split a line in feed's splitlines(), no multibyte to tear
                    given["events"] = "".join(json.dumps(r) + "\n" for r in bound)
                    line = (json.dumps(event, sort_keys=True) + "\n").encode("ascii")
                except (ValueError, RecursionError):
                    continue
                if len(line) <= CI_EVENT_MAX_BYTES:  # F3: the whole event; over the cap is skipped, never cut
                    out.append((eid, line))
    if not out and not inbox.exists():
        return 0
    try:
        inbox.parent.mkdir(parents=True, exist_ok=True)
        lock = os.open(inbox, os.O_RDWR | os.O_CREAT)  # the inbox is its own lock: no second written path
    except OSError:
        return 0
    try:
        try:
            _inbox_lock(lock)
        except OSError:  # F1: another pass holds read-dedup-append; its events or the next pass's
            return 0
        try:
            return _append_new(inbox, out, required)
        finally:
            _inbox_lock(lock, unlock=True)
    finally:
        os.close(lock)


INTSEQ_MAX_CANDIDATES = 24  # N6P4INBOX3: conveyor.py's own cap; a longer list is not judged
INTSEQ_EVENT_MAX_BYTES = 64 * 1024
INTSEQ_MAX_PICKS = 32  # per candidate; more leaves patch_ids out
INTSEQ_GIT_TRIES = 5  # a row whose git failed this often is written without its patch_ids
INTSEQ_TRIES_FILE = "intseq_tries.json"
INTSEQ_TRIES_MAX_BYTES = 64 * 1024
INTSEQ_GIT_BUDGET_S = 40.0  # all git of one pass: conveyor.py kills this runner after N6_TIMEOUT_S (120 s)
INTSEQ_PATCH_MAX_BYTES = 16 * 1024 * 1024  # a pick with a larger patch gets no patch id


def _patch_text(argv: list[str], env: dict[str, str], timeout: float) -> bytes | None:
    """The stdout of one git, read through a pipe; None over INTSEQ_PATCH_MAX_BYTES, else as run(check=True)."""
    if timeout <= 0:
        raise subprocess.TimeoutExpired(argv, timeout)
    with subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          env=env, creationflags=NO_CONSOLE_WINDOW) as proc:  # closes the pipe and waits
        timer = threading.Timer(timeout, proc.kill)
        try:
            timer.start()
            text = cast(Any, proc.stdout).read(INTSEQ_PATCH_MAX_BYTES + 1)
            if len(text) <= INTSEQ_PATCH_MAX_BYTES and proc.wait():  # the timer's kill ends here too
                raise subprocess.CalledProcessError(proc.returncode, argv)
        finally:
            timer.cancel()
            proc.kill()
    return text if len(text) <= INTSEQ_PATCH_MAX_BYTES else None


def _patch_ids(root: Path, picks: object, deadline: float, clock: Callable[[], float],
               failed: list[bool] | None = None) -> list[str] | None:
    """N6INBOXPACK1: ``git patch-id --stable`` of each pick, read-only from the local repo; None when any pick
    is no 40-hex sha, unknown, without a diff or over the patch cap, when two are equal, or when git fails or
    runs out of time (only then ``failed`` gets an entry: a later pass may still tell)."""
    if (type(picks) is not list or len(picks) > INTSEQ_MAX_PICKS
            or not all(isinstance(p, str) and _SHA40.fullmatch(p) for p in picks)):
        return None
    ids: list[str] = []
    try:
        git = [resolve_trusted_executable("git", workspace=(root,)).argv0(workspace=(root,)), "-C", str(root)]
        env = trusted_environment(forced={"GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1",
                                          "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"})
        for pick in picks:
            text = _patch_text([*git, "diff-tree", "-p", "--no-ext-diff", "--no-textconv", pick], env, deadline - clock())
            if text is None:
                return None
            out = subprocess.run([*git, "patch-id", "--stable"], input=text, capture_output=True, env=env, check=True,
                                 timeout=deadline - clock(), creationflags=NO_CONSOLE_WINDOW).stdout
            found = re.fullmatch(rb"([0-9a-f]{40}) ([0-9a-f]{40})\s*", out)
            if not found or found[2].decode() != pick:
                return None
            ids.append(found[1].decode())
    except (OSError, subprocess.SubprocessError, TrustedExecutableError):
        if failed is not None:
            failed.append(True)
        return None
    return ids if len(set(ids)) == len(ids) else None


def _git_tries(path: Path) -> dict[str, int] | None:
    """Event id -> passes whose git failed for it; {} without a file, None when it cannot be trusted."""
    try:
        with path.open("rb") as source:
            raw = source.read(INTSEQ_TRIES_MAX_BYTES + 1)
        tries = json.loads(raw.decode("ascii"), object_pairs_hook=_no_duplicate_keys)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError):
        return None
    if len(raw) > INTSEQ_TRIES_MAX_BYTES or type(tries) is not dict:
        return None
    return tries if all(type(n) is int and n > 0 for n in tries.values()) else None


def _save_git_tries(path: Path, tries: dict[str, int]) -> bool:
    tmp = path.with_suffix(".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_bytes(json.dumps(tries).encode("ascii"))
        os.replace(tmp, path)
    except OSError:
        return False
    return True


def intseq_inbox(root: Path, clock: Callable[[], float] = time.monotonic) -> int:
    """N6P4INBOX3: intseq (R31) inbox events built only from the conveyor's ``intseq_snapshot`` rows
    in build/conveyor/events.jsonl (byte-read, tail-capped); returns events appended. A row needs a
    40-hex main_sha, a str chosen id and ts, and a candidate list within the cap (a truncated row has
    none): anything else writes nothing. A candidate without patch_ids gets them from local git when they
    can be told; a row whose git failed waits for a later pass, INTSEQ_GIT_TRIES passes at most. Shadow
    only: the judge's verdict changes nothing."""
    if not _paths(root)[0].is_file():
        return 0
    inbox = root / "build" / "n6" / PHASE4_INBOX
    held = _object_lines(inbox, INBOX_MAX_BYTES, tail=False) if inbox.exists() else []
    if held is None:  # _append_new refuses it too: no git for nothing
        return 0
    known = [r.get("event_id") for r in held]
    tries_file = inbox.with_name(INTSEQ_TRIES_FILE)
    tries = _git_tries(tries_file)
    waiting = dict(tries or {})  # still open; what this pass settles or no longer sees is taken out
    seen: set[str] = set()
    later: list[tuple[str, bytes]] = []
    deadline = clock() + INTSEQ_GIT_BUDGET_S
    rows = _object_lines(root / "build" / "conveyor" / "events.jsonl", CI_LEDGER_TAIL_BYTES, tail=True)
    if rows is None:  # not read is not gone: the saved retry counts stay
        return 0
    out: list[tuple[str, bytes]] = []
    for row in rows:
        chosen, sha, ts, cands = row.get("chosen"), row.get("main_sha"), row.get("ts"), row.get("candidates")
        if (row.get("event") != "intseq_snapshot" or "truncated" in row
                or not (isinstance(chosen, str) and chosen and isinstance(ts, str) and ts)
                or not (isinstance(sha, str) and _SHA40.fullmatch(sha))
                or type(cands) is not list or not 0 < len(cands) <= INTSEQ_MAX_CANDIDATES):
            continue
        eid = f"intseq:{chosen}:{ts}"
        if eid in known:  # judged once: its git is not run again every pass
            continue
        if clock() >= deadline:  # the rest waits for the next pass
            seen.update(waiting)  # not reached is not gone: their counts stay
            break
        seen.add(eid)
        failed: list[bool] = []
        for i, cand in enumerate(cands):
            if isinstance(cand, dict) and "patch_ids" not in cand:
                ids = _patch_ids(root, cand.get("picks"), deadline, clock, failed)
                if ids:
                    cands[i] = {**cand, "patch_ids": ids}
        event = {"event_id": eid, "origin": "live", "inputs": {"intseq": {
            "candidates": cands, "main_sha": sha, "events": [{"event": "dispatch", "lane": chosen}]}}}
        try:
            line = (json.dumps(event, sort_keys=True) + "\n").encode("ascii")
        except (ValueError, RecursionError, TypeError):
            continue
        if len(line) > INTSEQ_EVENT_MAX_BYTES:  # over the cap is skipped, never cut
            continue
        if failed and tries is not None:  # no answer is not "no patch id": the row waits, a few passes at most
            waiting[eid] = waiting.get(eid, 0) + 1  # kept at the last try too, until the row is in the inbox
            if waiting[eid] < INTSEQ_GIT_TRIES:
                later.append((eid, line))
                continue
        else:
            waiting.pop(eid, None)
        out.append((eid, line))
    waiting = {eid: n for eid, n in waiting.items() if eid in seen}
    if waiting != tries and not _save_git_tries(tries_file, waiting):
        out += later  # an uncounted wait would have no end
    return _append_locked(root, out)


def _finite(value: Any) -> bool:
    try:  # a 400-digit JSON int overflows isfinite: refused, never raised
        return type(value) in (int, float) and math.isfinite(value) and value >= 0
    except OverflowError:
        return False


def presence_inbox(root: Path) -> int:
    """N6P4INBOX4: presence (R10) inbox events built only from the conveyor's ``presence`` rows in
    build/conveyor/events.jsonl (byte-read, tail-capped); returns events appended. A row needs a
    present/away switch and its ``n6`` numbers (idle_s, away_after_min, pending_since, now); a row
    without them (written before this) writes nothing. Only those numbers are copied, never another
    field. The seed is the row's own ``was``. Shadow only: the judge's verdict changes nothing."""
    if not _paths(root)[0].is_file():
        return 0
    rows = _object_lines(root / "build" / "conveyor" / "events.jsonl", CI_LEDGER_TAIL_BYTES, tail=True)
    out: list[tuple[str, bytes]] = []
    for row in rows or []:
        state, was, n6 = row.get("state"), row.get("was"), row.get("n6")
        if row.get("event") != "presence" or {state, was} != {PRESENT, AWAY} or not isinstance(n6, dict):
            continue
        nums = {k: n6.get(k) for k in ("idle_s", "away_after_min", "pending_since", "now")}
        if not all(_finite(v) for v in nums.values()):
            continue
        prior = [] if was == PRESENT else [{"event": "presence", "state": AWAY, "was": PRESENT}]
        eid = f"presence:{nums['now']!r}:{state}"
        event = {"event_id": eid, "origin": "live", "inputs": {"presence": {
            "prior": prior, "idle_s": nums["idle_s"], "pace": {"away_after_min": nums["away_after_min"]},
            "pending_since": nums["pending_since"], "now": nums["now"],
            "events": [{"event": "presence", "state": state, "was": was}]}}}
        out.append((eid, (json.dumps(event, sort_keys=True) + "\n").encode("ascii")))
    return _append_locked(root, out)


def reader_inbox(root: Path) -> int:
    """N6P4R26: reader (R26) inbox events built only from the conveyor's ``reader_n6`` rows in
    build/conveyor/events.jsonl (byte-read, tail-capped); returns events appended. Only the row's
    ``n6`` words are copied (slice id, reading word, lane status), never another field; a row whose
    words are not bounded ASCII words in the vocabulary writes nothing. The conveyor writes the row
    only after a valid reading, so a disabled reader (no key) gives no row. Shadow only."""
    if not _paths(root)[0].is_file():
        return 0
    rows = _object_lines(root / "build" / "conveyor" / "events.jsonl", CI_LEDGER_TAIL_BYTES, tail=True)
    out: list[tuple[str, bytes]] = []
    for row in rows or []:
        n6, ts = row.get("n6"), row.get("ts")
        if row.get("event") != "reader_n6" or not isinstance(n6, dict) or not isinstance(ts, str) \
                or not _TS.fullmatch(ts):
            continue
        words = {k: n6.get(k) for k in ("report", "kind", "status")}
        if not reader_valid(words):
            continue
        eid = f"reader:{words['report']}:{ts}"
        event = {"event_id": eid, "origin": "live", "inputs": {"reader": words}}
        out.append((eid, (json.dumps(event, sort_keys=True) + "\n").encode("ascii")))
    return _append_locked(root, out)


_TS = re.compile(r"[0-9T:.+Z-]{10,40}")  # the conveyor's ISO time stamp, ASCII and bounded


FF_RECEIPT_DIR = "ffpush"  # build/n6/ffpush/<sha>.json, written by N6 only, never by the conveyor
FF_RECEIPT_MAX_BYTES = 1024


def _ff_receipt(root: Path, sha: str) -> str | None:
    """N6P4FF1FIX: N6's own decision for ``sha`` from build/n6/ffpush/<sha>.json, or None. The file
    must be a regular non-link file of at most FF_RECEIPT_MAX_BYTES ASCII bytes holding one JSON
    object whose "sha" is ``sha`` and whose "status" is in FFPUSH_DECISIONS. Never raises."""
    if not isinstance(sha, str) or not _SHA40.fullmatch(sha):
        return None
    path = root / "build" / "n6" / FF_RECEIPT_DIR / f"{sha}.json"
    reparse = stat.FILE_ATTRIBUTE_REPARSE_POINT  # a junction is no S_IFLNK on nt and O_NOFOLLOW is absent there

    def folders() -> list[tuple[int, int]] | None:  # no link or junction on the way in
        ids: list[tuple[int, int]] = []
        for d in (root / "build", root / "build" / "n6", path.parent):
            st = os.lstat(d)
            if not stat.S_ISDIR(st.st_mode) or getattr(st, "st_file_attributes", 0) & reparse:
                return None
            ids.append((st.st_dev, st.st_ino))
        return ids

    try:
        way_in = folders()
        if way_in is None:
            return None
        before = os.lstat(path)
        if not stat.S_ISREG(before.st_mode) or getattr(before, "st_file_attributes", 0) & reparse \
                or before.st_nlink != 1 or before.st_size > FF_RECEIPT_MAX_BYTES:
            return None  # a hardlink shares its bytes with a file outside build/n6
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0))
        try:
            opened = os.fstat(fd)
            if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino) \
                    or not stat.S_ISREG(opened.st_mode):
                return None  # swapped between the check and the open
            if folders() != way_in:
                return None  # the same file reached through another folder
            data = os.read(fd, FF_RECEIPT_MAX_BYTES + 1)
        finally:
            os.close(fd)
        if len(data) > FF_RECEIPT_MAX_BYTES:
            return None
        receipt = json.loads(data.decode("ascii"), object_pairs_hook=_no_duplicate_keys)
    except (OSError, ValueError, RecursionError):  # UnicodeDecodeError and JSONDecodeError are ValueErrors
        return None
    if not isinstance(receipt, dict):
        return None
    status = cast(dict[str, Any], receipt).get("status")
    if cast(dict[str, Any], receipt).get("sha") != sha or not isinstance(status, str) \
            or status not in FFPUSH_DECISIONS:
        return None
    return status


def ff_inbox(root: Path) -> int:
    """N6P4FF1: read-only R19R20 inbox events from the conveyor's real ledger rows; returns events
    appended. One ``ffpush:<sha>:<ts>`` event per push whose 40-hex sha an earlier fast_forward row
    in the window moved main to (a sha with more push rows counts once, at its first usable row's
    time): the conveyor pushed ("pass") and the N6 side is N6's own receipt
    for that sha (_ff_receipt), never a ledger value. Only sha and ts are copied; the approval and
    ci_run fields never leave the ledger. A push without that fast_forward or without a valid N6
    receipt writes nothing (N6P4FF1FIX: no N6 decision is invented). Never git/network."""
    switch, _, _ = _paths(root)
    if not switch.is_file():
        return 0
    rows = _object_lines(root / "build" / "conveyor" / "events.jsonl", CI_LEDGER_TAIL_BYTES, tail=True)
    forwarded: set[str] = set()
    counted: set[str] = set()  # the conveyor may write a sha's push row again (recorded at least once)
    out: list[tuple[str, bytes]] = []
    for row in rows or []:
        kind, sha, ts = row.get("event"), row.get("sha"), row.get("ts")
        if kind not in ("fast_forward", "push") or not isinstance(sha, str) or not _SHA40.fullmatch(sha):
            continue
        if kind == "fast_forward":
            forwarded.add(sha)
        elif sha in forwarded and sha not in counted and isinstance(ts, str) and ts and (n6 := _ff_receipt(root, sha)):
            eid = f"ffpush:{sha}:{ts}"
            event = {"event_id": eid, "origin": "live",
                     "inputs": {"ffpush": {"sha": sha, "status": n6, "conveyor": "pass"}}}
            line = (json.dumps(event, sort_keys=True) + "\n").encode("ascii")  # ASCII: a lone surrogate is escaped
            if len(line) <= CI_EVENT_MAX_BYTES:  # a hostile ts is skipped, never cut
                counted.add(sha)
                out.append((eid, line))
    return _append_locked(root, out)


def _append_locked(root: Path, out: list[tuple[str, bytes]]) -> int:
    """intseq/presence/reader/ff: append ``out`` under the inbox lock; the ci_watch re-emit is ci_inbox's alone."""
    if not out:
        return 0
    inbox = root / "build" / "n6" / PHASE4_INBOX
    try:
        inbox.parent.mkdir(parents=True, exist_ok=True)
        lock = os.open(inbox, os.O_RDWR | os.O_CREAT)
    except OSError:
        return 0
    try:
        try:
            _inbox_lock(lock)
        except OSError:
            return 0
        try:
            return _append_new(inbox, out, [], reemit=False)
        finally:
            _inbox_lock(lock, unlock=True)
    finally:
        os.close(lock)


CLEANUP_SNAPSHOT_MAX_BYTES = 4 * 1024  # N6P4INBOX2: conveyor.py's own cap; a bigger row is not judged
_REL_WORKTREE = re.compile(r"\.claude/worktrees/[A-Za-z0-9_.-]{1,64}")
_ISO_KEYS = ("now", "finished_ts")


def cleanup_inbox(root: Path) -> int:
    """N6P4INBOX2: cleanup (R21) inbox events built only from the conveyor's ``cleanup_snapshot`` rows
    in build/conveyor/events.jsonl (byte-read, tail-capped); returns events appended. A row needs a
    repo-relative worktree (never an absolute path), a 40-hex head, aware ISO times and the
    conveyor's own decision; anything else writes nothing. Shadow only: the verdict changes nothing."""
    if not _paths(root)[0].is_file():
        return 0
    rows = _object_lines(root / "build" / "conveyor" / "events.jsonl", CI_LEDGER_TAIL_BYTES, tail=True)
    root_norm = root.resolve().as_posix()
    out: list[tuple[str, bytes]] = []
    for row in rows or []:
        lane, ts, rel, head, ev, dec = (row.get(k) for k in
                                        ("lane", "ts", "worktree", "head", "evidence", "decision"))
        shas = row.get("main_shas")
        try:
            size = len(json.dumps(row, ensure_ascii=True))
            aware = all(datetime.fromisoformat(row[k]).tzinfo is not None for k in _ISO_KEYS)
            picks = ev.get("picks") if type(ev) is dict else None
            # more than one main sha only as exactly the equivalence picks' targets with a commits list (F1)
            shas_ok = type(shas) is list and (len(shas) <= 1 or (
                type(picks) is dict and type(row.get("commits")) is list
                and sorted(shas) == sorted(set(picks.values()))))
            commits = row.get("commits")
            # N6P4INBOX2FIX3 F6: a non-dict picks (even a falsy one) never skips these shape checks
            if type(picks) is not dict or picks or "commits" in row:  # FIX2 F3: picks name exactly the commits, ending at the head
                shas_ok = (shas_ok and type(picks) is dict and type(commits) is list and commits
                           and set(picks) == set(commits) and len(commits) == len(set(commits))
                           and commits[-1] == head and sorted(shas) == sorted(set(picks.values())))
            elif type(dec) is dict and dec.get("event") == "cleanup":  # a removal without picks: only the head itself
                shas_ok = shas in ([], [head])  # none: no proof, the judge disagrees, so the row stays
            timeout = row.get("timeout_s")  # F4: a positive bounded int, never a bool
            timeout_ok = type(timeout) is int and 0 < timeout <= 10**7
        except (KeyError, TypeError, ValueError, RecursionError):
            continue
        if (row.get("event") != "cleanup_snapshot" or "truncated" in row or not aware
                or size > CLEANUP_SNAPSHOT_MAX_BYTES
                or not (isinstance(lane, str) and lane and isinstance(ts, str) and ts)
                or not (isinstance(rel, str) and _REL_WORKTREE.fullmatch(rel) and ".." not in rel)
                or not (isinstance(head, str) and _SHA40.fullmatch(head))
                or not shas_ok or type(ev) is not dict
                or type(dec) is not dict or dec.get("event") not in ("cleanup", "cleanup_refused")
                or not timeout_ok):
            continue
        eid = f"cleanup:{lane}:{ts}:{dec['event']}"  # a removal and a refusal can share a second
        record = {k: row.get(k) for k in ("branch", "status", "head", "finished_ts")}
        if "commits" in row:  # the judge checks it is a 40-hex list ending at the head
            record["commits"] = row["commits"]
        event = {"event_id": eid, "origin": "live", "inputs": {"cleanup": {
            "lanes": [{"lane": lane, "worktree": f"{root_norm}/{rel}", **record}],
            "main_shas": shas, "evidence": {lane: ev}, "events": [{**dec, "lane": lane}],
            "now": row["now"], "timeout_s": row["timeout_s"], "root": root_norm}}}
        try:
            line = (json.dumps(event, sort_keys=True) + "\n").encode("ascii")
        except (ValueError, RecursionError, TypeError):
            continue
        out.append((eid, line))
    if not out:
        return 0
    inbox = root / "build" / "n6" / PHASE4_INBOX
    try:
        inbox.parent.mkdir(parents=True, exist_ok=True)
        lock = os.open(inbox, os.O_RDWR | os.O_CREAT)
    except OSError:
        return 0
    try:
        try:
            _inbox_lock(lock)
        except OSError:
            return 0
        try:
            return _append_new(inbox, out, [], reemit=False)
        finally:
            _inbox_lock(lock, unlock=True)
    finally:
        os.close(lock)


def _inbox_lock(fd: int, unlock: bool = False) -> None:
    """F1: a non-blocking exclusive lock held on the inbox fd (conveyor.py's real_instance_lock); raises
    OSError when another handle holds it, dropped when the handle closes. On nt the locked byte sits at
    _LOCK_OFFSET, far past any content (INBOX_MAX_BYTES), so the mandatory lock never blocks a read or append."""
    if os.name == "nt":
        import msvcrt
        os.lseek(fd, _LOCK_OFFSET, 0)
        msvcrt.locking(fd, msvcrt.LK_UNLCK if unlock else msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_UN if unlock else fcntl.LOCK_EX | fcntl.LOCK_NB)


def _append_new(inbox: Path, out: list[tuple[str, bytes]], required: list[str], *, reemit: bool = True) -> int:
    """Under the inbox lock: append the events whose id the inbox does not hold yet, in one write.
    N6P4REQ1: a held ci_watch event without ``required`` (written before N6P4REQ1) is never
    judged by _ci_watch, so it never got a row; it is re-emitted once as ``<id>#required`` with
    only its ci_watch input plus ``required``, so feed's (group, event_id) dedup gives one row."""
    known = _object_lines(inbox, INBOX_MAX_BYTES, tail=False) if inbox.exists() else []
    if known is None:  # an unreadable inbox would re-append every event
        return 0
    seen = {e for r in known if isinstance(e := r.get("event_id"), str) and e}  # F6: [1] is unhashable
    lines = []
    for eid, line in out:
        if eid not in seen:
            seen.add(eid)
            lines.append(line)
    for row in known if reemit else []:
        eid, inputs = row.get("event_id"), row.get("inputs")
        given = inputs.get("ci_watch") if isinstance(inputs, dict) else None
        if not isinstance(eid, str) or not eid or not isinstance(given, dict) or "required" in given:
            continue
        new = eid + REEMIT_SUFFIX
        if new in seen:
            continue
        event = {"event_id": new, "origin": row.get("origin"),
                 "inputs": {"ci_watch": {**given, "required": list(required)}}}
        try:
            line = (json.dumps(event, sort_keys=True) + "\n").encode("ascii")
        except (ValueError, RecursionError, TypeError):
            continue
        if len(line) <= CI_EVENT_MAX_BYTES:
            seen.add(new)
            lines.append(line)
    if not lines:
        return 0
    payload = b"".join(lines)
    try:
        with inbox.open("ab+") as sink:
            if sink.seek(0, os.SEEK_END):
                sink.seek(-1, os.SEEK_END)
                if sink.read(1) != b"\n":  # a torn or unterminated last line stays its own line
                    payload = b"\n" + payload
            sink.write(payload)  # one append write per pass
    except OSError:
        return 0
    return len(lines)


RUNNER_ERRORS = "runner_errors.log"
TAIL = 300


def _failed(root: Path, now: datetime, text: str) -> str:
    """One line with the last TAIL chars of the failure, to stderr and build/n6/runner_errors.log
    (the runner's own log; the conveyor discards its stderr). A log write failure is ignored."""
    tail = " ".join(text.split())[-TAIL:]
    print(f"n6_shadow failed: {tail}", file=sys.stderr)
    try:
        # backslashreplace as on stderr: a lone surrogate in the text must not lose the line
        with (root / "build" / "n6" / RUNNER_ERRORS).open("a", encoding="utf-8",
                                                        errors="backslashreplace") as log:
            log.write(f"{now.isoformat()} {tail}\n")
    except OSError:
        pass
    return tail


def main(argv: list[str] | None = None, *, sleep: Callable[[float], None] | None = None,
         timer: Callable[[], float] = time.perf_counter) -> int:
    parser = argparse.ArgumentParser(description="N6 shadow runner (Phase 1)")
    parser.add_argument("--live", type=int, metavar="N", help="print the last N judged slices")
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--origin", choices=("live", "sweep", "replay"), default=None,
                        help="label for this run's notes and KPI rows (default: live)")
    args = parser.parse_args(argv)
    root = cast(Path, args.root)
    if args.live is not None:
        print(live(root, cast(int, args.live)), end="")
        return 0
    if args.origin is None:
        args.origin = "live"
        print("origin=live (default)", file=sys.stderr)  # a manual run is visible; conveyor path stays live
    run_id = os.urandom(16).hex()  # N6RUNLOG1: keys this run's pass line to its exit line
    on = _paths(root)[0].is_file()  # off: no exit line either, like the pass line
    code = 1  # an escaping exception exits 1
    steps = _Steps(root / "build" / "n6" / STEPS if on else None, timer)
    steps.start(f"{datetime.now(timezone.utc).isoformat()} run={run_id}")
    try:
        try:  # N6P4INBOX1: before judge(), so a pass that dies in judge still fills the inbox
            steps.mark("ci_inbox")
            ci_inbox(root)
        except Exception:  # noqa: BLE001 - the producer never stops a pass
            pass
        try:  # N6P4INBOX3: the R31 producer, the same rule
            steps.mark("intseq_inbox")
            intseq_inbox(root)
        except Exception:  # noqa: BLE001
            pass
        try:  # N6P4INBOX4: the R10 producer, the same rule
            steps.mark("presence_inbox")
            presence_inbox(root)
        except Exception:  # noqa: BLE001
            pass
        try:  # N6P4R26: the R26 producer, the same rule
            steps.mark("reader_inbox")
            reader_inbox(root)
        except Exception:  # noqa: BLE001
            pass
        try:  # N6P4FF1: its own call, so an unreadable REQUIRED_WORKFLOWS never stops R19R20
            steps.mark("ff_inbox")
            ff_inbox(root)
        except Exception:  # noqa: BLE001 - the producer never stops a pass
            pass
        try:  # N6P4INBOX2: the R21 producer, the same rule
            steps.mark("cleanup_inbox")
            cleanup_inbox(root)
        except Exception:  # noqa: BLE001
            pass
        try:
            steps.mark("judge_slices")
            judge(root, clock=lambda: datetime.now(timezone.utc), origin=cast(str, args.origin),
                  sleep=sleep, timer=timer, run_id=run_id)
        except Exception as error:  # the conveyor spawns this with stderr=DEVNULL: keep the cause
            _failed(root, datetime.now(timezone.utc), traceback.format_exc())
            if not isinstance(error, TornSnapshot):  # a torn snapshot is retried on the next pass
                return 1
        steps.mark("read_inbox")
        inbox = _jsonl(root / "build" / "n6" / PHASE4_INBOX)
        feed(root, inbox, clock=lambda: datetime.now(timezone.utc), origin=cast(str, args.origin), steps=steps)
        steps.mark("daily")
        daily(root, clock=lambda: datetime.now().astimezone())  # local day; never fails the pass
        code = 0
        return 0
    finally:
        steps.mark(None)
        if on:
            _record_exit(root, at=datetime.now(timezone.utc), run_id=run_id, code=code)
            print(steps.line)  # the conveyor discards stdout; the same line is in STEPS


if __name__ == "__main__":
    sys.exit(main())
