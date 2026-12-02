# pyright: strict
"""N6JUDGEPACK1: the N6 Phase 3 judge packet over the hash-pinned M9 acceptance set.

Lays out, for judges outside N6 (orchestrator, a second provider, Salih), the verified set hash,
each set case's inputs and observed verdicts (n6 / conveyor KPI rows, N6EVT1 limited runs), the
E8 report (scripts/n6_e8_report.py) verbatim as observed output, the E8 measures beside the
N6BASE1 baseline groups (build/n6/baseline.json), open disagreements with notes and blank
verdict lines. N6 code decides nothing here: no verdict and no better/worse call of its own.
A set whose bytes do not match SHA256SUMS, a baseline whose .sha256 does not match, a missing
KPI database or a deny/secret hit (jarvis/dora_screen.py) refuses and writes nothing. The KPI
database is copied into a private temp dir and only the copy is opened (linked sidecars refuse);
``data/`` and ``jarvis.db`` are
never opened. The packet holds no absolute path and no wall-clock value: same input, same
bytes. It is written only under ``<root>/build/reports/``, never under ``dev/n6/acceptance/``.
No network, no model call. Exit: 0 written, 2 refused.

N6ROWG21 (matrix row G21): the M6 three scenarios (dev/n6/acceptance/m6/scenarios.json) are
pinned here too (in-file sha256 and M6_PINNED_SHA must both match); each scenario shows its
expectation and the raw KPI cells of rows whose slice_id is the scenario id, or unknown. A bad
cell reads unknown; no scenario gets a verdict. scripts/n6_m6_run.py is not imported.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sqlite3
import stat
import sys
import tempfile
import unicodedata
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import cast

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))  # CLI: make ``jarvis`` importable
sys.path.insert(0, str(Path(__file__).resolve().parent))  # and the sibling E8 report
import n6_e8_report as e8  # noqa: E402
from jarvis.dora_screen import Deny, load_deny, screen  # noqa: E402
from jarvis.n6_kpi import (  # noqa: E402
    ORIGINS, SLICE_END_FIELDS, SOURCES, KpiRow, LimitedEvent, SliceEnd, limited_events, rows as read_rows,
    slice_ends)

MISSING = "missing"
# Same value as scripts/n6_m6_run.PINNED_SHA (N6M6SCEN1); a scenario edit with a recomputed
# in-file sha256 is still refused here.
M6_PINNED_SHA = "a9531bcaaa23fcc04ee5c0c1e28b3e9dcc904ac560d5f427d32dd606ca1afc2a"
M6_CELLS = ("passed", "post_accept_defects", "security_incidents")
_INT64 = 2**63  # SQLite INTEGER range; anything outside it is not a stored KPI value
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
OUT_NAME = "n6_judge_packet.md"  # not N6JUDGEPACK1.md: that is the lane report
FORBIDDEN = (("dev", "n6", "acceptance"), ("build", "conveyor"))
# E8 measure -> N6BASE1 baseline key (scripts/n6_baseline.py, commit 80dd0013).
BASE_KEYS = {
    "pass_rate": "pass_rate",
    "post_accept_defects": "post_accept_failures",
    "salih_interventions": "interventions",
    "quota_tokens_per_accepted": "quota_per_accepted",
    "finish_seconds": "finish_seconds_median",
}
DEFINITION_NOTE = ("E8 columns are totals over the paired set slices (pass rate and quota per"
                   " accepted are ratios); N6BASE1 columns are per class/writer group (sum of"
                   " failures, mean quota, median finish). They are shown side by side and not"
                   " compared by code.")
VERDICT_LINES = (
    "JUDGE orchestrator: ____  notes: ____",
    "JUDGE second provider (ChatGPT or Codex): ____  notes: ____",
    "ROLLBACK DRILL passed (yes/no, by whom): ____",
    "SALIH: ____  signed: ____",
)


class PackError(ValueError):
    """A refused input or path: nothing is written."""


def _parts(path: Path) -> tuple[str, ...]:
    """Resolved casefolded parts; a ':' after the drive (an NTFS alternate data stream such as
    jarvis.db:kpi, raw or resolved) is refused."""
    for each in (path, path.absolute()):
        if ":" in str(each)[len(each.drive):]:
            raise PackError(f"refused: {path.name} names an alternate data stream (':' after the drive)")
    resolved = path.resolve()
    if ":" in str(resolved)[len(resolved.drive):]:
        raise PackError(f"refused: {path.name} names an alternate data stream (':' after the drive)")
    return tuple(p.casefold() for p in resolved.parts)


def _v(value: object) -> str:
    """An input value as a markdown code span (no emphasis, image or entity renders inside it)."""
    text = str(value)
    if "`" in text:  # would close the span early
        raise PackError("refused: a backtick inside an input value")
    return f"`{text}`"


def _under(path: Path, folder: Path) -> bool:
    inner, outer = _parts(path), _parts(folder)
    return inner[:len(outer)] == outer


def _not_operator(path: Path, root: Path) -> Path:
    """Resolved (symlinks followed); any data/ or .jarvis/ folder, jarvis.db or hardlink refused."""
    parts = _parts(path)  # first: refuses an alternate data stream before resolving
    resolved = path.resolve()
    if ("jarvis.db" in (path.name.casefold(), parts[-1]) or _under(path, root / "data")
            or {"data", ".jarvis"} & set(parts[:-1])
            or (resolved.is_file() and resolved.stat().st_nlink > 1)):
        raise PackError(f"refused: {path.name} is operator data, never opened")
    return resolved


def _guard(out: Path, root: Path) -> Path:
    """Only under <root>/build/reports/, never under dev/n6/acceptance or build/conveyor."""
    parts = _parts(out)
    if {"data", ".jarvis"} & set(parts[:-1]):
        raise PackError("refused: output is under operator data")
    for bad in FORBIDDEN:
        if any(parts[i:i + len(bad)] == bad for i in range(len(parts))):
            raise PackError(f"refused: output is under {'/'.join(bad)}/")
    # The reports folder is built from the resolved root without following build/ or
    # build/reports: a link or junction there resolves elsewhere and is refused.
    reports = tuple(p.casefold() for p in (root.resolve() / "build" / "reports").parts)
    if parts[:len(reports)] != reports or parts == reports:
        raise PackError("refused: the packet is written only under build/reports/")
    return out.resolve()


def _plain_sidecar(path: Path, root: Path) -> bool:
    """True for a plain sidecar file, False when absent; a link, junction or non-file is refused."""
    _not_operator(path, root)
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    reparse = getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    if reparse or not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
        raise PackError(f"refused: {path.name} is a link or not a plain file, never opened")
    return True


INT_CELLS = ("passed", "post_accept_defects", "salih_interventions", "quota_tokens", "security_incidents")
Bad = dict[tuple[str, str], frozenset[str]]


def _bad_cells(connection: sqlite3.Connection) -> Bad:
    """(slice_id, source) -> numeric cells as stored that n6_kpi.rows would coerce (0.9 -> 0,
    '5' -> 5, passed 2 -> True): they read unknown. A non-finite one refuses (int(inf) overflows)."""
    if connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'table'"
                          " AND name = 'n6_kpi_row'").fetchone() is None:
        return {}
    fields = (*INT_CELLS, "finish_seconds")
    bad: dict[tuple[str, str], set[str]] = {}
    query = "SELECT slice_id, source, " + ", ".join(f"typeof({f}), {f}" for f in fields) + " FROM n6_kpi_row"
    for sid, src, *cells in connection.execute(query):
        for field, kind, value in zip(fields, cells[::2], cells[1::2]):
            if kind == "real" and not math.isfinite(value):
                raise PackError("refused: the KPI database holds a non-finite number")
            if field == "finish_seconds":
                ok = kind in ("integer", "real")
            else:
                ok = kind == "integer" and (field != "passed" or value in (0, 1))
            if not ok:
                bad.setdefault((str(sid), str(src)), set()).add(field)  # str() as n6_kpi.rows keys it
    return {key: frozenset(cells) for key, cells in bad.items()}


def _kpi(db: Path, root: Path) -> tuple[tuple[KpiRow, ...], tuple[LimitedEvent, ...], tuple[SliceEnd, ...], Bad]:
    """Rows, limited events, slice end rows and unknown cells from a private copy of ``db``: sqlite
    never opens beside the source (a WAL open would create or write -shm/-wal there, through any
    planted link)."""
    source = _not_operator(db, root)
    if not source.is_file():
        raise PackError(f"refused: no KPI database {db.name}")
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "kpi.db"
        copy.write_bytes(source.read_bytes())
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = source.with_name(source.name + suffix)
            if not _plain_sidecar(sidecar, root):
                continue
            # A non-empty rollback journal is never replayed: its super-journal record names a
            # file that sqlite's recovery of the copy opens and can delete (pager_delsuper).
            if suffix == "-journal" and sidecar.stat().st_size > 0:
                raise PackError(f"refused: {sidecar.name} is a non-empty rollback journal,"
                                " never replayed (its recovery can delete a file it names)")
            # -wal carries rows; -shm is an index sqlite rebuilds; an empty -journal is no journal.
            if suffix == "-wal":
                Path(tmp, "kpi.db" + suffix).write_bytes(sidecar.read_bytes())
        try:
            with closing(sqlite3.connect(copy)) as connection:
                bad = _bad_cells(connection)
                ends = slice_ends(connection)
            return read_rows(copy), limited_events(copy), ends, bad
        except PackError:
            raise
        # KpiError is a ValueError; int(None) of a NULL count is a TypeError
        except (sqlite3.Error, ValueError, TypeError, OverflowError):
            # a reader error can quote a raw stored value (undecodable or invalid text)
            raise PackError("refused: the KPI database cannot be read") from None


def _baseline(path: Path, root: Path) -> tuple[dict[str, dict[str, object]] | None, str]:
    """(groups, sha256) of a verified baseline.json; (None, MISSING) when it is absent."""
    source = _not_operator(path, root)
    if not source.is_file():
        return None, MISSING
    sums = _not_operator(source.with_name(source.name + ".sha256"), root)
    data = source.read_bytes()
    try:
        pinned = sums.read_text(encoding="ascii").split()
    except (OSError, UnicodeDecodeError) as error:
        raise PackError(f"refused: cannot read {sums.name}: {error}") from error
    actual = hashlib.sha256(data).hexdigest()
    if pinned != [actual, source.name]:
        raise PackError(f"refused: baseline hash mismatch, {sums.name} does not pin {actual}")
    try:
        doc: object = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as error:  # deep nesting recurses
        raise PackError(f"refused: malformed baseline: {error}") from error
    groups = cast(dict[str, object], doc).get("groups") if isinstance(doc, dict) else None
    if not isinstance(groups, dict) or not all(
            isinstance(g, dict) for g in cast(dict[str, object], groups).values()):
        raise PackError("refused: malformed baseline: groups must be an object of objects")
    return cast(dict[str, dict[str, object]], groups), actual


def _num(value: object) -> str:
    if value is None or value == MISSING:
        return MISSING
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PackError(f"refused: malformed baseline value {value!r}")
    try:
        finite = math.isfinite(value)
    except OverflowError as error:  # an int past float range, e.g. 10**400
        raise PackError(f"refused: baseline value out of range: {error}") from error
    if finite:
        return f"{value:.4g}"
    if value == math.inf:  # E8's own "no accepted slice" quota
        return "inf"
    raise PackError(f"refused: non-finite value {value!r}")


def _row(row: KpiRow | None, unknown: frozenset[str] = frozenset()) -> str:
    """One KPI row; a cell in ``unknown`` (not stored as its type) reads unknown, never coerced."""
    if row is None:
        return MISSING
    cells = {"passed": "yes" if row.passed else "no", "post_accept_defects": row.post_accept_defects,
             "salih_interventions": row.salih_interventions, "quota_tokens": row.quota_tokens,
             "finish_seconds": f"{row.finish_seconds:.4g}", "security_incidents": row.security_incidents}
    return " ".join(f"{f}={'unknown' if f in unknown else v}" for f, v in cells.items()) + f" origin={_v(row.origin)}"


def _unsafe(text: str) -> bool:
    """< >, a control/format character (Cc/Cf/Cs/Co/Cn) or Zl/Zp: can forge, render or hide text."""
    return any(ch in "<>" or unicodedata.category(ch)[0] == "C" or unicodedata.category(ch) in ("Zl", "Zp")
               for ch in text)


def _exact(field: str, value: float) -> str:
    if field in ("started_at", "ended_at"):
        try:  # whole seconds: sub-second precision is dropped, start/end/duration exact to 1 s
            return (EPOCH + timedelta(seconds=int(value))).strftime("%Y-%m-%dT%H:%M:%SZ")
        except OverflowError:  # past year 9999
            pass
    return str(int(value))


def _end(end: SliceEnd, deny: Deny | None = None) -> str:
    """One n6_slice_end row; a NULL field or an 'eksik' verdict reads 'unknown', never 0.

    One bad row never refuses the packet: text that would break the code span or the line check
    reads 'unknown'; an exact number the deny screen flags (a phone/id-shaped digit run) reads
    'withheld'. A deny/secret hit in text still refuses the packet (whole-packet screen)."""
    cells = []
    for field in SLICE_END_FIELDS:
        value = getattr(end, field)
        if (value is None or (isinstance(value, float) and not math.isfinite(value))
                or (field == "verdict" and str(value).strip().casefold() == "eksik")):
            cells.append(f"{field}=unknown")
        elif isinstance(value, str):
            cells.append(f"{field}=unknown" if "`" in value or _unsafe(value) else f"{field}={_v(value)}")
        else:
            cell = f"{field}={_v(_exact(field, value))}"
            cells.append(cell if screen(cell, deny)[0] else f"{field}=withheld")
    slice_id = str(end.slice_id)
    return (f"SLICE {'unknown' if '`' in slice_id or _unsafe(slice_id) else _v(slice_id)} "
            + " ".join(cells))


def _m6_sha(doc: dict[str, object]) -> str:
    """Canonical JSON sha256 without the sha256 key, as scripts/n6_m6_run.canonical_sha."""
    body = {k: v for k, v in doc.items() if k != "sha256"}
    text = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _no_constant(name: str) -> object:
    raise ValueError(f"{name} is not JSON")


def load_m6(path: Path, root: Path) -> list[dict[str, str]]:
    """The pinned M6 scenarios; PackError on a missing/unreadable/non-JSON file or any edit."""
    resolved = _not_operator(path, root)
    try:
        doc: object = json.loads(resolved.read_bytes().decode("utf-8"), parse_constant=_no_constant)
    except (OSError, ValueError, RecursionError) as error:  # UnicodeDecodeError is a ValueError
        raise PackError(f"refused: M6 scenarios unreadable or not JSON ({type(error).__name__})") from error
    if type(doc) is not dict or type(cast(dict[str, object], doc).get("sha256")) is not str:
        raise PackError("refused: M6 scenarios carry no sha256")
    pinned = cast(dict[str, object], doc)
    if not pinned["sha256"] == _m6_sha(pinned) == M6_PINNED_SHA:
        raise PackError("refused: M6 scenarios sha256 does not match the pinned hash")
    return cast(list[dict[str, str]], pinned["scenarios"])  # shape fixed by the pin


def _m6_cell(field: str, value: object) -> str:
    """An exact stored value or 'unknown': never a guess, never PASS."""
    if field == "passed":
        return f"passed={'yes' if value else 'no'}" if type(value) is bool else "passed=unknown"
    if field == "origin":
        return f"origin={value}" if type(value) is str and value in ORIGINS else "origin=unknown"
    if type(value) is int and -_INT64 <= value < _INT64:
        return f"{field}={value}"
    return f"{field}=unknown"


def _m6(scenarios: list[dict[str, str]], by: dict[tuple[str, str], KpiRow], bad: Bad) -> list[str]:
    lines = ["", f"## M6 scenarios (pinned sha256 {M6_PINNED_SHA}; observed cells only, no verdict)",
             "KPI rows match by slice_id = scenario id; a scenario with no row reads unknown."]
    for s in scenarios:
        sid = s["id"]
        lines.append(f"SCENARIO {_v(sid)} title={_v(s['title'])} expect={_v(s['expect'])}")
        found = [(src, by[(sid, src)]) for src in SOURCES if (sid, src) in by]
        lines += [f"  {src}: " + " ".join(
            _m6_cell(f, None if f in bad.get((sid, src), ()) else getattr(row, f)) for f in (*M6_CELLS, "origin"))
                  for src, row in found] or ["  observed: unknown (no KPI row)"]
    return lines


def build(acceptance_set: Path, kpi_db: Path, baseline: Path, root: Path,
          scenarios: Path | None = None) -> str:
    """The packet text; raises PackError (nothing written) on any refused input."""
    set_path = _not_operator(acceptance_set, root)
    _not_operator(set_path.parent / e8.SUMS_NAME, root)  # load_set reads it too
    try:
        pinned, slice_ids = e8.load_set(set_path)
    except e8.SetError as error:
        raise PackError(f"refused: acceptance set: {error}") from error
    m6 = load_m6(scenarios or root / "dev" / "n6" / "acceptance" / "m6" / "scenarios.json", root)
    rows, limited, ends, bad = _kpi(kpi_db, root)
    groups, base_sha = _baseline(baseline, root)
    # E8 refuses a duplicate, but the bad-row filter below could hide one from it
    if len({(r.slice_id, r.source) for r in rows}) != len(rows):
        raise PackError("refused: the KPI database holds a duplicate row")
    # fail closed: a row with an unknown cell never feeds the E8 report or the measures table
    code, e8_text = e8.report(tuple(r for r in rows if (r.slice_id, r.source) not in bad), set_path, limited)
    if code == 2:
        raise PackError(f"refused: the E8 report refused: {e8_text.splitlines()[0]}")
    by = {(r.slice_id, r.source): r for r in rows}
    runs: dict[str, list[LimitedEvent]] = {}
    for event in limited:
        runs.setdefault(event.slice_id, []).append(event)
    notes = [f"KPI row {_v(sid)}/{_v(src)}: {', '.join(sorted(cells))} not stored as a number of its type;"
             " read unknown and left out of the E8 report and the measures table" for (sid, src), cells in bad.items()]
    lines = ["# N6 Phase 3 judge packet", "",
             "Laid out for judges outside N6. N6 code decides nothing in this packet: it shows"
             " inputs and observed outputs only, and every verdict line below is blank.", "",
             "## Acceptance set", f"FILE: {e8.SET_NAME}",
             f"PINNED SHA256: {pinned} (verified against {e8.SUMS_NAME})",
             "LIMITS: " + " ".join(f"{k}={v}" for k, v in e8.LIMITS.items()),
             f"CASES: {len(slice_ids)}", f"KPI DATABASE: {_v(kpi_db.name)} (read-only copy)",
             f"BASELINE: {_v(baseline.name)} sha256 {base_sha}", "",
             "## Per-case inputs and observed verdicts"]
    if not slice_ids:
        lines.append("none: the pinned set lists no slice")
    for slice_id in slice_ids:
        n6_row = by.get((slice_id, "n6"))
        n6_bad = bad.get((slice_id, "n6"), frozenset())
        lines += [f"CASE {_v(slice_id)}", f"  n6: {_row(n6_row, n6_bad)}",
                  f"  conveyor: {_row(by.get((slice_id, 'conveyor')), bad.get((slice_id, 'conveyor'), frozenset()))}",
                  "  n6 limited runs: " + ("; ".join(
                      f"{_v(e.run_id)} verdict={_v(e.verdict)} receipt={_v(e.receipt_id)}"
                      for e in runs.get(slice_id, [])) or "none")]
        for event in runs.get(slice_id, []):
            if n6_row is not None and "passed" not in n6_bad and (event.verdict == "PASS") != n6_row.passed:
                notes.append(f"{_v(slice_id)}: limited run {_v(event.run_id)} verdict {_v(event.verdict)} but"
                             f" the n6 KPI row says passed={'yes' if n6_row.passed else 'no'}")
    # An absent and an empty n6_slice_end table both read () from n6_kpi.slice_ends: "veri yok".
    deny = load_deny()  # once, not per cell
    lines += ["", "## Per-slice end rows (n6_slice_end)"] + ([_end(e, deny) for e in ends] or ["veri yok"])
    lines += _m6(m6, by, bad)
    lines += ["", "## E8 report (output of scripts/n6_e8_report.py, verbatim)",
              f"E8 EXIT CODE: {code} (0 ADVANCE, 1 DO-NOT-ADVANCE, as that report computes it)", ""]
    lines += [f"    {line}" for line in e8_text.splitlines()]
    lines += _table(slice_ids, {k: r for k, r in by.items() if k not in bad}, groups, notes)
    reasons = [line[len("REASON: "):] for line in e8_text.splitlines() if line.startswith("REASON: ")]
    disagreements = ([f"E8 reason: {_v(r)}" for r in reasons] + notes + [DEFINITION_NOTE])
    lines += ["", "## Open disagreements (for the judges; none is resolved by code)"]
    lines += [f"{i}. {d}" for i, d in enumerate(disagreements, 1)]
    lines += ["", "## Verdicts (blank: filled by the judges and Salih, never by N6)"]
    lines += [f"- {v}" for v in VERDICT_LINES]
    # A line break inside a data value (run id, verdict, group name) could forge a verdict line,
    # inline HTML (<br>) could render one, and a bidi/zero-width/format character can reorder or
    # hide text; no constant text here holds < >, a control (Cc/Cf/Cs/Co/Cn) or Zl/Zp.
    if any(_unsafe(line) for line in lines):
        raise PackError("refused: a line break, control or format character, or < > inside an input value")
    text = "\n".join(lines) + "\n"
    ok, label = screen(text)
    if not ok:
        raise PackError(f"refused: the packet failed the deny/secret screen ({label})")
    return text


def _table(slice_ids: tuple[str, ...], by: dict[tuple[str, str], KpiRow],
           groups: dict[str, dict[str, object]] | None, notes: list[str]) -> list[str]:
    """E8 measures over the paired set beside each N6BASE1 group; appends its notes."""
    paired = [s for s in slice_ids if (s, "n6") in by and (s, "conveyor") in by]
    sides = {src: e8._measures([by[(s, src)] for s in paired]) if paired else None  # pyright: ignore[reportPrivateUsage]
             for src in ("n6", "conveyor")}
    names = sorted(groups or {})
    if groups is None:
        notes.append("baseline.json is absent: every N6BASE1 column reads missing")
        names = ["N6BASE1"]
    if not paired:
        notes.append("no paired set slice: the n6 and conveyor columns read missing")
    # One labeled line per measure, not a grid: a row of bare numbers joined by " | " reads as a
    # phone number to the deny screen, and a column label between values keeps that from happening.
    columns = ["n6 (set)", "conveyor (set)", *(names if groups is None else [_v(n) for n in names])]
    lines = ["", "## E8 measures vs N6BASE1 (shown side by side, not compared by code)", "",
             "COLUMNS: " + "; ".join(columns)]
    for measure, key in BASE_KEYS.items():
        cells = [_num(None if side is None else side[measure]) for side in sides.values()]
        for name in names:
            value = _num(None if groups is None else groups[name].get(key))
            if value == MISSING and groups is not None:
                notes.append(f"N6BASE1 {_v(name)} {key} is missing")
            cells.append(value)
        lines.append(f"- {measure}: " + "; ".join(f"{c}={v}" for c, v in zip(columns, cells)))
    for extra in ("n", "small_sample"):
        cells = [str(len(paired)) if extra == "n" else "-"] * 2
        for name in names:
            value = None if groups is None else groups[name].get(extra)
            cells.append(MISSING if value is None else _v(value))
            if extra == "small_sample" and value is True:
                notes.append(f"N6BASE1 {_v(name)} is a small sample (n under 10)")
        lines.append(f"- {extra}: " + "; ".join(f"{c}={v}" for c, v in zip(columns, cells)))
    return lines


def write(text: str, out: Path, root: Path) -> str:
    """Write the packet only under build/reports/; returns its sha256."""
    target = _guard(out, root)
    data = text.encode("utf-8")
    target.parent.mkdir(parents=True, exist_ok=True)
    # A fresh exclusive (O_EXCL) temp name, then replace the name: no planted link at a fixed
    # name is followed, and a hardlinked old packet's other name is never written.
    fd, name = tempfile.mkstemp(prefix=target.name + ".", suffix=".part", dir=target.parent)
    part = Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(part, target)
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    return hashlib.sha256(data).hexdigest()


def _say(text: str) -> None:
    """Print ASCII only (non-ASCII as backslash escapes): a narrow stdout encoding cannot raise."""
    print(text.encode("ascii", "backslashreplace").decode("ascii"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="N6 Phase 3 judge packet (decides nothing)")
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--set", dest="acceptance_set", type=Path)
    parser.add_argument("--kpi", type=Path)
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--scenarios", type=Path)
    args = parser.parse_args(argv)
    root = cast(Path, args.root).resolve()
    acceptance_set = cast(Path | None, args.acceptance_set) or root / "dev" / "n6" / "acceptance" / e8.SET_NAME
    kpi = cast(Path | None, args.kpi) or root / "build" / "n6" / "kpi.db"
    baseline = cast(Path | None, args.baseline) or root / "build" / "n6" / "baseline.json"
    out = cast(Path | None, args.out) or root / "build" / "reports" / OUT_NAME
    try:
        _guard(out, root)  # refuse a bad target before reading anything
        digest = write(build(acceptance_set, kpi, baseline, root, cast(Path | None, args.scenarios)), out, root)
    except (PackError, ValueError, OSError, sqlite3.Error, RecursionError) as error:  # KpiError is a ValueError
        _say(f"REFUSED: {error}")
        return 2
    _say(f"WROTE {out.name} sha256 {digest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
