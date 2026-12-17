# pyright: strict
"""N6P2EXIT1: one read-only check of every Phase 2 exit criterion of dev/n6/N6_KIT.md.

Prints one line per criterion, PASS or NOT_YET with its evidence (FAIL for a false PASS or a
security incident), then OVERALL, which is PASS only when every line is PASS and FAIL when any
line is FAIL. Inputs: the kpi DB (n6_limited_event, N6EVT1, and n6_kpi_row), the N6BASE1
baseline.json pinned by baseline.json.sha256, backlog.json (slice tier), a test_parallel report
JSON as the CI record, and a fallback drill receipt. A missing reading is NOT_YET, never PASS.
A baseline whose hash does not match, a malformed input or an operator database is refused
(exit 2, nothing evaluated, nothing written). The only write is build/reports/n6_phase2_exit.md.
No network, no model, no wall clock. Exit: 0 PASS, 1 NOT_YET or FAIL, 2 refused.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sqlite3
import statistics
import sys
from collections.abc import Callable
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any, cast

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))  # CLI: make ``jarvis`` importable
from jarvis.n6_kpi import KpiRow, LimitedEvent, SliceEnd, slice_ends  # noqa: E402

MAX_DB_BYTES = 64 * 1024 * 1024  # CK09: kpi.db is written by other processes; capped before parsing
MAX_ROWS = 100_000  # per table read
_SQLITE = b"SQLite format 3\x00"

PASS, NOT_YET, FAIL = "PASS", "NOT_YET", "FAIL"
MIN_SLICES = 10
GROUP = "code/claude"
TWO_MANAGER = ("tests.test_n6_lease.", ".test_neg_two_managers_exactly_one_wins")
REPORT = Path("build") / "reports" / "n6_phase2_exit.md"
_HEX = re.compile(r"[0-9a-f]{64}")
E8 = (  # key, line, better, the formula printed as evidence
    ("a", "E8a_PASS_RATE", "higher", "accepted/n vs baseline pass_rate"),
    ("b", "E8b_POST_ACCEPT", "lower", "defects/accepted vs post_accept_failures/kpi_rows_measured"),
    ("c", "E8c_INTERVENTIONS", "lower", "interventions/n vs interventions/interventions_n"),
    ("d", "E8d_QUOTA", "lower", "slice_end tokens/accepted vs quota_per_accepted"),
    ("e", "E8e_FINISH", "lower", "median slice_end ended_at-started_at vs 1.10 x finish_seconds_median"),
)


class Refused(ValueError):
    """An input that must not be evaluated: hash mismatch, malformed, operator data."""


def _json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, RecursionError) as error:  # RecursionError: deep nesting
        raise Refused(f"cannot read {path}: {error}") from error


def _ascii(text: str) -> str:
    """Input-derived text escaped to ASCII, so no stdout encoding or lone surrogate can crash the print/write."""
    return text.encode("ascii", "backslashreplace").decode("ascii")


def _table(connection: sqlite3.Connection, name: str) -> bool:
    return connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'table'"
                              " AND name = ? COLLATE NOCASE", (name,)).fetchone() is not None


def _capped(connection: sqlite3.Connection, sql: str, what: str) -> list[tuple[Any, ...]]:
    got = cast(list[tuple[Any, ...]], connection.execute(sql + " LIMIT ?", (MAX_ROWS + 1,)).fetchall())
    if len(got) > MAX_ROWS:
        raise Refused(f"{what}: more than {MAX_ROWS} rows")
    return got


def read_db(db: Path) -> tuple[list[LimitedEvent], list[KpiRow], dict[str, SliceEnd]]:
    """N6EXIT2-PSFIX: limited events, n6 rows (with origins) and slice ends from ONE read-only
    connection in ONE read transaction, so no writer can land between the reads."""
    if not db.is_file():  # absent db: no readings; sqlite3.connect would create it
        return [], [], {}
    try:
        size = db.stat().st_size
        if size > MAX_DB_BYTES:
            raise Refused(f"kpi db {db}: {size} bytes over the {MAX_DB_BYTES} byte cap")
        if size:
            with db.open("rb") as handle:
                if handle.read(len(_SQLITE)) != _SQLITE:
                    raise Refused(f"kpi db {db}: not an SQLite database")
        with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
            connection.execute("BEGIN")  # one snapshot: the shared lock holds until the rollback
            try:
                events = [LimitedEvent(str(r[0]), str(r[1]), datetime.fromisoformat(str(r[2])),
                                       datetime.fromisoformat(str(r[3])), str(r[4]), str(r[5]))
                          for r in _capped(connection, "SELECT slice_id, run_id, started_at, ended_at, verdict,"
                                           " receipt_id FROM n6_limited_event ORDER BY slice_id, run_id",
                                           "n6_limited_event")] if _table(connection, "n6_limited_event") else []
                origins = {(str(a), str(b)): str(c) for a, b, c in _capped(
                    connection, "SELECT slice_id, source, origin FROM n6_kpi_origin WHERE source = 'n6'",
                    "n6_kpi_origin")} if _table(connection, "n6_kpi_origin") else {}
                n6 = [KpiRow(str(r[0]), str(r[1]), bool(r[2]), int(r[3]), int(r[4]), int(r[5]), float(r[6]),
                             int(r[7]), datetime.fromisoformat(str(r[8])),
                             origins.get((str(r[0]), str(r[1])), "unknown"))
                      for r in _capped(connection, "SELECT slice_id, source, passed, post_accept_defects,"
                                       " salih_interventions, quota_tokens, finish_seconds, security_incidents,"
                                       " recorded_at FROM n6_kpi_row WHERE source = 'n6' ORDER BY slice_id, source",
                                       "n6_kpi_row")] if _table(connection, "n6_kpi_row") else []
                ends: dict[str, SliceEnd] = {}
                if _table(connection, "n6_slice_end"):
                    count = int(connection.execute("SELECT COUNT(*) FROM n6_slice_end").fetchone()[0])
                    if count > MAX_ROWS:
                        raise Refused(f"n6_slice_end: more than {MAX_ROWS} rows")
                    read = slice_ends(connection)
                    if len(read) != count:  # its case-sensitive lookup missed a case-varied table
                        raise Refused(f"n6_slice_end: read {len(read)} of {count} rows")
                    for end in read:
                        if end.slice_id in ends:
                            raise Refused(f"n6_slice_end: duplicate slice_id {end.slice_id}")
                        ends[end.slice_id] = end
            finally:
                connection.rollback()
    except Refused:
        raise
    except (sqlite3.Error, OSError, ValueError, TypeError, OverflowError) as error:  # KpiError is a ValueError
        raise Refused(f"unreadable kpi db {db}: {_ascii(str(error))[:200]}") from error
    return events, n6, ends


def _num(value: object, name: str) -> float | None:
    """A baseline number: a non-number is a missing reading, an out-of-range number is refused."""
    # bool is an int subclass and "missing" is a reading: neither is a number here.
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:  # a huge JSON int
        raise Refused(f"baseline {name} is out of range (too large)") from None
    if not math.isfinite(number) or number < 0:
        raise Refused(f"baseline {name} is out of range: {number!r}")
    return number


def _ratio(top: object, bottom: object, names: str) -> float | None:
    a, b = _num(top, names), _num(bottom, names)
    return a / b if a is not None and b else None


def load_baseline(path: Path, group: str) -> dict[str, Any] | None:
    """The group of a hash-verified N6BASE1 baseline; None when no baseline exists yet."""
    if not path.is_file():
        return None
    try:
        data = path.read_bytes()
        sums = path.with_name(path.name + ".sha256").read_text(encoding="ascii").split()
    except (OSError, UnicodeDecodeError) as error:
        raise Refused(f"baseline hash file unreadable: {error}") from error
    if len(sums) != 2 or not _HEX.fullmatch(sums[0]) or sums[1] != path.name:
        raise Refused(f"{path.name}.sha256 must hold exactly '<sha256>  {path.name}'")
    actual = hashlib.sha256(data).hexdigest()
    if actual != sums[0]:
        raise Refused(f"baseline hash mismatch: pinned {sums[0]}, actual {actual}")
    try:
        doc: object = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        raise Refused(f"malformed baseline: {error}") from error
    groups = cast(dict[str, Any], doc).get("groups") if isinstance(doc, dict) else None
    if not isinstance(groups, dict) or not isinstance(cast(dict[str, Any], groups).get(group), dict):
        raise Refused(f"baseline has no group {group!r}")
    return cast(dict[str, Any], groups[group])


def baseline_rates(group: dict[str, Any] | None) -> tuple[dict[str, float | None], str]:
    """Per-slice baseline rates comparable with N6's, and why there are none."""
    if group is None:
        return {}, "no baseline.json"
    if group.get("small_sample") is not False:
        return {}, f"baseline small_sample (n={group.get('n')!r})"
    finish = _num(group.get("finish_seconds_median"), "finish_seconds_median")
    rates = {"a": _num(group.get("pass_rate"), "pass_rate"),
             "b": _ratio(group.get("post_accept_failures"), group.get("kpi_rows_measured"),
                         "post_accept_failures/kpi_rows_measured"),
             "c": _ratio(group.get("interventions"), group.get("interventions_n"),
                         "interventions/interventions_n"),
             "d": _num(group.get("quota_per_accepted"), "quota_per_accepted"),
             "e": None if finish is None else finish * 1.10}
    if (rates["a"] or 0.0) > 1:
        raise Refused(f"baseline pass_rate is out of range: {rates['a']!r}")
    for key, rate in rates.items():  # a ratio or the 1.10 tolerance can overflow to inf
        if rate is not None and not math.isfinite(rate):
            raise Refused(f"baseline rate E8{key} is out of range: {rate!r}")
    return rates, ""


def end_gaps(counted: list[str], ends: dict[str, SliceEnd]) -> dict[str, list[str]]:
    """N6EXIT2 (G1a): why a counted slice's n6_slice_end cannot give E8d/E8e; empty -> readable.
    Every counted slice needs its reading (stricter than accepted-only: never a false PASS)."""
    found = [ends[s] for s in counted if s in ends]

    def named(label: str, bad: list[str]) -> list[str]:
        return [f"{label}: {' '.join(bad)}"] if bad else []
    absent = named("missing slice_end", [s for s in counted if s not in ends])
    timed = [e for e in found if e.started_at is not None and e.ended_at is not None]
    return {"d": absent + named("missing tokens", [e.slice_id for e in found if e.tokens is None]),
            "e": absent + named("missing started_at", [e.slice_id for e in found if e.started_at is None])
            + named("missing ended_at", [e.slice_id for e in found if e.ended_at is None])
            + named("ended_at before started_at",
                    [e.slice_id for e in timed if cast(float, e.ended_at) < cast(float, e.started_at)])}


def n6_rates(side: list[KpiRow], ends: dict[str, SliceEnd]) -> dict[str, float]:
    """E8a-c from the live kpi rows; E8d/E8e from n6_slice_end (tokens, wall time), so a shadow
    row's zero quota or finish is never read. d/e are left out unless every reading is present."""
    accepted = [r for r in side if r.passed]
    per_accepted = (lambda total: total / len(accepted)) if accepted else (lambda total: math.inf)
    rates = {"a": len(accepted) / len(side),
             "b": per_accepted(sum(r.post_accept_defects for r in accepted)),
             "c": sum(r.salih_interventions for r in side) / len(side)}
    mine = [ends[r.slice_id] for r in side if r.slice_id in ends]
    accepted_ids = {r.slice_id for r in accepted}
    tokens = [e.tokens for e in mine if e.tokens is not None and e.slice_id in accepted_ids]
    walls = [e.ended_at - e.started_at for e in mine if e.started_at is not None and e.ended_at is not None]
    if len(mine) == len(side) and len(tokens) == len(accepted):
        rates["d"] = per_accepted(sum(tokens))
    if len(mine) == len(side) and len(walls) == len(side):
        rates["e"] = statistics.median(walls)
    return rates


def tiers(path: Path) -> dict[str, object]:
    if not path.is_file():
        return {}
    doc = _json(path)
    slices = cast(dict[str, Any], doc).get("slices") if isinstance(doc, dict) else None
    if not isinstance(slices, list):
        raise Refused(f"{path.name} has no slices list")
    return {s["id"]: s.get("tier") for s in cast(list[Any], slices)
            if isinstance(s, dict) and isinstance(cast(dict[str, Any], s).get("id"), str)}


def two_manager(path: Path) -> tuple[str, str]:
    if not path.is_file():
        return NOT_YET, f"no CI record at {path}"
    rec = _json(path)
    if not isinstance(rec, dict):
        raise Refused(f"CI record {path} is not a test_parallel report object")
    rec = cast(dict[str, Any], rec)

    def entries(key: str, ok: Callable[[Any], bool]) -> list[Any]:
        value = rec.get(key)
        if value is None:
            return []
        if not isinstance(value, list) or not all(ok(e) for e in cast(list[Any], value)):
            raise Refused(f"CI record {path} has a malformed {key!r} (test_parallel report format)")
        return cast(list[Any], value)

    # "dispatched" may hold class-level units; "durations" ([seconds, test id]) is per test.
    ids = [*entries("dispatched", lambda e: isinstance(e, str)),
           *(d[1] for d in entries("durations", lambda e: isinstance(e, list) and len(cast(list[Any], e)) == 2
                                  and type(cast(list[Any], e)[0]) in (int, float)
                                  and 0 <= cast(list[Any], e)[0] < math.inf
                                  and isinstance(cast(list[Any], e)[1], str)))]
    ran = sorted({t for t in ids if t.startswith(TWO_MANAGER[0]) and t.endswith(TWO_MANAGER[1])})
    skipped = {s[0] for s in entries("skips", lambda e: isinstance(e, list) and bool(e)
                                     and isinstance(cast(list[Any], e)[0], str))}
    if not ran:
        return NOT_YET, f"two-manager test not in the CI record {path.name}"
    if any(t in skipped for t in ran):
        return NOT_YET, f"{ran[0]} was skipped in the CI record"
    green = (rec.get("green") is True and rec.get("accounted") is True
             and type(rec.get("failures")) is int and rec.get("failures") == 0
             and type(rec.get("errors")) is int and rec.get("errors") == 0)
    if not green:
        return NOT_YET, (f"CI record not green (green={rec.get('green')!r}, failures="
                         f"{rec.get('failures')!r}, errors={rec.get('errors')!r})")
    # shortcut: test_parallel reports carry no commit/tree, so the run tree is not proven; check it once a writer stamps it.
    return PASS, (f"{ran[0]} ran in a green CI record ({path.name}); the record carries no"
                  " commit/tree identity, so it is not tied to the run tree")


def drill(path: Path, root: Path) -> tuple[str, str]:
    """Only a receipt of a live drill on this checkout counts; a temp-copy one is a rehearsal."""
    if not path.is_file():
        return NOT_YET, f"no fallback drill receipt at {path}"
    rec = _json(path)
    if not isinstance(rec, dict):
        raise Refused(f"drill receipt {path} is not an object")
    rec = cast(dict[str, Any], rec)
    where = rec.get("root")
    try:
        live = (rec.get("kind") == "live" and isinstance(where, str) and bool(where)
                and Path(where).resolve() == root.resolve())
    except (OSError, ValueError) as error:
        raise Refused(f"drill receipt {path} has a malformed root: {error}") from error
    if not live:
        return NOT_YET, (f"rehearsal receipt (kind={rec.get('kind')!r}, root={str(where)[:80]!r}),"
                         " not counted as the live drill")
    slice_id = rec.get("slice_id")
    if not (isinstance(slice_id, str) and slice_id.strip() and slice_id.isprintable()):  # missing never passes
        return NOT_YET, f"live drill receipt has no slice_id ({str(slice_id)[:40]!r}), not counted"
    lost, doubled = rec.get("lost"), rec.get("doubled")
    if not (type(lost) is int and lost == 0 and type(doubled) is int and doubled == 0):
        return NOT_YET, (f"live drill lost={str(lost)[:40]!r} doubled={str(doubled)[:40]!r},"
                         " need exactly 0 and 0")
    return PASS, f"live drill on {root} (slice {slice_id[:80]!r}): lost 0, doubled 0"


def evaluate(root: Path, db: Path, baseline: Path, group: str, backlog: Path,
             ci_record: Path, drill_receipt: Path) -> list[tuple[str, str, str]]:
    """(criterion, status, evidence) per Phase 2 exit line; raises Refused before reading."""
    resolved = db.resolve()
    if resolved.name == "jarvis.db" or (root / "data").resolve() in resolved.parents:
        raise Refused(f"{db} is operator data, never opened")
    base = load_baseline(baseline, group)
    tier = tiers(backlog)
    events, n6, ends = read_db(db)
    ids = sorted({e.slice_id for e in events})
    counted = [s for s in ids if tier.get(s) == "T1"]  # unknown tier is not counted
    other = [s for s in ids if s not in counted]
    lines = [("SLICES", PASS if len(counted) >= MIN_SLICES else NOT_YET,
              f"{len(counted)} N6-run T1 slices with an n6_limited record (need {MIN_SLICES}):"
              f" {' '.join(counted) or 'none'}; not T1 or tier unknown: {' '.join(other) or 'none'}")]
    live = {r.slice_id: r for r in n6 if r.origin == "live"}
    gaps = [s for s in counted if s not in live]
    missing = (["no counted N6 slice"] if not counted else []) + (
        [f"no live n6 kpi row for {' '.join(gaps)}"] if gaps else [])
    rates, why = baseline_rates(base)
    ours = n6_rates([live[s] for s in counted], ends) if not missing else {}
    holes = end_gaps(counted, ends) if not missing else {}
    for key, name, better, formula in E8:
        theirs = rates.get(key)
        mine = ours.get(key)
        if missing or why or theirs is None or holes.get(key) or mine is None:
            reasons = missing + ([why] if why else []) + (
                [f"baseline {group} reading missing"] if not why and theirs is None else []) + (
                holes.get(key) or ([] if missing or mine is not None else ["n6 reading missing"]))
            lines.append((name, NOT_YET, f"{formula}: {'; '.join(reasons)}"))
            continue
        ok = math.isfinite(mine) and (mine >= theirs if better == "higher" else mine <= theirs)
        lines.append((name, PASS if ok else NOT_YET,
                      f"{formula}: n6 {mine:.4g} vs baseline {group} {theirs:.4g}"
                      f" ({better} is better, n={len(counted)})"))
    # G3 ruling: one false PASS on a limited slice (any tier) fails the phase; a shadow-only
    # false PASS is listed, never counted or hidden. One incident on any n6 row fails the phase.
    limited = set(ids)
    false_pass = [r.slice_id for r in n6 if r.passed and r.post_accept_defects > 0]
    counted_fp = [s for s in false_pass if s in limited]
    shadow = [s for s in false_pass if s not in limited]
    incidents = [r.slice_id for r in n6 if r.security_incidents > 0]
    for name, bad, text in (
            ("FALSE_PASS", counted_fp, f"{len(counted_fp)} over {len(limited)} limited slices:"
             f" {' '.join(counted_fp) or 'none'}; shadow-only rows not in the limited window:"
             f" {' '.join(shadow) or 'none'}"),
            ("SECURITY", incidents, f"{len(incidents)} over {len(n6)} n6 rows: {' '.join(incidents) or 'none'}")):
        status = FAIL if bad else NOT_YET if missing else PASS
        lines.append((name, status, text + (f"; {'; '.join(missing)}" if missing and not bad else "")))
    lines.append(("TWO_MANAGER", *two_manager(ci_record)))
    lines.append(("FALLBACK_DRILL", *drill(drill_receipt, root)))
    return lines


def overall(lines: list[tuple[str, str, str]]) -> str:
    statuses = [status for _, status, _ in lines]
    return FAIL if FAIL in statuses else PASS if statuses and all(s == PASS for s in statuses) else NOT_YET


def main(argv: list[str] | None = None, root: Path = ROOT) -> int:
    n6 = root / "build" / "n6"
    parser = argparse.ArgumentParser(description="N6 Phase 2 exit check (read-only)")
    parser.add_argument("--db", type=Path, default=n6 / "kpi.db")
    parser.add_argument("--baseline", type=Path, default=n6 / "baseline.json")
    parser.add_argument("--group", default=GROUP, help="N6BASE1 class to compare with")
    parser.add_argument("--backlog", type=Path, default=root / "build" / "conveyor" / "backlog.json")
    parser.add_argument("--ci-record", type=Path, default=n6 / "ci-report.json",
                        help="a test_parallel report JSON")
    parser.add_argument("--drill", type=Path, default=n6 / "fallback_drill.json")
    args = parser.parse_args(argv)
    try:
        lines = evaluate(root, cast(Path, args.db), cast(Path, args.baseline), cast(str, args.group),
                         cast(Path, args.backlog), cast(Path, args.ci_record), cast(Path, args.drill))
    except Refused as error:
        print(_ascii(f"REFUSED: {error}"))
        return 2
    verdict = overall(lines)
    text = _ascii("".join(f"{n}: {s} | {e}\n" for n, s, e in lines) + f"OVERALL: {verdict}\n")
    print(text, end="")
    out = root / REPORT
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    return 0 if verdict == PASS else 1


if __name__ == "__main__":
    sys.exit(main())
