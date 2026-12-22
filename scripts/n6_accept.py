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
import hashlib
import json
import math
import os
import re
import stat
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


# rows kept out of the agreement, each counted on its own: report absent, report unreadable, report
# bytes differ from the note's report_sha256, report without a final PASS/BLOCKED STATUS, a
# non-finite duration marker, an n6 verdict that is neither pass nor block
EXCLUDED = ("missing", "bad_report", "report_changed", "torn", "nan", "n6_unmeasured")
LISTED_MAX = 50  # unreadable rows listed, the rest is one "+K more" row (K167)
ROWS_MAX = 5000  # slice rows listed; agreement and counts still cover every slice
_EOL = re.compile(rb"([^\r\n]*)(?:\r\n|\r|\n)")  # bytes.splitlines, one line in memory at a time
_OUT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}\.md")  # allow-list: no .db, no ADS ':'


@dataclass(frozen=True)
class Refused:
    reason: str


def _lines(data: bytes):
    return (m[1] for m in _EOL.finditer(data + b"\n"))  # an extra trailing blank line is skipped


def _strict_object(pairs: list) -> dict:
    """json object_pairs_hook: a duplicate key is a malformed line, never last-wins."""
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate key")
    return obj


def _no_constant(name: str):
    raise ValueError(f"{name} is not JSON")


def _json(raw: bytes):
    return json.loads(raw.decode("utf-8"), object_pairs_hook=_strict_object, parse_constant=_no_constant)


def _plain(root: Path, path: Path) -> os.stat_result | Refused | None:
    """lstat walk from ``root`` down to ``path``: the final part's stat, None when a part is absent,
    Refused on a link, junction or other reparse point anywhere, a parent that is not a directory or
    a final part that is not a plain single-link file. Nothing is ever followed."""
    parts = path.relative_to(root).parts
    for i in range(1, len(parts) + 1):
        part = root.joinpath(*parts[:i])
        try:
            info = os.lstat(part)
        except FileNotFoundError:
            return None
        except OSError as e:
            return Refused(f"{part.name}: {type(e).__name__}")
        reparse = getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        plain = (stat.S_ISREG(info.st_mode) and info.st_nlink == 1) if i == len(parts) else stat.S_ISDIR(info.st_mode)
        if reparse or stat.S_ISLNK(info.st_mode) or not plain:
            return Refused(f"{part.name}: a link or not a plain file, never opened")
    return info


def _read_capped(root: Path, path: Path, cap: int) -> bytes | Refused | None:
    """The plain file's bytes, None when absent, Refused when linked, unreadable or over ``cap``."""
    info = _plain(root, path)
    if not isinstance(info, os.stat_result):
        return info
    try:
        with open(path, "rb") as f:
            opened = os.fstat(f.fileno())
            if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                return Refused(f"{path.name}: replaced while opening, never read")
            data = f.read(cap + 1)
    except FileNotFoundError:
        return None
    except OSError as e:
        return Refused(f"{path.name}: {type(e).__name__}")
    # re-walk after the read: a parent swapped to a junction during the open/read is caught here
    # (CDX-N6ACCEPT2FIX F2); shortcut: a swap and swap-back across the read still passes, upgrade to
    # the handle's final path (GetFinalPathNameByHandle) if the tool leaves the single-operator setting
    after = _plain(root, path)
    if not isinstance(after, os.stat_result) or (after.st_dev, after.st_ino) != (opened.st_dev, opened.st_ino):
        return Refused(f"{path.name}: a link appeared or the file was replaced while reading")
    return Refused(f"{path.name}: over {cap} bytes") if len(data) > cap else data


def _conveyor(root: Path, lane: str) -> tuple[str, str | None]:
    """(STATUS, sha256 of the exact bytes read or None when nothing was read)."""
    data = _read_capped(root, root / "build" / "reports" / f"{lane}.md", REPORT_CAP)
    if data is None:
        return "MISSING", None
    if isinstance(data, Refused):
        return "UNREADABLE", None
    try:
        return report_status(data.decode("utf-8")) or "NO_STATUS", hashlib.sha256(data).hexdigest()
    except UnicodeDecodeError:
        return "UNREADABLE", None


def _seconds(raw: str | None) -> float | None:
    """A marker's duration when it is a finite, non-negative float; None is not_measurable."""
    try:
        value = float(raw) if raw is not None else None
    except ValueError:
        return None
    return abs(value) if value is not None and math.isfinite(value) and value >= 0 else None  # abs: -0.0


def _non_finite(raw: str | None) -> bool:
    try:
        return raw is not None and not math.isfinite(float(raw))
    except ValueError:
        return False


def _note(raw: bytes) -> tuple[str, str, str, str | None, bool] | None:
    """(lane, n6 verdict, duration cell, report_sha256 or None, a non-finite marker) of one verdict
    note line, None when it is not one."""
    if len(raw) > NOTE_LINE_MAX:
        return None
    try:
        note = _json(raw)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    body = note.get("text") if isinstance(note, dict) else None
    m = _NOTE.fullmatch(body) if isinstance(body, str) else None
    if not m or not _LANE.fullmatch(m["lane"]) or not _VERDICT.fullmatch(m["nv"]):
        return None
    cv, n6 = _seconds(m["conveyor_s"]), _seconds(m["n6_s"])
    duration = f"cv={cv!r} n6={n6!r}" if cv is not None and n6 is not None else "-"
    return m["lane"], m["nv"], duration, m["sha"], _non_finite(m["conveyor_s"]) or _non_finite(m["n6_s"])


def _ident(info: os.stat_result | Refused | None):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns) if isinstance(info, os.stat_result) else info


def _exits(root: Path) -> tuple[int, int, int, int] | Refused:
    """(runs with an exit line, of them exit 0, not_measurable pass lines, unreadable lines) from
    passes.1.jsonl + passes.jsonl. Only an int exit keyed to a 32-hex run counts; never guessed."""
    exits: dict[str, int] = {}
    conflicted: set[str] = set()  # a run with two different exits is never measured (no last-wins)
    runs: list[str | None] = []
    unreadable = 0
    first = root / "build" / "n6" / PASSES[0]
    before = _ident(_plain(root, first))
    for name in PASSES:
        data = _read_capped(root, root / "build" / "n6" / name, PASSES_CAP)
        if isinstance(data, Refused):
            return data
        for raw in _lines(data or b""):
            if not raw.strip():
                continue
            try:
                line = _json(raw) if len(raw) <= PASS_LINE_MAX else None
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
                elif run in conflicted or exits.get(run, code) != code:
                    unreadable += 1
                    conflicted.add(run)
                    exits.pop(run, None)
                else:
                    exits[run] = code
            elif "judged" in line:
                runs.append(run)
            else:
                unreadable += 1  # neither a pass line nor an exit line
    if _ident(_plain(root, first)) != before:  # rotated between the two reads (CDX-N6ACCEPT2FIX F3)
        return Refused(f"{first.name}: rotated while reading, rerun")
    not_measurable = sum(1 for run in runs if run is None or run not in exits)
    return len(exits), sum(1 for c in exits.values() if c == 0), not_measurable, unreadable


def build(root: Path) -> str | Refused:
    """The acceptance table as markdown text, or Refused when the notes or passes file is unusable."""
    notes = root / "build" / "n6" / "notes.jsonl"
    data = _read_capped(root, notes, NOTES_CAP)
    if isinstance(data, Refused):
        return data
    exits = _exits(root)
    if isinstance(exits, Refused):
        return exits
    newest: dict[str, tuple[str, str, int, str | None, bool]] = {}
    unreadable, listed = 0, []
    for number, raw in enumerate(_lines(data or b""), 1):
        if not raw.strip():
            continue
        found = _note(raw)
        if found is None:
            unreadable += 1
            if len(listed) < LISTED_MAX:
                listed.append(number)
        else:
            newest[found[0]] = (found[1], found[2], number, found[3], found[4])
    rows, agree, false_pass, no_duration = [HEADER], 0, 0, 0
    excluded = dict.fromkeys(EXCLUDED, 0)
    for index, lane in enumerate(sorted(newest)):
        n6, duration, number, note_sha, nan = newest[lane]
        conveyor, read_sha = _conveyor(root, lane)
        # one category per row, first match wins; only a valid row enters the agreement (K234-2)
        why = ("missing" if conveyor == "MISSING" else "bad_report" if conveyor == "UNREADABLE"
               else "report_changed" if note_sha is not None and note_sha != read_sha
               else "torn" if conveyor not in ("PASS", "BLOCKED") else "nan" if nan
               else "n6_unmeasured" if n6 not in ("pass", "block") else None)
        same = why is None and (n6 == "pass") == (conveyor == "PASS")
        fp = n6 == "pass" and conveyor != "PASS"
        agree, false_pass, no_duration = agree + same, false_pass + fp, no_duration + (duration == "-")
        if why is not None:
            excluded[why] += 1
        if index < ROWS_MAX:
            cell = why or ("yes" if same else "no")
            rows.append(f"| {lane} | {conveyor} | {n6} | {cell} | "
                        f"{'yes' if fp else 'no'} | {duration} | build/n6/notes.jsonl:{number} |")
    if len(newest) > ROWS_MAX:
        rows.append(f"| (more) +{len(newest) - ROWS_MAX} slices | - | - | - | - | - | build/n6/notes.jsonl |")
    rows += [f"| (unreadable) | - | - | - | - | - | build/n6/notes.jsonl:{n} |" for n in listed]
    if unreadable > len(listed):
        rows.append(f"| (unreadable) +{unreadable - len(listed)} more | - | - | - | - | - | build/n6/notes.jsonl |")
    out, valid = sum(excluded.values()), len(newest) - sum(excluded.values())
    # fail-closed: more than 5% excluded (an unreadable note line may hide a lane's newest verdict,
    # so it counts as excluded) or none valid gives no agreement number
    seen = len(newest) + unreadable
    pct = ("-" if not seen else "olculemedi" if (out + unreadable) * 20 > seen or not valid
           else f"{100 * agree / valid:.1f}%")
    measured, zero, exit_nm, passes_bad = exits
    exit0 = f"{100 * zero / measured:.1f}%" if measured else "-"
    rows.append(f"| TOTAL count={len(newest)} unreadable={unreadable} | agreement={pct} | "
                f"false_pass={false_pass} | exit0={exit0} runs={measured} | "
                f"duration_not_measurable={no_duration} | exit_not_measurable={exit_nm} | "
                f"passes_unreadable={passes_bad} valid={valid} excluded={out} "
                + " ".join(f"{k}={v}" for k, v in excluded.items()) + " |")
    return "\n".join(rows) + "\n"


def out_path(root: Path, raw: str) -> Path | Refused:
    """``raw`` as a new ``<name>.md`` directly in build/n6/accept/: no link, junction or reparse
    point on the way, nothing already there (never overwritten), never under data/ or a .db."""
    try:
        accept = Path(os.path.abspath(root / "build" / "n6" / "accept"))
        path = Path(os.path.abspath(root / raw))
        under_data = any(path.resolve().is_relative_to(d.resolve()) for d in (root / "data", ROOT / "data"))
    except (OSError, ValueError) as e:
        return Refused(f"--out unusable: {type(e).__name__}")
    names = (path.name, Path(raw).name)  # Windows abspath drops a trailing dot or blank: check raw too
    if path.parent != accept or any(not _OUT_NAME.fullmatch(n) or ".db" in n.lower() for n in names):
        return Refused(f"--out must be a new <name>.md directly in {accept}")
    if under_data:
        return Refused("--out resolves under data/, never written")
    found = _plain(Path(os.path.abspath(root)), path)
    if found is not None:
        return found if isinstance(found, Refused) else Refused(f"{path.name}: exists, never overwritten")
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
    base = Path(os.path.abspath(root))
    try:
        # shortcut: a junction swapped in during mkdir, or between the walk below and the "x" create,
        # can leave an empty dir or empty .md outside the tree (CDX-N6ACCEPT2FIX F1, never content or an
        # overwrite); upgrade to handle-relative creation if the tool leaves the single-operator setting
        target.parent.mkdir(parents=True, exist_ok=True)
        if _plain(base, target) is not None:
            print(f"refused: {target.name}: a link appeared or the file exists", file=sys.stderr)
            return 2
        with open(target, "x", encoding="utf-8") as f:
            made = os.fstat(f.fileno())
            now = _plain(base, target)  # re-walk after create: a swap before open is caught here
            ours = isinstance(now, os.stat_result) and (now.st_dev, now.st_ino) == (made.st_dev, made.st_ino)
            if ours:
                f.write(table)
        if not ours:
            # never unlink by path: after the handle closes the path may name another file (review H1)
            print(f"refused: {target.name}: a link appeared while creating, nothing written", file=sys.stderr)
            return 2
    except OSError as e:
        print(f"refused: cannot write {target}: {type(e).__name__}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
