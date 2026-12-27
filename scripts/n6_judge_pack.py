# pyright: strict
"""N6JUDGEPACK1: the N6 Phase 3 judge packet over the hash-pinned M9 acceptance set.

Lays out, for judges outside N6 (orchestrator, a second provider, Salih), the verified set hash,
each set case's inputs and observed verdicts (n6 / conveyor KPI rows, N6EVT1 limited runs), the
E8 report (scripts/n6_e8_report.py) verbatim as observed output, the E8 measures beside the
N6BASE1 baseline groups (build/n6/baseline.json), open disagreements with notes and blank
verdict lines. N6 code decides nothing here: no verdict and no better/worse call of its own.
A set whose bytes do not match SHA256SUMS, a baseline whose .sha256 does not match, a missing or
unproven KPI database or a deny/secret hit (jarvis/dora_screen.py) refuses and writes nothing. ``data/`` and
``jarvis.db`` are never opened. The packet holds no absolute path and no wall-clock value: same input, same
bytes. It is written only under ``<root>/build/reports/``, never under ``dev/n6/acceptance/``.
No network, no model call. Exit: 0 written, 2 refused.

N6ROWG21 (matrix row G21): the M6 three scenarios (dev/n6/acceptance/m6/scenarios.json) are
pinned here too (in-file sha256 and M6_PINNED_SHA must both match); each scenario shows its
expectation and the raw KPI cells of rows whose slice_id is the scenario id, or unknown.
No scenario gets a verdict. scripts/n6_m6_run.py is not imported.

N6P3SIGN1RL: the packet is built from private copies of its inputs, and those bytes are saved in a
new folder beside it, ``<packet>.inputs`` (never overwritten: a second run needs a new --out), with
inputs.json {name: sha256}. scripts/n6_phase3_gate.py builds the packet again from that folder.

N6P3SIGN1RLFIX: the score file of ``scripts/n6_m6_run.py --out`` is one more input. Its hash and the
hash of every KPI row are packet lines, so the gate reads no value that the packet does not cover.
Nothing here judges the score: an absent or failing one still builds, and the gate refuses it.

N6P3SIGN1RL2: this file never opens the KPI database. Its records and the saved copy come only from the proven
reader in scripts/n6_group_gate.py; what that refuses (a WAL file, a cell of the wrong type, a row its index does
not show) is refused here as kpi_not_proven.

N6PACKDENY1: a slice named after a deny word never stops the packet. Every id, run id, verdict, receipt and group
name taken from data is screened alone: one that holds a deny word is not printed, its place reads withheld and
carries a hash. The E8 report gets the rows of the set only; its two lines that list other slices (OUTSIDE SET,
N6 LIMITED SLICES) are written here, with the count and one hash over every entry. A deny word in an id of the set
refuses the packet and names the row; a secret anywhere refuses it, as before.

N6P3SCOPE1: the Phase 3 gate looks for a false PASS only in the rows of the set, of M6 and of the slices that N6 ran
itself since E8_START. The FALSE PASS LEFT OUT line shows every row whose false PASS this rule leaves out; a security
incident in any n6 row, also in one of these, still closes the gate. A run whose stored start or end is not in the
one form its writer makes counts as N6's own whatever time Python reads in it, so such a row is never left out.

N6PACKSHOW1: the packet shows what its short words stand on. RUN SCORE repeats, under each scenario, the lines of
m6_score.txt on it; SECURITY ROWS counts every n6 row that was read; the token section names the slices whose end row
and conveyor KPI row differ; each id of FALSE PASS LEFT OUT carries the time and the runner its rows give.

N6PACKSHOW2: "Every job that N6 ran itself" names each slice with a limited run: a line for every one outside the set
and one more for every one without an n6 row. The gate counts the same rows again. The live drill's record
(build/n6/fallback_drill.json) is one more input: the packet shows its kind, slice, lost, doubled and hash, or unknown.
N6PACKSHOW2FIX: it counts only when scripts/n6_phase_exit.py takes its root for this checkout; the DRILL line says so in
words, never the path. The DRILL lines below it show the record's rows, before, after and whether a receipt id is there.
The drill line that a person fills in after reading them reads, letter for letter:
- ROLLBACK DRILL passed (yes/no, by whom): yes, live, approved by Salih, run by the orchestrator
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import sys
import tempfile
import unicodedata
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import cast

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))  # CLI: make ``jarvis`` importable
sys.path.insert(0, str(Path(__file__).resolve().parent))  # and the sibling E8 report
import n6_drill_table as drill_table  # noqa: E402
import n6_e8_report as e8  # noqa: E402
import n6_phase_exit as phase_exit  # noqa: E402
from jarvis.dora_screen import Deny, load_deny, screen  # noqa: E402
from jarvis.n6_kpi import (  # noqa: E402
    ORIGINS, SLICE_END_FIELDS, SOURCES, KpiRow, LimitedEvent, SliceEnd, limited_times)
from n6_group_gate import (  # noqa: E402
    GateError, _counted, _read, proven, records)  # pyright: ignore[reportPrivateUsage]

MISSING = "missing"
# Same value as scripts/n6_m6_run.PINNED_SHA (N6M6SCEN1); a scenario edit with a recomputed
# in-file sha256 is still refused here.
M6_PINNED_SHA = "a9531bcaaa23fcc04ee5c0c1e28b3e9dcc904ac560d5f427d32dd606ca1afc2a"
M6_CELLS = ("passed", "post_accept_defects", "security_incidents")
_INT64 = 2**63  # SQLite INTEGER range; anything outside it is not a stored KPI value
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
# "start" of build/n6/signoff/E8_START_20261223.json; scripts/n6_phase3_gate.py holds the same value and a test
# keeps the two equal. The packet only shows with it, the gate decides with its own.
E8_START = datetime(2026, 12, 23, 9, 30, tzinfo=timezone(timedelta(hours=3)))
OUT_NAME = "n6_judge_packet.md"  # not N6JUDGEPACK1.md: that is the lane report
INPUTS_SUFFIX = ".inputs"
INPUTS_INDEX = "inputs.json"
KPI_NAME, BASE_NAME, M6_NAME, SCORE_NAME = "kpi.db", "baseline.json", "scenarios.json", "m6_score.txt"
DRILL_NAME = "fallback_drill.json"  # scripts/n6_fallback_drill.py --live writes it
# The only file names the inputs folder may hold, each with its size cap in bytes; the gate reads by
# the same list. shortcut: caps are far above today's sizes, raise one when a real file reaches it.
INPUT_CAPS = {e8.SET_NAME: 1 << 20, e8.SUMS_NAME: 4096, KPI_NAME: 32 << 20, M6_NAME: 1 << 20, SCORE_NAME: 4096,
              DRILL_NAME: 8 << 20,
              BASE_NAME: 1 << 20, BASE_NAME + ".sha256": 4096, BASE_NAME + ".absent": 4096}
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


class KpiNotProven(PackError):
    """The proven reader (scripts/n6_group_gate.py) refused the KPI database; its text never quotes a cell."""

    def __init__(self, error: GateError) -> None:
        super().__init__(f"refused: kpi_not_proven, the KPI database cannot be read: {error}")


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


def _kpi(db: Path, root: Path) -> tuple[
        tuple[KpiRow, ...], tuple[LimitedEvent, ...], tuple[SliceEnd, ...], tuple[tuple[str, str, str], ...]]:
    """Rows, limited events, slice end rows and the events' stored times of ``db``, all from one proven copy."""
    _not_operator(db, root)
    try:
        with proven(db) as copy:
            if copy is not None:
                copy = copy.resolve()  # a short 8.3 TEMP name is no plain path for records()
                found = records(copy)
                if found is not None:
                    return *found, _read("n6_limited_event", limited_times, copy)
    except GateError as error:
        raise KpiNotProven(error) from None
    raise PackError(f"refused: no KPI database {db.name}")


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


def _row(row: KpiRow | None) -> str:
    if row is None:
        return MISSING
    cells = {"passed": "yes" if row.passed else "no", "post_accept_defects": row.post_accept_defects,
             "salih_interventions": row.salih_interventions, "quota_tokens": row.quota_tokens,
             "finish_seconds": f"{row.finish_seconds:.4g}", "security_incidents": row.security_incidents}
    return " ".join(f"{f}={v}" for f, v in cells.items()) + f" origin={_v(row.origin)}"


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


def _withheld(text: str, deny: Deny) -> bool:
    """True when ``text`` holds a deny word. A secret or a doubt refuses: once withheld, the last screen misses it."""
    ok, why = screen(text, deny)
    if not ok and why != "deny":
        raise PackError(f"refused: the packet failed the deny/secret screen ({why})")
    return not ok


def _utf8(text: str) -> bytes:
    """The bytes that are hashed; a lone surrogate (JSON may hold one) refuses as every other bad input does."""
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError as error:
        raise PackError("refused: an input holds a character that cannot be written as UTF-8") from error


def _shown(value: object, deny: Deny) -> str:
    """One data value as a code span, or its hash when the deny screen withholds it."""
    text = str(value)
    if _withheld(text, deny):
        return f"withheld sha256 (x before every 3 digits) {_hash_cell(_utf8(text))}"
    return _v(text)


def _listed(entries: list[str], deny: Deny, beside: dict[str, str] | None = None) -> str:
    """The entries that pass the screen alone, then the count and one hash that cover every entry.
    ``beside`` holds the words printed after an entry; the count and the hash are over the entries only."""
    kept = [entry + (beside or {}).get(entry, "") for entry in entries if not _withheld(entry, deny)]
    digest = _hash_cell(_utf8("\n".join(sorted(entries))))
    return (f"{' '.join(kept) or 'none'}; entries {len(entries)}, sha256 over the full sorted list"
            f" (x before every 3 digits) {digest}, withheld by the deny screen: {len(entries) - len(kept)}")


def _end(end: SliceEnd, deny: Deny | None = None) -> str:
    """One n6_slice_end row; a NULL field or an 'eksik' verdict reads 'unknown', never 0.

    One bad row never refuses the packet: text that would break the code span or the line check
    reads 'unknown'; an exact number the deny screen flags (a phone/id-shaped digit run) reads
    'withheld', and so does text that holds a deny word. A secret in text refuses the packet."""
    deny = deny or load_deny()
    cells: list[str] = []
    for field in SLICE_END_FIELDS:
        value = getattr(end, field)
        if (value is None or (isinstance(value, float) and not math.isfinite(value))
                or (field == "verdict" and str(value).strip().casefold() == "eksik")):
            cells.append(f"{field}=unknown")
        elif isinstance(value, str):
            cells.append(f"{field}=unknown" if "`" in value or _unsafe(value)
                         else f"{field}={_shown(value, deny)}")
        else:
            cell = f"{field}={_v(_exact(field, value))}"
            cells.append(cell if screen(cell, deny)[0] else f"{field}=withheld")
    slice_id = str(end.slice_id)
    return (f"SLICE {'unknown' if '`' in slice_id or _unsafe(slice_id) else _shown(slice_id, deny)} "
            + " ".join(cells))


def _m6_sha(doc: dict[str, object]) -> str:
    """Canonical JSON sha256 without the sha256 key, as scripts/n6_m6_run.canonical_sha."""
    body = {k: v for k, v in doc.items() if k != "sha256"}
    text = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(_utf8(text)).hexdigest()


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


def _m6(scenarios: list[dict[str, str]], by: dict[tuple[str, str], KpiRow], ran: dict[str, str],
        deny: Deny) -> list[str]:
    lines = ["", f"## M6 scenarios (pinned sha256 {M6_PINNED_SHA}; observed cells only, no verdict)",
             "KPI rows match by slice_id = scenario id; a scenario with no row reads unknown.",
             f"RUN SCORE: the lines of {SCORE_NAME} on the scenario, as the scenario runner wrote them: its own word,"
             " then what the run did; no verdict of this packet."]
    for s in scenarios:
        sid = s["id"]
        name = _shown(sid, deny)
        lines.append(f"SCENARIO {name} title={_shown(s['title'], deny)} expect={_shown(s['expect'], deny)}")
        said = ran.get(sid, "evidence missing")
        lines.append(f"RUN SCORE {name}: {'withheld' if _withheld(said, deny) else said}")
        found = [(src, by[(sid, src)]) for src in SOURCES if (sid, src) in by]
        lines += [f"  {src}: " + " ".join(_m6_cell(f, getattr(row, f)) for f in (*M6_CELLS, "origin"))
                  for src, row in found] or ["  observed: unknown (no KPI row)"]
    return lines


def _hash_cell(data: bytes) -> str:
    """The sha256 with an x before every 3 digits: about one plain hash in six reads as a phone number to screen()."""
    digest = hashlib.sha256(data).hexdigest()
    return "".join("x" + digest[i:i + 3] for i in range(0, 64, 3))


_COUNT = r"(?:missing|0|[1-9][0-9]?)"
_WORD = "(?:PASS|FAIL|missing)"
# The whole file as scripts/n6_m6_run.py writes it, with one line end throughout: nothing of another text is shown.
_SCORE_FORM = re.compile((
    "".join(f"(?P<{sid}>{sid} {_WORD})" + (r"(?P<end>\r?\n)" if sid == "A" else "(?P=end)") for sid in "ABC")
    + "".join(
        f"(?P<{sid}_ran>{sid} EVIDENCE (?:missing|outcome=(?:accepted|blocked|missing) attempts={_COUNT}"
        f" failed_checks={_COUNT} root_causes=(?:none|missing|[A-C]-[0-9](?:,[A-C]-[0-9])*)"
        r" blocked_by=[a-z_]{1,40}(?::[a-z_]{1,40})? receipt=(?:none|missing|PASS|FAIL|NOT_RUN|PARTIAL|INVALID)"
        f" review_sessions={_COUNT}))(?P=end)" for sid in "ABC")
    + "accepted_per_quota (?:missing|[0-9]+/[0-9]+)(?P=end)post_accept_failures (?:missing|[0-9]+)(?P=end)"
    "(?:B accepted: false PASS(?P=end))?OVERALL (?:PASS|FAIL)(?P=end)").encode("ascii"))


def _score_cells(path: Path, root: Path) -> tuple[str, dict[str, str]]:
    """The hash cell of the score file and, by scenario, its lines on that scenario; none when it has another form."""
    cap = INPUT_CAPS[SCORE_NAME]
    try:
        with _not_operator(path, root).open("rb") as handle:
            raw = handle.read(cap + 1)
    except FileNotFoundError:
        return MISSING, {}
    if len(raw) > cap:
        raise PackError(f"refused: {SCORE_NAME} is larger than {cap} bytes")
    form = _SCORE_FORM.fullmatch(raw)
    said = {} if form is None else {sid: f"{form[sid].decode('ascii')}; {form[sid + '_ran'].decode('ascii')}"
                                    for sid in "ABC"}
    return _hash_cell(raw), said


def _rows_cell(by: dict[tuple[str, str], KpiRow]) -> str:
    """One hash over every loaded value of every row, those outside the set too."""
    dump = [asdict(row) for _, row in sorted(by.items())]
    return _hash_cell(json.dumps(dump, default=datetime.isoformat).encode("ascii"))


def _security(rows: Iterable[KpiRow], deny: Deny) -> str:
    """What a zero of security incidents stands on: every n6 row read with its number, a withheld one in the counts."""
    pairs = sorted((row.slice_id, row.security_incidents) for row in rows if row.source == "n6")
    return (f"SECURITY ROWS: n6 rows read {len(pairs)}, with security_incidents above 0:"
            f" {sum(value > 0 for _, value in pairs)}; sha256 over the JSON list of the [id, value] pairs of all of"
            f" them, sorted by id, withheld ids too (x before every 3 digits)"
            f" {_hash_cell(json.dumps(pairs).encode('ascii'))}; each id=value:"
            f" {_listed([f'{sid}={value}' for sid, value in pairs], deny)}")


def _tokens(ends: Iterable[SliceEnd], by: dict[tuple[str, str], KpiRow], deny: Deny) -> list[str]:
    """One line per slice whose end row and conveyor KPI row hold different token numbers; no row is corrected."""
    compared, lines = 0, list[str]()
    for end in ends:
        row, late = by.get((end.slice_id, "conveyor")), end.tokens
        if row is None or type(late) is not int:  # a NULL is no number, and no 0
            continue
        compared += 1
        if late == row.quota_tokens:
            continue
        cells = [f"{name}={_v(number)}" for name, number in (("end_row", late), ("conveyor_kpi_row", row.quota_tokens))]
        shown = " ".join(cell if screen(cell, deny)[0] else cell.split("=")[0] + "=withheld" for cell in cells)
        cause = ("both writers read the same total of the usage ledger, which only grows; the KPI row is written once,"
                 " when the lane is first judged, and is never updated, the end row holds a later reading"
                 if late > row.quota_tokens else "cause not known")
        lines.append(f"TOKENS DIFFER {_shown(end.slice_id, deny)} {shown} cause: {cause}")
    return ["", "## Token numbers: slice end rows against the conveyor KPI rows",
            f"COMPARED: {compared} slices with a number in both rows, {len(lines)} differ", *lines]


@dataclass(frozen=True)
class Facts:
    """The rows one packet text was made from: a decision is taken on these, never on the text."""
    slice_ids: tuple[str, ...]
    rows: dict[tuple[str, str], KpiRow]  # by (slice_id, source)
    e8_code: int
    limited: tuple[LimitedEvent, ...]
    times: tuple[tuple[str, str, str], ...]  # limited_times()
    drill_passed: bool  # the drill's record says live, this checkout, a slice, 0 lost, 0 doubled, and its rows say so


def false_pass(row: KpiRow) -> bool:
    """Accepted, and a defect was found after that: the same false PASS as the E8 report's."""
    return row.passed and row.post_accept_defects > 0


# The one form in which the writer of the limited events stores a time: isoformat() of an aware datetime ("Z" too).
_STORED_TIME = re.compile(
    r"[0-9]{4}-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])T([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9](\.[0-9]{6})?"
    r"(Z|[+-](0[0-9]|1[0-4]):[0-5][0-9])")


def _odd_times(times: Iterable[tuple[str, str, str]]) -> set[str]:
    """The slices with a stored start or end in any other form: Python may read a wrong time in it ("+02:61")."""
    return {sid for sid, *texts in times if not all(_STORED_TIME.fullmatch(text) for text in texts)}


def judged(slice_ids: Iterable[str], m6_ids: Iterable[str], limited: Iterable[LimitedEvent],
           times: Iterable[tuple[str, str, str]], start: datetime) -> set[str]:
    """The slices whose n6 row may hold no false PASS: the set, M6, what N6 ran itself since ``start`` by the
    rule of the group gate, and every slice with an odd stored time in ``times`` (limited_times())."""
    return {*slice_ids, *m6_ids, *_counted(limited, start), *_odd_times(times)}


def _ran(row: KpiRow, by: dict[tuple[str, str], KpiRow], n6_ran: set[str], deny: Deny) -> str:
    """The time and the origin of one n6 row and who ran the slice, as far as the rows say it."""
    who = ("n6" if row.slice_id in n6_ran else "conveyor" if (row.slice_id, "conveyor") in by else "unknown")
    said = f" (row={row.recorded_at.isoformat(timespec='seconds')} origin={row.origin} ran={who})"
    return said if screen(row.slice_id + said, deny)[0] else " (withheld)"


def _left_out(by: dict[tuple[str, str], KpiRow], inside: set[str], n6_ran: set[str], deny: Deny) -> str:
    """The n6 rows whose false PASS does not close the gate: how many, their ids, one hash over their values.
    N6P3SCOPE1FIX: a security incident in such a row does close it, so the line may not call the row harmless."""
    rows = {key: row for key, row in by.items() if key[1] == "n6" and key[0] not in inside and false_pass(row)}
    beside = {row.slice_id: _ran(row, by, n6_ran, deny) for row in rows.values()}
    return (f"FALSE PASS LEFT OUT: {len(rows)} n6 rows, not of the set, not of M6 and not run by N6 itself since"
            f" {E8_START.isoformat()}, passed with a later defect (only this false PASS is left out of the"
            " Phase 3 check: a security incident in any n6 row still closes the gate):"
            f" {_listed([key[0] for key in rows], deny, beside)}; rows sha256 (x before every 3 digits)"
            f" {_rows_cell(rows)}; row= is the time stored in the n6 row; ran=n6: the database holds a limited run of"
            " the slice, ran=conveyor: it holds none but a KPI row of the conveyor, ran=unknown: neither")


OWN_TITLE = "## Every job that N6 ran itself"
# An id without the suffixes a later lane of the same work gets: X, X-PS, XFIX2, XRL and XRB have one root.
_ROOT_ID = re.compile(r"(.+?)(?:-PS|FIX[0-9]*|RL[0-9]*|RB[0-9]*)*", re.DOTALL)


def _root_id(slice_id: str) -> str:
    found = _ROOT_ID.fullmatch(slice_id)
    return found[1] if found else slice_id


def own_numbers(counts: dict[str, int]) -> str:
    """The first line of the section from its counts; the gate makes it again from its own."""
    return (f"OWN JOBS: slices with a limited run {counts['all']}: in the set {counts['set']}, of M6 {counts['m6']},"
            f" outside {counts['outside']}; {counts['since']} of all started since {E8_START.isoformat()};"
            f" with an n6 row {counts['row']}, of these passed {counts['passed']}, not passed {counts['failed']},"
            f" passed with a later defect {counts['later']}, with a security incident {counts['security']};"
            f" without an n6 row {counts['none']}: for such a slice this packet holds no n6 result, it is named below"
            " and does not close the gate")


def _own_counts(slice_ids: Iterable[str], m6_ids: Iterable[str], limited: Iterable[LimitedEvent],
                by: dict[tuple[str, str], KpiRow]) -> dict[str, int]:
    since = {event.slice_id for event in limited if event.started_at - EPOCH >= E8_START - EPOCH}
    ids = {event.slice_id for event in limited}
    in_set = ids & set(slice_ids)
    m6 = ids & set(m6_ids) - in_set
    rows = [by[(sid, "n6")] for sid in ids if (sid, "n6") in by]
    passed = sum(row.passed for row in rows)
    return {"all": len(ids), "set": len(in_set), "m6": len(m6), "outside": len(ids - in_set - m6), "since": len(since),
            "row": len(rows), "passed": passed, "failed": len(rows) - passed,
            "later": sum(false_pass(row) for row in rows),
            "security": sum(row.security_incidents > 0 for row in rows), "none": len(ids) - len(rows)}


def own_job(slice_id: str, deny: Deny) -> str:
    """How the line of a slice outside the set begins."""
    return f"OWN JOB {_shown(slice_id, deny)}: "


def own_no_row(slice_id: str, deny: Deny) -> str:
    """How the line of a slice without an n6 row begins."""
    return f"NO N6 ROW {_shown(slice_id, deny)}: "


def _cells(cells: Iterable[str], deny: Deny) -> str:
    """name=value cells; the value of one that the screen flags (a digit run like a phone number) is withheld."""
    return " ".join(cell if screen(cell, deny)[0] else cell.split("=")[0] + "=withheld" for cell in cells)


def _own_row(row: KpiRow | None, deny: Deny) -> str:
    if row is None:
        return "no n6 row"
    return "n6 row: " + _cells((f"passed={'yes' if row.passed else 'no'}",
                                f"post_accept_defects={row.post_accept_defects}",
                                f"salih_interventions={row.salih_interventions}",
                                f"security_incidents={row.security_incidents}", f"origin={row.origin}"), deny)


def _review(row: KpiRow | None, none: str = "conveyor row: passed=none") -> str:
    """The word of the review side."""
    return none if row is None else f"conveyor row: passed={'yes' if row.passed else 'no'}"


def _own_jobs(slice_ids: tuple[str, ...], m6_ids: list[str], runs: dict[str, list[LimitedEvent]],
              by: dict[tuple[str, str], KpiRow], deny: Deny) -> list[str]:
    """Every slice with a limited run: the counts, a line for each outside the set, a line for each without a row."""
    said = {sid: "limited run " + "; ".join(
        _cells(["start=" + event.started_at.isoformat(timespec='seconds').replace("+00:00", "Z")], deny)
        + f" verdict={_shown(event.verdict, deny)}" for event in events) for sid, events in runs.items()}
    lines = ["", OWN_TITLE,
             own_numbers(_own_counts(slice_ids, m6_ids, [event for events in runs.values() for event in events], by)),
             "OWN JOB: one line per slice outside the set, sorted by id; the slices of the set are the cases above."]
    lines += [own_job(sid, deny) + f"{said[sid]}; {_own_row(by.get((sid, 'n6')), deny)};"
              f" {_review(by.get((sid, 'conveyor')))}" for sid in sorted(runs) if sid not in slice_ids]
    lines.append("NO N6 ROW: one line per slice without an n6 row, in the set or not, with the rows of the slices"
                 " whose id has the same root (-PS, FIX, RL and RB with or without a number are suffixes).")
    others = sorted({sid for sid, _ in by})
    for sid in sorted(runs):
        if (sid, "n6") in by:
            continue
        kin = [f"{_shown(other, deny)} {_own_row(by.get((other, 'n6')), deny)},"
               f" {_review(by.get((other, 'conveyor')), 'no conveyor row')}"
               for other in others if other != sid and _root_id(other) == _root_id(sid)]
        lines.append(own_no_row(sid, deny) + f"{said[sid]}; no n6 row,"
                     f" {_review(by.get((sid, 'conveyor')), 'no conveyor row')}; same root: {'; '.join(kin) or 'none'}")
    return lines


def _once(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """A JSON object that names a key twice says two things: refused."""
    if len(found := dict(pairs)) != len(pairs):
        raise ValueError("a key twice")
    return found


_PLAIN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")  # one word: a list of them, set apart by blanks, is clear
_ROW_OUTCOME = {row["id"]: row["outcome"] for row in cast(tuple[dict[str, str], ...], drill_table.ROWS)}


def _obj(value: object) -> dict[str, object] | None:
    return cast(dict[str, object], value) if type(value) is dict else None


def _drill_root(where: object, checkout: Path) -> str:
    """The record's root in words. scripts/n6_phase_exit.py holds the one check; it is asked about this root alone.
    A network or device path is not asked for: resolving it could go over the network."""
    if type(where) is not str or (where[:1] in "\\/" and where[1:2] in "\\/") or not Path(where).is_absolute():
        return "unknown"
    with tempfile.TemporaryDirectory(prefix="n6-drill-") as tmp:
        asked = Path(tmp) / DRILL_NAME
        asked.write_text(json.dumps({"kind": "live", "root": where, "slice_id": "ROOT", "lost": 0, "doubled": 0}),
                         encoding="ascii")
        try:
            counts = phase_exit.drill(asked, checkout)[0] == phase_exit.PASS
        except phase_exit.Refused:
            return "unknown"
    return "this checkout" if counts else "not this checkout"


def _names(entries: Iterable[str], deny: Deny) -> str:
    """_listed() over the entries that are one plain word; the others are counted in words."""
    entries = list(entries)
    plain = sorted(entry for entry in entries if _PLAIN_ID.fullmatch(entry))
    return f"{_listed(plain, deny)}; of another form, not shown: {len(entries) - len(plain)}"


def _word(value: object, words: Iterable[str]) -> str:
    return value if type(value) is str and value in tuple(words) else "unknown"


def _yes_no(value: object) -> str:
    return ("yes" if value else "no") if type(value) is bool else "unknown"


def _drill_rows(value: object) -> dict[str, str] | None:
    """The counting table's rows of one slice with their outcomes; None when it is no list of them."""
    ids = cast(list[object], value) if type(value) is list else [None]
    found = {name: _ROW_OUTCOME[name] for name in ids if type(name) is str and name in _ROW_OUTCOME}
    return found if len(found) == len(ids) else None


def _drill_state(snap: dict[str, object], sid: str) -> tuple[str, str, object]:
    """A slice in one snapshot: its deps word, its lane's finished/verdict words, and its lane id (False: not known)."""
    deps, lanes = _obj(snap.get("deps")), _obj(snap.get("lanes"))
    dep = "unknown" if deps is None else _word(deps[sid], drill_table.DEP_STATES) if sid in deps else "none"
    if lanes is not None and sid not in lanes:
        return dep, "none", None
    lane = _obj((lanes or {}).get(sid)) or {}
    lane_id = lane.get("id", False)
    return (dep, f"{_word(lane.get('fin'), drill_table.FIN)}/{_word(lane.get('verdict'), drill_table.VERDICTS)}",
            lane_id if lane_id is None or type(lane_id) is str else False)


def _drill_held(value: object, last: str, deny: Deny) -> str:
    """claim, lease or claim result of one snapshot."""
    if value is None:
        return "none"
    held = _obj(value) or {}
    epoch = held.get("epoch")
    cells = [f"{name} {_shown(text, deny) if type(text) is str and _PLAIN_ID.fullmatch(text) else 'unknown'}"
             for name, text in (("slice", held.get("slice_id")), (last, held.get(last)))]
    number = f"epoch={epoch}" if type(epoch) is int and 0 <= epoch < _INT64 else "epoch=unknown"
    return f"{cells[0]} {_cells([number], deny)} {cells[1]}"


def _drill_snap(name: str, record: dict[str, object], deny: Deny) -> str:
    """The parts of one snapshot that belong to no single slice."""
    snap = _obj(record.get(name))
    if snap is None:
        return f"DRILL {name.upper()}: unknown"
    cells = [f"switch={_word(snap.get('switch'), ('N6', 'conveyor', 'unknown'))}",
             *(f"{key}={_yes_no(snap.get(key))}" for key in ("lanes_differ", "escapes"))]
    for key, last in (("claim", "owner"), ("lease", "owner"), ("result", "state")):
        cells.append(f"{key}: {_drill_held(snap[key], last, deny) if key in snap else 'unknown'}")
    for key in ("unreadable", "dangling"):
        found = _strings(snap.get(key))
        cells.append(f"{key}: {'unknown' if found is None else _names(found, deny)}")
    other = {key for key in snap if key not in drill_table.SNAP_KEYS}
    for lane in (_obj(snap.get("lanes")) or {}).values():
        other |= {f"lanes.{key}" for key in _obj(lane) or {} if key not in ("id", "fin", "verdict")}
    for name_in, last in (("claim", "owner"), ("lease", "owner"), ("result", "state")):
        other |= {f"{name_in}.{key}" for key in _obj(snap.get(name_in)) or {} if key not in ("slice_id", "epoch", last)}
    return f"DRILL {name.upper()}: {'; '.join(cells)}; other fields: {_names(other, deny)}"


def _strings(value: object) -> list[str] | None:
    found = cast(list[object], value) if type(value) is list else [None]
    strings = [text for text in found if type(text) is str]
    return strings if len(strings) == len(found) else None


def _drill_starts(before: dict[str, object], after: dict[str, object], deny: Deny) -> str:
    """The slices with a started marker that is new since the first snapshot, once per marker."""
    old, new = _strings(before.get("markers")), _strings(after.get("markers"))
    if old is None or new is None:
        return "DRILL NEW STARTS: unknown"
    fresh = sorted(set(new) - set(old))
    marks = [cast("re.Match[str] | None", drill_table.MARKER_RE.fullmatch(name)) for name in fresh]
    return (f"DRILL NEW STARTS: markers before {len(set(old))}, after {len(set(new))}, gone {len(set(old) - set(new))},"
            f" new {len(marks)}, the slice of each new one: {_names([mark[1] if mark else '' for mark in marks], deny)}")


def _drill_evidence(record: dict[str, object], drilled: str, deny: Deny) -> tuple[list[str], bool]:
    """What the two totals stand on, one line per group of slices with the same cells and the drilled one alone; and
    whether every slice's rows are known and ok, the drilled one's too, as the drill writes them on a PASS."""
    rows = _obj(record.get("rows"))
    before, after = _obj(record.get("before")) or {}, _obj(record.get("after")) or {}
    known = {sid: _drill_rows(value) for sid, value in (rows or {}).items()}
    ids = set(known).union(*(_obj(snap.get(key)) or {} for snap in (before, after) for key in ("deps", "lanes")))
    groups: dict[tuple[bool, str], list[str]] = {}
    for sid in sorted(ids | {drilled}):
        found = known.get(sid)
        said = ("unknown" if rows is None or (sid in known and found is None) else "none" if not found else
                " ".join(f"{name}={outcome}" for name, outcome in sorted(found.items())))
        (dep, lane, was), (dep_after, lane_after, now) = _drill_state(before, sid), _drill_state(after, sid)
        sides = ["unknown" if side is False else "none" if side is None else "there" if side else "empty"
                 for side in (was, now)]
        lane_id = " to ".join(sides) if sides != ["there", "there"] else "same" if was == now else "changed"
        cells = f"rows {said}; deps {dep} to {dep_after}; lane {lane} to {lane_after}; lane id {lane_id}"
        groups.setdefault((sid != drilled, cells), []).append(sid)
    lines = [f"DRILL {'SLICES' if other else 'DRILLED SLICE'}: {cells}; {len(sids)} slices"
             f"{': ' + _names(sids, deny) if other else ''}" for (other, cells), sids in sorted(groups.items())]
    outcomes = [set((found or {"": "unknown"}).values()) for found in known.values()]
    lost, doubled = (sum(word in found for found in outcomes) for word in ("lost", "doubled"))
    odd = sum(bool(found - {"ok", "lost", "doubled"}) for found in outcomes)
    totals = [record.get(name) for name in ("lost", "doubled")]
    agree = "unknown" if rows is None or odd or any(type(value) is not int for value in totals) else _yes_no(
        [lost, doubled] == totals)
    lines.append("DRILL ROWS SAY: unknown" if rows is None else
                 f"DRILL ROWS SAY: slices with rows {len(known)}, lost {lost}, doubled {doubled}, not decided or unknown"
                 f" {odd}; the same as the totals above: {agree}")
    lines += [_drill_snap("before", record, deny), _drill_snap("after", record, deny),
              _drill_starts(before, after, deny)]
    receipt, was = record.get("receipt_id", False), _drill_state(before, drilled)[2]
    there = "none" if receipt is None else "there" if type(receipt) is str and receipt.strip() else "unknown"
    same = _yes_no(receipt == was) if there == "there" and type(was) is str else "unknown"
    lines.append(f"DRILL RECEIPT ID: {there}; the same as the drilled lane's id before: {same}")
    other = [key for key in record if key not in ("kind", "root", "slice_id", "lost", "doubled", "rows", "before",
                                                 "after", "receipt_id")]
    lines.append("DRILL NOT SHOWN: the path of root, the lane ids, the receipt id, the times in the marker names and"
                 f" the values of other fields: {_names(other, deny)}")
    return lines, drilled in known and all(found == {"ok"} for found in outcomes)


def _drill(path: Path, root: Path, deny: Deny,
           checkout: Path | None = None) -> tuple[list[str], bool]:
    """What the record of the live drill says, and whether it says that nothing was lost or doubled on ``checkout``
    (``root`` when not given). A record of another kind or root is read as unknown."""
    cap = INPUT_CAPS[DRILL_NAME]
    raw, doc = None, cast(object, None)
    try:
        with _not_operator(path, root).open("rb") as handle:
            raw = handle.read(cap + 1)
    except FileNotFoundError:
        pass
    if raw is not None and len(raw) > cap:
        raise PackError(f"refused: {DRILL_NAME} is larger than {cap} bytes")
    try:
        doc = json.loads((raw or b"").decode("utf-8"), parse_constant=_no_constant, object_pairs_hook=_once)
    except (ValueError, RecursionError):  # UnicodeDecodeError is a ValueError
        pass
    record = _obj(doc) or {}
    where = _drill_root(record.get("root"), checkout or root) if record.get("kind") == "live" else "unknown"
    if where != "this checkout":
        record = {}
    sid, counts = record.get("slice_id"), [record.get(name) for name in ("lost", "doubled")]
    named = type(sid) is str and _PLAIN_ID.fullmatch(sid) is not None  # so no path either
    shown = [f"{name}={value}" if type(value) is int and 0 <= value < _INT64 else f"{name}=unknown"
             for name, value in zip(("lost", "doubled"), counts)]
    hashed = MISSING if raw is None else _hash_cell(raw)
    lines = ["", "## Live fallback drill (what its record says; no verdict of this packet)",
             f"DRILL RECORD: {DRILL_NAME} sha256 (x before every 3 digits) {hashed}",
             f"DRILL: kind={'live' if record else 'unknown'} slice={_shown(sid, deny) if named else 'unknown'}"
             f" {_cells(shown, deny)} root: {where}"]
    evidence, borne = _drill_evidence(record, sid if type(sid) is str else "", deny) if record else (
        ["DRILL ROWS SAY: unknown"], False)
    return lines + evidence, named and borne and all(type(value) is int and value == 0 for value in counts)


def build(acceptance_set: Path, kpi_db: Path, baseline: Path, root: Path, scenarios: Path | None = None,
          m6_score: Path | None = None, drill: Path | None = None, checkout: Path | None = None) -> str:
    """The packet text; raises PackError (nothing written) on any refused input."""
    return build_with_facts(acceptance_set, kpi_db, baseline, root, scenarios, m6_score, drill, checkout)[0]


def build_with_facts(acceptance_set: Path, kpi_db: Path, baseline: Path, root: Path, scenarios: Path | None = None,
                     m6_score: Path | None = None, drill: Path | None = None,
                     checkout: Path | None = None) -> tuple[str, Facts]:
    """build()'s text and the rows behind it, from one read. ``checkout`` is the one the live drill must have run on,
    when ``root`` is only a folder with copies of the inputs."""
    set_path = _not_operator(acceptance_set, root)
    _not_operator(set_path.parent / e8.SUMS_NAME, root)  # load_set reads it too
    try:
        pinned, slice_ids = e8.load_set(set_path)
    except e8.SetError as error:
        raise PackError(f"refused: acceptance set: {error}") from error
    deny = load_deny()  # once, not per value
    for number, slice_id in enumerate(slice_ids, 1):
        ok, label = screen(slice_id, deny)
        if not ok:  # the packet is about these rows: none is withheld
            raise PackError(f"refused: row {number} of the acceptance set failed the deny/secret screen ({label})")
    m6 = load_m6(scenarios or root / "dev" / "n6" / "acceptance" / "m6" / "scenarios.json", root)
    rows, limited, ends, times = _kpi(kpi_db, root)
    groups, base_sha = _baseline(baseline, root)
    # The E8 code and measures come from the set rows only; the two lines on other slices are made here.
    code, e8_text = e8.report([r for r in rows if r.slice_id in slice_ids], set_path, [])
    if code == 2:
        raise PackError(f"refused: the E8 report refused: {e8_text.splitlines()[0]}")
    ids = sorted({event.slice_id for event in limited})
    others = [f"{r.slice_id}/{r.source}" for r in rows if r.slice_id not in slice_ids]
    listed = {"OUTSIDE SET (not counted): none": f"OUTSIDE SET (not counted): {_listed(others, deny)}",
              "N6 LIMITED SLICES: 0": f"N6 LIMITED SLICES: {len(ids)} {_listed(ids, deny)}"}
    e8_lines = [listed.pop(line, line) for line in e8_text.splitlines()]
    if listed:
        raise PackError("refused: the E8 report no longer has the two lines that list other slices")
    by = {(r.slice_id, r.source): r for r in rows}
    score, ran = _score_cells(m6_score or root / "build" / "n6" / SCORE_NAME, root)
    drill_lines, drill_passed = _drill(drill or root / "build" / "n6" / DRILL_NAME, root, deny, checkout)
    runs: dict[str, list[LimitedEvent]] = {}
    for event in limited:
        runs.setdefault(event.slice_id, []).append(event)
    notes: list[str] = []
    lines = ["# N6 Phase 3 judge packet", "",
             "Laid out for judges outside N6. N6 code decides nothing in this packet: it shows"
             " inputs and observed outputs only, and every verdict line below is blank.", "",
             "## Acceptance set", f"FILE: {e8.SET_NAME}",
             f"PINNED SHA256: {pinned} (verified against {e8.SUMS_NAME})",
             "LIMITS: " + " ".join(f"{k}={v}" for k, v in e8.LIMITS.items()),
             f"CASES: {len(slice_ids)}", f"KPI DATABASE: {_v(kpi_db.name)} (read-only copy)",
             f"BASELINE: {_v(baseline.name)} sha256 {base_sha}",
             f"M6 SCORE: {SCORE_NAME} sha256 (x before every 3 digits) {score}",
             f"KPI ROWS: every loaded value of every row, sha256 (x before every 3 digits) {_rows_cell(by)}",
             _security(rows, deny),
             _left_out(by, judged(slice_ids, [s["id"] for s in m6], limited, times, E8_START), set(ids), deny), "",
             "## Per-case inputs and observed verdicts"]
    if not slice_ids:
        lines.append("none: the pinned set lists no slice")
    for slice_id in slice_ids:
        n6_row = by.get((slice_id, "n6"))
        lines += [f"CASE {_v(slice_id)}", f"  n6: {_row(n6_row)}",
                  f"  conveyor: {_row(by.get((slice_id, 'conveyor')))}",
                  "  n6 limited runs: " + ("; ".join(
                      f"{_shown(e.run_id, deny)} verdict={_shown(e.verdict, deny)}"
                      f" receipt={_shown(e.receipt_id, deny)}"
                      for e in runs.get(slice_id, [])) or "none")]
        for event in runs.get(slice_id, []):
            if n6_row is not None and (event.verdict == "PASS") != n6_row.passed:
                notes.append(f"{_v(slice_id)}: limited run {_shown(event.run_id, deny)} verdict"
                             f" {_shown(event.verdict, deny)} but the n6 KPI row says passed={'yes' if n6_row.passed else 'no'}")
    lines += _own_jobs(slice_ids, [s["id"] for s in m6], runs, by, deny)
    # An absent and an empty n6_slice_end table both read () from n6_kpi.slice_ends: "veri yok".
    lines += ["", "## Per-slice end rows (n6_slice_end)"] + ([_end(e, deny) for e in ends] or ["veri yok"])
    lines += _tokens(ends, by, deny)
    lines += _m6(m6, by, ran, deny)
    lines += ["", "## E8 report (output of scripts/n6_e8_report.py, verbatim)",
              f"E8 EXIT CODE: {code} (0 ADVANCE, 1 DO-NOT-ADVANCE, as that report computes it)", ""]
    lines += [f"    {line}" for line in e8_lines]
    lines += _table(slice_ids, by, groups, notes, deny)
    lines += drill_lines
    reasons = [line[len("REASON: "):] for line in e8_lines if line.startswith("REASON: ")]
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
    return text, Facts(tuple(slice_ids), by, code, limited, times, drill_passed)


def _table(slice_ids: tuple[str, ...], by: dict[tuple[str, str], KpiRow],
           groups: dict[str, dict[str, object]] | None, notes: list[str], deny: Deny) -> list[str]:
    """E8 measures over the paired set beside each N6BASE1 group; appends its notes."""
    paired = [s for s in slice_ids if (s, "n6") in by and (s, "conveyor") in by]
    sides = {src: e8._measures([by[(s, src)] for s in paired]) if paired else None  # pyright: ignore[reportPrivateUsage]
             for src in ("n6", "conveyor")}
    names = sorted(groups or {})
    shown = {name: _shown(name, deny) for name in names}
    if groups is None:
        notes.append("baseline.json is absent: every N6BASE1 column reads missing")
        names = ["N6BASE1"]
    if not paired:
        notes.append("no paired set slice: the n6 and conveyor columns read missing")
    # One labeled line per measure, not a grid: a row of bare numbers joined by " | " reads as a
    # phone number to the deny screen, and a column label between values keeps that from happening.
    columns = ["n6 (set)", "conveyor (set)", *(names if groups is None else shown.values())]
    lines = ["", "## E8 measures vs N6BASE1 (shown side by side, not compared by code)", "",
             "COLUMNS: " + "; ".join(columns)]
    for measure, key in BASE_KEYS.items():
        cells = [_num(None if side is None else side[measure]) for side in sides.values()]
        for name in names:
            value = _num(None if groups is None else groups[name].get(key))
            if value == MISSING and groups is not None:
                notes.append(f"N6BASE1 {shown[name]} {key} is missing")
            cells.append(value)
        lines.append(f"- {measure}: " + "; ".join(f"{c}={v}" for c, v in zip(columns, cells)))
    for extra in ("n", "small_sample"):
        cells = [str(len(paired)) if extra == "n" else "-"] * 2
        for name in names:
            value = None if groups is None else groups[name].get(extra)
            cells.append(MISSING if value is None else _v(value))
            if extra == "small_sample" and value is True:
                notes.append(f"N6BASE1 {shown[name]} is a small sample (n under 10)")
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


def _capped(path: Path, name: str) -> bytes:
    """The bytes of ``path``, never read past the cap that its name beside the packet has."""
    cap = INPUT_CAPS.get(name)
    if cap is None:
        raise PackError(f"refused: an input named {name} cannot be saved beside the packet")
    with path.open("rb") as handle:
        data = handle.read(cap + 1)
    if len(data) > cap:
        raise PackError(f"refused: {name} is larger than {cap} bytes")
    return data


def _freeze(acceptance_set: Path, kpi_db: Path, baseline: Path, scenarios: Path, m6_score: Path, drill: Path,
            root: Path, stage: Path) -> dict[str, bytes]:
    """Copy the inputs into ``stage`` under their own names and return those bytes by name. A missing
    input is left out: build() refuses it by name."""
    # here as well as in the loop: an absent baseline never reaches the loop
    set_path, base = (_not_operator(path, root) for path in (acceptance_set, baseline))
    sources = [set_path, set_path.parent / e8.SUMS_NAME, scenarios]
    if base.is_file():
        sources += [base, base.with_name(base.name + ".sha256")]
    else:
        (stage / (base.name + ".absent")).write_bytes(b"no baseline file when the packet was built\n")
    for source in sources:
        real = _not_operator(source, root)
        if real.is_file():
            (stage / real.name).write_bytes(_capped(real, real.name))
    # --m6-score and --drill may have any name: their own could hide another input or be lost behind a link
    for source, name in ((m6_score, SCORE_NAME), (drill, DRILL_NAME)):
        try:
            (stage / name).write_bytes(_capped(_not_operator(source, root), name))
        except FileNotFoundError:
            pass
    _not_operator(kpi_db, root)
    try:
        with proven(kpi_db) as copy:
            if copy is not None:
                (stage / kpi_db.name).write_bytes(_capped(copy, kpi_db.name))
    except GateError as error:
        raise KpiNotProven(error) from None
    return {path.name: _capped(path, path.name) for path in sorted(stage.iterdir())}


def save(text: str, files: dict[str, bytes], out: Path, root: Path) -> str:
    """Write the inputs into a new folder beside the packet, then the packet; returns its sha256."""
    target = _guard(out, root)
    folder = target.with_name(target.name + INPUTS_SUFFIX)
    folder.parent.mkdir(parents=True, exist_ok=True)
    try:
        folder.mkdir()  # exclusive: an older packet's inputs stay as they are
    except FileExistsError:
        raise PackError(f"refused: {folder.name} exists and is never overwritten, choose a new --out") from None
    index = json.dumps({name: hashlib.sha256(raw).hexdigest() for name, raw in files.items()},
                       indent=2, sort_keys=True) + "\n"
    try:
        for name, raw in (files | {INPUTS_INDEX: index.encode("ascii")}).items():
            with (folder / name).open("xb") as handle:
                handle.write(raw)
        return write(text, out, root)
    except BaseException:
        shutil.rmtree(folder)  # made by this run; without its packet it would only block the next one
        raise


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
    parser.add_argument("--m6-score", type=Path)
    parser.add_argument("--drill", type=Path)
    args = parser.parse_args(argv)
    root = cast(Path, args.root).resolve()
    acceptance_set = cast(Path | None, args.acceptance_set) or root / "dev" / "n6" / "acceptance" / e8.SET_NAME
    kpi = cast(Path | None, args.kpi) or root / "build" / "n6" / "kpi.db"
    baseline = cast(Path | None, args.baseline) or root / "build" / "n6" / "baseline.json"
    out = cast(Path | None, args.out) or root / "build" / "reports" / OUT_NAME
    scenarios = cast(Path | None, args.scenarios) or root / "dev" / "n6" / "acceptance" / "m6" / M6_NAME
    m6_score = cast(Path | None, args.m6_score) or root / "build" / "n6" / SCORE_NAME
    drill = cast(Path | None, args.drill) or root / "build" / "n6" / DRILL_NAME
    try:
        _guard(out, root)  # refuse a bad target before reading anything
        with tempfile.TemporaryDirectory() as tmp:
            stage = Path(tmp).resolve()
            files = _freeze(acceptance_set, kpi, baseline, scenarios, m6_score, drill, root, stage)
            text = build(stage / acceptance_set.name, stage / kpi.name, stage / baseline.name, root,
                         stage / scenarios.name, stage / SCORE_NAME, stage / DRILL_NAME)
        digest = save(text, files, out, root)
    except (PackError, ValueError, OSError, RecursionError) as error:  # KpiError is a ValueError
        _say(f"REFUSED: {error}")
        return 2
    _say(f"WROTE {out.name} sha256 {digest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
