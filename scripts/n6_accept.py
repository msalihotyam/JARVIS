"""N6ACCEPT1: the step-3 acceptance table, conveyor reference vs N6, one row per slice.

Read-only over ``build/n6/notes.jsonl`` (the shadow verdict notes, newest per lane; the N6RUNLOG1
``[conveyor_s=..] [n6_s=..]`` markers give the duration), ``build/n6/passes(.1).jsonl`` (the
N6RUNLOG1 ``{run, exit}`` lines give exit-0 %) and ``build/reports/<lane>.md`` (the conveyor
STATUS line); a row or run without those fields is not_measurable, never guessed. It prints one
markdown table, or writes it with ``--out`` to a path under ``build/n6/accept/`` only. It never
opens ``build/n6/kpi.db`` or any database, makes no network or model call and gives N6 no
authority: starting step 3 stays Salih's decision. Both inputs are written by other processes,
so each is size-capped and decoded strictly before parsing; a bad note line is an
``unreadable`` row (counted, never guessed), and a missing or unreadable report is not PASS.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))  # CLI: the sibling diff script
from n6_shadow_diff import _LANE, report_status  # noqa: E402

NOTES_CAP = 16 * 1024 * 1024  # notes.jsonl is ~0.5 MB today
REPORT_CAP = 1024 * 1024
PASSES_CAP = 2 * 1024 * 1024  # the runner rotates past 1 MiB on the next write, so allow overshoot
PASS_LINE_MAX = 512  # n6_shadow_run.PASS_LINE_MAX
NOTE_LINE_MAX = 1024  # real note lines are < 500 bytes; _NOTE backtracks quadratically on long text
PASSES = ("passes.1.jsonl", "passes.jsonl")  # oldest first: rotation can split a run's lines
_VERDICT = re.compile(r"[a-z_]{1,32}")
_RUN = re.compile(r"[0-9a-f]{32}")
# The runner's note text (n6_shadow_run, N6RUNLOG1 on main), kept here so this tool reads the
# duration markers whatever n6_shadow_diff version it sits beside.
_NOTE = re.compile(r"(?P<lane>\S+) (?P<verdict>disagree|false_pass|agree): conveyor (?P<cv>\w+) "
                   r"\((?P<cr>.*?)\); n6 (?P<nv>\w+) \((?P<nr>.*?)\)"
                   r"(?: \[report_sha256=(?P<sha>[0-9a-f]{64})\])?(?: \[snap=(?P<snap>snap_\w+)\])?"
                   r"(?: \[conveyor_s=(?P<conveyor_s>[-+0-9.e]+)\] \[n6_s=(?P<n6_s>[-+0-9.e]+)\])?"
                   r"(?: \[origin=(?P<origin>\w+)\])?", re.S)
HEADER = ("| slice | conveyor | n6 | agree | false_pass | duration | source |\n"
          "|---|---|---|---|---|---|---|")


@dataclass(frozen=True)
class Refused:
    reason: str


def _read_capped(path: Path, cap: int) -> bytes | Refused | None:
    """The file's bytes, None when absent, Refused when unreadable or over ``cap``."""
    try:
        with open(path, "rb") as f:
            data = f.read(cap + 1)
    except FileNotFoundError:
        return None
    except OSError as e:
        return Refused(f"{path.name}: {type(e).__name__}")
    return Refused(f"{path.name}: over {cap} bytes") if len(data) > cap else data


def _conveyor(root: Path, lane: str) -> str:
    data = _read_capped(root / "build" / "reports" / f"{lane}.md", REPORT_CAP)
    if data is None:
        return "MISSING"
    if isinstance(data, Refused):
        return "UNREADABLE"
    try:
        return report_status(data.decode("utf-8")) or "NO_STATUS"
    except UnicodeDecodeError:
        return "UNREADABLE"


def _seconds(raw: str | None) -> float | None:
    """A marker's duration when it is a finite, non-negative float; None is not_measurable."""
    try:
        value = float(raw) if raw is not None else None
    except ValueError:
        return None
    return value if value is not None and math.isfinite(value) and value >= 0 else None


def _note(raw: bytes) -> tuple[str, str, str] | None:
    """(lane, n6 verdict, duration cell) of one verdict note line, None when it is not one."""
    if len(raw) > NOTE_LINE_MAX:
        return None
    try:
        note = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    body = note.get("text") if isinstance(note, dict) else None
    m = _NOTE.fullmatch(body) if isinstance(body, str) else None
    if not m or not _LANE.fullmatch(m["lane"]) or not _VERDICT.fullmatch(m["nv"]):
        return None
    cv, n6 = _seconds(m["conveyor_s"]), _seconds(m["n6_s"])
    duration = f"cv={cv!r} n6={n6!r}" if cv is not None and n6 is not None else "-"
    return m["lane"], m["nv"], duration


def _exits(root: Path) -> tuple[int, int, int, int] | Refused:
    """(runs with an exit line, of them exit 0, not_measurable pass lines, unreadable lines) from
    passes.1.jsonl + passes.jsonl. Only an int exit keyed to a 32-hex run counts; never guessed."""
    exits: dict[str, int] = {}
    runs: list[str | None] = []
    unreadable = 0
    for name in PASSES:
        data = _read_capped(root / "build" / "n6" / name, PASSES_CAP)
        if isinstance(data, Refused):
            return data
        for raw in (data or b"").splitlines():
            if not raw.strip():
                continue
            try:
                line = json.loads(raw.decode("utf-8")) if len(raw) <= PASS_LINE_MAX else None
            except (UnicodeDecodeError, ValueError, RecursionError):
                line = None
            run = line.get("run") if isinstance(line, dict) else None
            if not isinstance(line, dict) or not isinstance(line.get("at"), str) or (
                    run is not None and not (isinstance(run, str) and _RUN.fullmatch(run))):
                unreadable += 1
            elif "exit" in line:
                code = line["exit"]
                if run is None or isinstance(code, bool) or not isinstance(code, int):
                    unreadable += 1
                else:
                    exits[run] = code
            elif "judged" in line:
                runs.append(run)
            else:
                unreadable += 1  # neither a pass line nor an exit line
    not_measurable = sum(1 for run in runs if run is None or run not in exits)
    return len(exits), sum(1 for c in exits.values() if c == 0), not_measurable, unreadable


def build(root: Path) -> str | Refused:
    """The acceptance table as markdown text, or Refused when the notes or passes file is unusable."""
    notes = root / "build" / "n6" / "notes.jsonl"
    data = _read_capped(notes, NOTES_CAP)
    if isinstance(data, Refused):
        return data
    exits = _exits(root)
    if isinstance(exits, Refused):
        return exits
    newest: dict[str, tuple[str, str, int]] = {}
    unreadable: list[int] = []
    for number, raw in enumerate((data or b"").splitlines(), 1):
        if not raw.strip():
            continue
        found = _note(raw)
        if found is None:
            unreadable.append(number)
        else:
            newest[found[0]] = (found[1], found[2], number)
    rows, agree, false_pass, no_duration = [HEADER], 0, 0, 0
    for lane in sorted(newest):
        n6, duration, number = newest[lane]
        conveyor = _conveyor(root, lane)
        same = (n6 == "pass") == (conveyor == "PASS")
        fp = n6 == "pass" and conveyor != "PASS"
        agree, false_pass, no_duration = agree + same, false_pass + fp, no_duration + (duration == "-")
        rows.append(f"| {lane} | {conveyor} | {n6} | {'yes' if same else 'no'} | "
                    f"{'yes' if fp else 'no'} | {duration} | build/n6/notes.jsonl:{number} |")
    rows += [f"| (unreadable) | - | - | - | - | - | build/n6/notes.jsonl:{n} |" for n in unreadable]
    pct = f"{100 * agree / len(newest):.1f}%" if newest else "-"
    measured, zero, exit_nm, passes_bad = exits
    exit0 = f"{100 * zero / measured:.1f}%" if measured else "-"
    rows.append(f"| TOTAL count={len(newest)} unreadable={len(unreadable)} | agreement={pct} | "
                f"false_pass={false_pass} | exit0={exit0} runs={measured} | "
                f"duration_not_measurable={no_duration} | exit_not_measurable={exit_nm} | "
                f"passes_unreadable={passes_bad} |")
    return "\n".join(rows) + "\n"


def out_path(root: Path, raw: str) -> Path | Refused:
    """``raw`` resolved, when it is a file strictly under build/n6/accept/."""
    try:
        accept = (root / "build" / "n6" / "accept").resolve()
        path = (root / raw).resolve()
    except (OSError, ValueError) as e:
        return Refused(f"--out unusable: {type(e).__name__}")
    if path == accept or not path.is_relative_to(accept):
        return Refused(f"--out must be a file under {accept}")
    return path


def main(argv: list[str] | None = None, root: Path = ROOT) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", help="write the table here (under build/n6/accept/ only)")
    args = ap.parse_args(argv)
    target = out_path(root, args.out) if args.out is not None else None
    if isinstance(target, Refused):
        print(f"refused: {target.reason}", file=sys.stderr)
        return 2
    table = build(root)
    if isinstance(table, Refused):
        print(f"refused: {table.reason}", file=sys.stderr)
        return 2
    if target is None:
        sys.stdout.write(table)
        return 0
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(table, encoding="utf-8")
    except OSError as e:
        print(f"refused: cannot write {target}: {type(e).__name__}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
