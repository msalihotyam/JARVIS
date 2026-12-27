"""N6JUDGEPACK1: the Phase 3 judge packet (scripts/n6_judge_pack.py).

Every fixture lives in its own TemporaryDirectory root; no test opens data/jarvis.db, reads the
wall clock or touches the network. The real dev/n6/acceptance set is only read.
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import itertools
import json
import os
import re
import shutil
import sqlite3
import struct
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import cast
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location("n6_judge_pack", ROOT / "scripts" / "n6_judge_pack.py")
assert _SPEC is not None and _SPEC.loader is not None
pack = importlib.util.module_from_spec(_SPEC)
sys.modules["n6_judge_pack"] = pack
_SPEC.loader.exec_module(pack)
gate = sys.modules["n6_group_gate"]  # the one reader of kpi.db; the pack imported it

from jarvis import dora_screen  # noqa: E402
from jarvis.n6_kpi import (KpiError, KpiRow, LimitedEvent, SliceEnd, ensure_slice_end_table,  # noqa: E402
                           record, record_limited, record_slice_end)
from tests import test_n6_m6 as scorer  # noqa: E402
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each  # noqa: E402

e8 = pack.e8
M6_SET = ROOT / "dev" / "n6" / "acceptance" / "m6" / "scenarios.json"
AT =datetime(2026, 1, 1, tzinfo=timezone.utc)
IDS = ("CASEA1", "CASEB1", "CASEC1")
GROUPS = {
    "code/writer-a": {"pass_rate": 0.9, "post_accept_failures": 1, "interventions": 2,
                      "quota_per_accepted": 1200.0, "finish_seconds_median": None,
                      "n": 12, "small_sample": False},
    "docs/writer-b": {"pass_rate": 1.0, "post_accept_failures": 0, "interventions": 0,
                      "quota_per_accepted": 800.0, "finish_seconds_median": 30.0,
                      "n": 3, "small_sample": True},
}


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


SCORE = (b"A PASS\nB PASS\nC PASS\n"
         b"A EVIDENCE outcome=accepted attempts=1 failed_checks=0 root_causes=none blocked_by=none receipt=PASS"
         b" review_sessions=1\n"
         b"B EVIDENCE outcome=blocked attempts=1 failed_checks=0 root_causes=none blocked_by=review receipt=none"
         b" review_sessions=1\n"
         b"C EVIDENCE outcome=accepted attempts=2 failed_checks=1 root_causes=C-1 blocked_by=none receipt=PASS"
         b" review_sessions=1\n"
         b"accepted_per_quota 2/7\npost_accept_failures 0\nOVERALL PASS\n")
OLD_SCORE = b"A PASS\nB PASS\nC PASS\naccepted_per_quota 2/7\npost_accept_failures 0\nOVERALL PASS\n"  # no evidence line
DRILL_LANES = {"DRILLA1": {"id": "lane-7", "fin": "missing", "verdict": "other"},
               "DRILLA2": {"id": "lane-8", "fin": "true", "verdict": "good"}}
DRILL_SNAP = {"switch": "N6", "deps": {"DRILLA1": "started", "DRILLA2": "done"}, "lanes": DRILL_LANES,
              "markers": ["20261220-100000-DRILLA2.md"], "claim": {"slice_id": "DRILLA1", "epoch": 1, "owner": "n6-x"},
              "lease": None, "result": None, "unreadable": [], "lanes_differ": False, "dangling": [], "escapes": False}
# A live record as the drill writes it on a PASS; _fixture() puts its own folder in as the root.
DRILL = {"kind": "live", "root": "Z:/nowhere", "slice_id": "DRILLA1", "lost": 0, "doubled": 0,
         "rows": {"DRILLA1": ["DT01"], "DRILLA2": ["DT13"]}, "before": DRILL_SNAP,
         "after": {**DRILL_SNAP, "switch": "conveyor", "claim": None, "lanes": {
             **DRILL_LANES, "DRILLA1": {"id": "lane-7", "fin": "true", "verdict": "good"}}},
         "receipt_id": "lane-7", "flipped_at": "2026-12-20T10:00:00Z"}
LEFT_OUT_END = ("; row= is the time stored in the n6 row; ran=n6: the database holds a limited run of the slice,"
                " ran=conveyor: it holds none but a KPI row of the conveyor, ran=unknown: neither")


def _fixture(root: Path, ids: tuple[str, ...] = IDS, baseline: bool = True) -> None:
    acc = root / "dev" / "n6" / "acceptance"
    acc.mkdir(parents=True)
    data = json.dumps({"version": 1, "limits": e8.LIMITS, "measures": e8.MEASURES,
                       "slice_ids": list(ids)}, indent=2).encode("utf-8")
    (acc / "acceptance_set.json").write_bytes(data)
    (acc / "SHA256SUMS").write_bytes(f"{_sha(data)}  acceptance_set.json\n".encode("ascii"))
    (acc / "m6").mkdir()
    (acc / "m6" / "scenarios.json").write_bytes(M6_SET.read_bytes())  # the real pinned scenarios
    n6 = root / "build" / "n6"
    n6.mkdir(parents=True)
    (n6 / "m6_score.txt").write_bytes(SCORE)
    (n6 / "fallback_drill.json").write_bytes(json.dumps(DRILL | {"root": str(root)}).encode("ascii"))
    for sid, source, passed in (("CASEA1", "n6", True), ("CASEA1", "conveyor", True),
                                ("CASEB1", "n6", False), ("CASEB1", "conveyor", True),
                                ("CASEC1", "n6", True), ("OTHER1", "n6", True)):
        record(n6 / "kpi.db", KpiRow(sid, source, passed, 0, 1, 1000, 60.0, 0, AT, origin="sweep"))
    record_limited(n6 / "kpi.db", LimitedEvent("CASEB1", "run1", AT, AT, "PASS", "0123abcd"))
    if baseline:
        base = json.dumps({"groups": GROUPS}, indent=2, sort_keys=True).encode("utf-8")
        (n6 / "baseline.json").write_bytes(base)
        (n6 / "baseline.json.sha256").write_bytes(f"{_sha(base)}  baseline.json\n".encode("ascii"))


def hide_last_row(db: Path) -> None:
    """Take the last (slice_id, source) out of the primary key index only: the table still holds the row, and
    every read that walks the index misses it (CLREV-N6P3SIGN1RLFIX F1)."""
    with contextlib.closing(sqlite3.connect(db)) as c:
        size, = c.execute("PRAGMA page_size").fetchone()
        page, = c.execute("SELECT rootpage FROM sqlite_master WHERE name = 'sqlite_autoindex_n6_kpi_row_1'").fetchone()
    data = bytearray(db.read_bytes())
    data[(page - 1) * size + 4] -= 1  # low byte of the page's cell count
    db.write_bytes(data)


FOREIGN_SCHEMA = {
    "view": ("ALTER TABLE n6_kpi_row RENAME TO kept", "CREATE VIEW n6_kpi_row AS SELECT * FROM kept"),
    "trigger": ("CREATE TRIGGER t AFTER INSERT ON n6_kpi_row BEGIN DELETE FROM n6_kpi_row; END",),
}


def _main(root: Path, *extra: str) -> tuple[int, str]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = pack.main(["--root", str(root), *extra])
    return code, out.getvalue()


def _packet(root: Path) -> Path:
    return root / "build" / "reports" / pack.OUT_NAME


def _less_record(root: Path, text: str) -> str:
    """The packet without the hash of the drill record: the record names its root, so two roots have two hashes."""
    cell = pack._hash_cell((root / "build" / "n6" / "fallback_drill.json").read_bytes())
    assert text.count(cell) == 1, "the packet shows the hash of its drill record once"
    return text.replace(cell, "HASH")


COVER = re.compile(r"; entries \d+, sha256 over the full sorted list \(x before every 3 digits\) [0-9a-fx]{64,96},"
                   r" withheld by the deny screen: 0$", re.M)


def _before_n6packdeny1(text: str) -> str:
    """The packet with its two lines on other slices as they read before N6PACKDENY1; nothing is withheld in it.
    The one line of N6P3SCOPE1 and the lines of N6PACKSHOW1 and N6PACKSHOW2 are taken out first."""
    for form, times in ((r"^\n## Every job that N6 ran itself\nOWN JOBS: .*\nOWN JOB: .*\nNO N6 ROW: .*\n", 1),
                        (r"^\n## Live fallback drill .*\n(?:DRILL.*\n)+", 1),
                        (r"^SECURITY ROWS: n6 rows read .*\n", 1), (r"^RUN SCORE: .*\n", 1),
                        (r"^RUN SCORE `[ABC]`: .*\n", 3),
                        (r"^\n## Token numbers: .*\nCOMPARED: 0 slices with a number in both rows, 0 differ\n", 1)):
        text, count = re.subn(form, "", text, flags=re.M)
        if count != times:
            raise AssertionError(f"{count} of {form}, not {times}")
    text, count = re.subn(r"^FALSE PASS LEFT OUT: 0 n6 rows, .*\n", "", text, flags=re.M)
    if count != 1:
        raise AssertionError(f"{count} lines on the rows left out of the false PASS check, not 1")
    old, count = COVER.subn("", text)
    if count != 2:
        raise AssertionError(f"{count} lines end with the count and the hash, not 2")
    return old.replace("    N6 LIMITED SLICES: 0 none\n", "    N6 LIMITED SLICES: 0\n")


class JudgePackTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def test_packet_holds_every_section_and_blank_verdicts(self) -> None:
        _fixture(self.root)
        code, said = _main(self.root)
        self.assertEqual(code, 0, said)
        text = _packet(self.root).read_text(encoding="utf-8")
        sums = (self.root / "dev" / "n6" / "acceptance" / "SHA256SUMS").read_text().split()[0]
        self.assertIn(f"PINNED SHA256: {sums} (verified against SHA256SUMS)", text)
        for header in ("## Acceptance set", "## Per-case inputs and observed verdicts",
                       "## Per-slice end rows (n6_slice_end)",
                       "## E8 report", "## E8 measures vs N6BASE1", "## Open disagreements",
                       "## Verdicts"):
            self.assertIn(header, text)
        self.assertIn("CASE `CASEB1`\n  n6: passed=no post_accept_defects=0", text)
        self.assertIn("  n6 limited runs: `run1` verdict=`PASS` receipt=`0123abcd`", text)
        self.assertIn("    VERDICT: DO-NOT-ADVANCE", text)  # E8's own output, indented
        self.assertIn("E8 reason: `pass_rate is worse", text)
        self.assertIn("`CASEB1`: limited run `run1` verdict `PASS` but the n6 KPI row says passed=no", text)
        self.assertIn("COLUMNS: n6 (set); conveyor (set); `code/writer-a`; `docs/writer-b`", text)
        self.assertIn("- quota_tokens_per_accepted: n6 (set)=2000; conveyor (set)=1000;"
                      " `code/writer-a`=1200; `docs/writer-b`=800", text)
        self.assertIn("N6BASE1 `docs/writer-b` is a small sample (n under 10)", text)
        for line in pack.VERDICT_LINES:
            self.assertIn(f"- {line}", text)
        # N6 code states no verdict of its own: only the indented E8 copy says VERDICT.
        self.assertFalse([ln for ln in text.splitlines() if ln.startswith("VERDICT")])
        self.assertNotIn(str(self.root), text)

    def test_same_input_same_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as other:
            second = Path(other).resolve()
            for root in (self.root, second):
                _fixture(root)
                self.assertEqual(_main(root)[0], 0)
            first = _packet(self.root).read_bytes()
            self.assertEqual(_less_record(self.root, first.decode("utf-8")),
                             _less_record(second, _packet(second).read_bytes().decode("utf-8")))
        again = self.root / "build" / "reports" / "again.md"
        self.assertEqual(_main(self.root, "--out", str(again))[0], 0)
        self.assertEqual(first, again.read_bytes())

    def test_hash_mismatch_refuses_and_writes_nothing(self) -> None:
        _fixture(self.root)
        target = self.root / "dev" / "n6" / "acceptance" / "acceptance_set.json"
        target.write_bytes(target.read_bytes().replace(b"CASEC1", b"CASED1"))
        code, said = _main(self.root)
        self.assertEqual(code, 2)
        self.assertIn("hash mismatch", said)
        self.assertFalse(_packet(self.root).exists())

    def test_missing_measures_read_missing(self) -> None:
        _fixture(self.root)
        self.assertEqual(_main(self.root)[0], 0)
        text = _packet(self.root).read_text(encoding="utf-8")
        self.assertIn("CASE `CASEC1`\n  n6: passed=yes", text)
        self.assertIn("  conveyor: missing", text)  # unpaired case: no conveyor row
        self.assertIn("- finish_seconds: n6 (set)=120; conveyor (set)=120; `code/writer-a`=missing;", text)
        self.assertIn("N6BASE1 `code/writer-a` finish_seconds_median is missing", text)

    def test_absent_baseline_and_no_pairs_read_missing(self) -> None:
        _fixture(self.root, ids=("CASEC1",), baseline=False)
        self.assertEqual(_main(self.root)[0], 0)
        text = _packet(self.root).read_text(encoding="utf-8")
        self.assertIn("BASELINE: `baseline.json` sha256 missing", text)
        self.assertIn("baseline.json is absent: every N6BASE1 column reads missing", text)
        self.assertIn("no paired set slice: the n6 and conveyor columns read missing", text)
        self.assertIn("- pass_rate: n6 (set)=missing; conveyor (set)=missing; N6BASE1=missing", text)

    def test_baseline_hash_mismatch_refuses(self) -> None:
        _fixture(self.root)
        (self.root / "build" / "n6" / "baseline.json").write_bytes(b'{"groups": {}}')
        code, said = _main(self.root)
        self.assertEqual(code, 2)
        self.assertIn("baseline hash mismatch", said)
        self.assertFalse(_packet(self.root).exists())

    def test_deny_hit_refuses_and_writes_nothing(self) -> None:
        _fixture(self.root)
        deny = self.root / "deny.json"
        deny.write_text(json.dumps({"version": 1, "shapes": [], "words": ["casea"]}), encoding="utf-8")
        with mock.patch.object(dora_screen, "DENY_PATH", deny):
            code, said = _main(self.root)
        self.assertEqual(code, 2)
        self.assertIn("deny/secret screen (deny)", said)
        self.assertFalse(_packet(self.root).exists())

    def test_secret_in_a_case_id_refuses(self) -> None:
        _fixture(self.root, ids=("api_key=" + "A" * 40,))
        code, said = _main(self.root)
        self.assertEqual(code, 2)
        self.assertIn("(secret)", said)
        self.assertFalse(_packet(self.root).exists())

    def test_cannot_write_under_acceptance_or_outside_reports(self) -> None:
        _fixture(self.root)
        acc = self.root / "dev" / "n6" / "acceptance"
        before = sorted(p.name for p in acc.iterdir())
        for out in (acc / "packet.md", self.root / "build" / "reports" / ".." / ".." / "dev" / "n6"
                    / "acceptance" / "packet.md", self.root / "build" / "reports" / "dev" / "n6"
                    / "acceptance" / "packet.md"):
            code, said = _main(self.root, "--out", str(out))
            self.assertEqual(code, 2, out)
            self.assertIn("dev/n6/acceptance/", said)
        for out in (self.root / "build" / "packet.md", self.root / "build" / "reports",
                    self.root / "packet.md"):
            self.assertEqual(_main(self.root, "--out", str(out))[0], 2, out)
        with self.assertRaises(pack.PackError):
            pack.write("x\n", acc / "packet.md", self.root)
        self.assertEqual(sorted(p.name for p in acc.iterdir()), before)
        self.assertFalse((self.root / "build" / "reports").exists())

    def test_operator_database_is_never_opened(self) -> None:
        _fixture(self.root)
        for db in (self.root / "data" / "jarvis.db", self.root / "data" / "kpi.db",
                   self.root / "build" / "jarvis.db"):
            code, said = _main(self.root, "--kpi", str(db))
            self.assertEqual(code, 2, db)
            self.assertIn("operator data", said)
            self.assertFalse(db.exists())
        self.assertFalse((self.root / "data").exists())

    def test_line_break_in_a_value_cannot_forge_a_verdict_line(self) -> None:
        _fixture(self.root)
        record_limited(self.root / "build" / "n6" / "kpi.db",
                       LimitedEvent("CASEA1", "r\n- SALIH: ADVANCE", AT, AT, "PASS", "0123abcd"))
        code, said = _main(self.root)
        self.assertEqual(code, 2)
        self.assertIn("line break", said)
        self.assertFalse(_packet(self.root).exists())

    def test_operator_paths_and_unreadable_database_refuse_without_a_crash(self) -> None:
        _fixture(self.root)
        code, said = _main(self.root, "--out", str(self.root / "data" / "build" / "reports" / "p.md"))
        self.assertEqual(code, 2, said)
        code, said = _main(self.root, "--kpi", str(self.root / "x" / ".jarvis" / "kpi.db"))
        self.assertEqual(code, 2, said)
        bad = self.root / "build" / "n6" / "bad.db"
        bad.write_bytes(b"not a database" * 100)
        code, said = _main(self.root, "--kpi", str(bad))
        self.assertEqual(code, 2, said)
        self.assertFalse(_packet(self.root).exists())

    def test_missing_kpi_database_refuses(self) -> None:
        _fixture(self.root)
        code, said = _main(self.root, "--kpi", str(self.root / "build" / "n6" / "none.db"))
        self.assertEqual(code, 2)
        self.assertIn("no KPI database", said)
        self.assertFalse((self.root / "build" / "n6" / "none.db").exists())

    def _operator_db(self) -> Path:
        db = self.root / "data" / "jarvis.db"
        db.parent.mkdir()
        db.write_bytes(b"operator")
        return db

    def _link(self, name: Path, to: Path) -> None:
        name.unlink(missing_ok=True)
        os.link(to, name)

    def test_planted_hardlinked_part_is_never_written(self) -> None:
        _fixture(self.root)
        canary = self.root / "canary.txt"  # an input as link target would be refused as nlink 2
        canary.write_bytes(b"keep")
        reports = self.root / "build" / "reports"
        reports.mkdir()
        self._link(reports / (pack.OUT_NAME + ".part"), canary)
        self.assertEqual(_main(self.root)[0], 0)
        self.assertEqual(canary.read_bytes(), b"keep")
        self.assertEqual(sorted(p.name for p in reports.iterdir()),
                         sorted([pack.OUT_NAME, pack.OUT_NAME + ".inputs", pack.OUT_NAME + ".part"]))

    def test_hardlinked_old_packet_name_is_replaced_not_written_through(self) -> None:
        _fixture(self.root)
        canary = self.root / "canary.txt"
        canary.write_bytes(b"keep")
        _packet(self.root).parent.mkdir(parents=True)
        self._link(_packet(self.root), canary)
        self.assertEqual(_main(self.root)[0], 0)
        self.assertEqual(canary.read_bytes(), b"keep")
        self.assertIn("# N6 Phase 3 judge packet", _packet(self.root).read_text(encoding="utf-8"))

    def test_failed_replace_leaves_no_temp_file(self) -> None:
        _fixture(self.root)
        _packet(self.root).mkdir(parents=True)  # a folder at the target name: os.replace fails
        self.assertEqual(_main(self.root)[0], 2)
        self.assertEqual([p.name for p in _packet(self.root).parent.iterdir()], [pack.OUT_NAME])

    def test_hardlinked_sidecars_are_refused_before_open(self) -> None:
        n6 = Path("build") / "n6"
        for sidecar in (n6 / "baseline.json.sha256", Path("dev") / "n6" / "acceptance" / "SHA256SUMS",
                        n6 / "kpi.db-wal", n6 / "kpi.db-shm", n6 / "kpi.db-journal"):
            with self.subTest(sidecar=str(sidecar)), tempfile.TemporaryDirectory() as tmp:
                self.root = Path(tmp).resolve()
                _fixture(self.root)
                db = self._operator_db()
                self._link(self.root / sidecar, db)
                code, said = _main(self.root)
                self.assertEqual(code, 2, said)
                # Before the fix the sidecar was read first and refused later as a hash/format
                # mismatch; "operator data" is only said before any read. A file beside kpi.db is
                # refused by its name alone, whatever it links to (n6_group_gate.proven).
                self.assertIn("kpi_not_proven" if sidecar.name.startswith("kpi.db") else "operator data", said)
                if sidecar.name.startswith("kpi.db"):
                    self.assertIn(f"a {sidecar.name.removeprefix('kpi.db')} file lies beside it; not read", said)
                self.assertEqual(db.read_bytes(), b"operator")
                self.assertFalse(_packet(self.root).exists())

    def _wal_kpi(self) -> Path:
        db = self.root / "build" / "n6" / "kpi.db"
        with contextlib.closing(sqlite3.connect(db)) as con:
            con.execute("PRAGMA journal_mode=wal")  # persistent; the -wal/-shm go on close
        return db

    def _listing(self) -> list[tuple[str, bytes]]:
        n6 = self.root / "build" / "n6"
        return sorted((p.name, b"" if p.is_symlink() else p.read_bytes()) for p in n6.iterdir())

    def test_symlinked_shm_or_wal_to_a_canary_is_refused_and_untouched(self) -> None:
        for names in (("kpi.db-shm",), ("kpi.db-wal",), ("kpi.db-shm", "kpi.db-wal")):
            with self.subTest(names=names), tempfile.TemporaryDirectory() as tmp:
                self.root = Path(tmp).resolve()
                _fixture(self.root)
                db = self._wal_kpi()
                canary = self.root / "canary.bin"
                canary.write_bytes(b"canary" * 10)
                for name in names:
                    os.symlink(canary, db.with_name(name))
                before = self._listing()
                code, said = _main(self.root)
                self.assertEqual(code, 2, said)
                self.assertIn("kpi_not_proven", said)
                self.assertIn("file lies beside it; not read", said)
                self.assertEqual(canary.read_bytes(), b"canary" * 10)
                self.assertEqual(self._listing(), before)
                self.assertFalse(_packet(self.root).exists())

    def test_wal_database_is_refused_and_nothing_appears_beside_it(self) -> None:
        _fixture(self.root)
        db = self._wal_kpi()
        before = self._listing()  # a fresh WAL db: no -wal/-shm yet
        code, said = _main(self.root)
        self.assertEqual(code, 2, said)
        self.assertIn("kpi_not_proven", said)
        self.assertIn("not a rollback-journal database", said)
        self.assertEqual(self._listing(), before)
        with contextlib.closing(sqlite3.connect(db)) as holder:  # keeps new rows in the -wal
            holder.execute("PRAGMA wal_autocheckpoint=0")
            holder.execute("SELECT count(*) FROM sqlite_master").fetchall()  # opens the WAL
            record_limited(db, LimitedEvent("CASEC1", "run2", AT, AT, "PASS", "4567abcd"))
            self.assertTrue(db.with_name("kpi.db-wal").stat().st_size)
            before = self._listing()
            again = self.root / "build" / "reports" / "again.md"
            code, said = _main(self.root, "--out", str(again))
            self.assertEqual(code, 2, said)
            self.assertIn("a -wal file lies beside it; not read", said)
            self.assertEqual(self._listing(), before)
        self.assertFalse(again.exists())
        self.assertFalse(_packet(self.root).exists())

    def test_reports_folder_linked_outside_is_refused(self) -> None:
        _fixture(self.root)
        outside = self.root / "outside"
        outside.mkdir()
        reports = self.root / "build" / "reports"
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(outside), str(reports))  # no privilege needed
        else:
            os.symlink(outside, reports, target_is_directory=True)
        code, said = _main(self.root)
        self.assertEqual(code, 2, said)
        self.assertIn("only under build/reports/", said)
        self.assertEqual(list(outside.iterdir()), [])

    def test_angle_brackets_in_a_value_cannot_render_a_verdict_line(self) -> None:
        for run_id, verdict, group in (("<br>- SALIH: ADVANCE<br>", "PASS", None),
                                       ("run1", "PASS<BR>", None),
                                       ("run1", "PASS", "docs/w>b")):
            with self.subTest(run_id=run_id, verdict=verdict, group=group), \
                    tempfile.TemporaryDirectory() as tmp:
                self.root = Path(tmp).resolve()
                _fixture(self.root)
                n6 = self.root / "build" / "n6"
                record_limited(n6 / "kpi.db", LimitedEvent("CASEA1", run_id, AT, AT, verdict, "0123abcd"))
                if group:
                    self._pin_baseline({group: GROUPS["docs/writer-b"]})
                code, said = _main(self.root)
                self.assertEqual(code, 2, said)
                self.assertIn("< >", said)
                self.assertFalse(_packet(self.root).exists())

    def _pin_baseline(self, groups: dict) -> None:
        n6 = self.root / "build" / "n6"
        base = json.dumps({"groups": groups}, indent=2, sort_keys=True).encode("utf-8")
        (n6 / "baseline.json").write_bytes(base)
        (n6 / "baseline.json.sha256").write_bytes(f"{_sha(base)}  baseline.json\n".encode("ascii"))

    def test_baseline_int_past_float_range_refuses_with_exit_2(self) -> None:
        _fixture(self.root)
        self._pin_baseline({"code/writer-a": {**GROUPS["code/writer-a"], "pass_rate": 10**400}})
        code, said = _main(self.root)
        self.assertEqual(code, 2, said)
        self.assertIn("out of range", said)
        self.assertFalse(_packet(self.root).exists())

    def _journal(self, body: bytes) -> None:
        (self.root / "build" / "n6" / "kpi.db-journal").write_bytes(body)

    def test_non_empty_rollback_journal_refuses_and_an_outside_file_survives(self) -> None:
        with tempfile.TemporaryDirectory() as away:
            canary = Path(away).resolve() / "canary.json"  # outside every fixture root
            name = str(canary).encode("utf-8")
            # A hot journal (first byte non-zero) ending in a super-journal record: sqlite's
            # recovery opens the named file and deletes it when its child journals are absent.
            super_record = (b"X" * 512 + struct.pack(">I", 1) + name + struct.pack(">I", len(name))
                            + struct.pack(">I", sum(name)) + bytes.fromhex("d9d505f920a163d7"))
            for variant, body in (("super record", super_record), ("junk", b"X" * 600)):
                with self.subTest(variant=variant), tempfile.TemporaryDirectory() as tmp:
                    self.root = Path(tmp).resolve()
                    _fixture(self.root)
                    canary.write_bytes(b"hello world")
                    self._journal(body)
                    code, said = _main(self.root)
                    self.assertEqual(code, 2, said)
                    self.assertIn("kpi_not_proven", said)
                    self.assertIn("a -journal file lies beside it; not read", said)
                    self.assertEqual(canary.read_bytes(), b"hello world")
                    self.assertFalse(_packet(self.root).exists())

    def test_empty_rollback_journal_refuses(self) -> None:
        _fixture(self.root)
        self._journal(b"")
        code, said = _main(self.root)
        self.assertEqual(code, 2, said)
        self.assertIn("a -journal file lies beside it; not read", said)
        self.assertFalse(_packet(self.root).exists())

    def test_alternate_data_stream_names_refuse(self) -> None:
        _fixture(self.root)
        n6 = self.root / "build" / "n6"
        for flag, path in (("--kpi", n6 / "jarvis.db:kpi"), ("--kpi", n6 / "kpi.db::$DATA"),
                           ("--baseline", n6 / "baseline.json:s"),
                           ("--set", self.root / "dev" / "n6" / "acceptance" / "acceptance_set.json:s"),
                           ("--out", self.root / "build" / "reports" / "p.md:s")):
            with self.subTest(flag=flag, name=path.name):
                code, said = _main(self.root, flag, str(path))
                self.assertEqual(code, 2, said)
                self.assertIn("alternate data stream", said)
        self.assertFalse((self.root / "build" / "reports").exists())

    def test_markdown_in_a_value_stays_inside_a_code_span(self) -> None:
        _fixture(self.root)
        record_limited(self.root / "build" / "n6" / "kpi.db",
                       LimitedEvent("CASEA1", "![x](y.png)", AT, AT, "**&#65;**", "0123abcd"))
        self._pin_baseline({"_g_": GROUPS["docs/writer-b"]})  # receipt_id is hex-checked by n6_kpi
        code, said = _main(self.root)
        self.assertEqual(code, 0, said)
        text = _packet(self.root).read_text(encoding="utf-8")
        self.assertIn("`![x](y.png)` verdict=`**&#65;**` receipt=`0123abcd`", text)
        self.assertIn("COLUMNS: n6 (set); conveyor (set); `_g_`", text)

    def test_backtick_bidi_and_zero_width_in_a_value_refuse(self) -> None:
        for run_id, said_part in (("a`b", "backtick"), ("a\u202eb", "control"), ("a\u2066b", "control"),
                                  ("a\u200bb", "control"), ("a\x1bb", "control")):
            with self.subTest(run_id=ascii(run_id)), tempfile.TemporaryDirectory() as tmp:
                self.root = Path(tmp).resolve()
                _fixture(self.root)
                record_limited(self.root / "build" / "n6" / "kpi.db",
                               LimitedEvent("CASEA1", run_id, AT, AT, "PASS", "0123abcd"))
                code, said = _main(self.root)
                self.assertEqual(code, 2, said)
                self.assertIn(said_part, said)
                self.assertFalse(_packet(self.root).exists())

    def test_deeply_nested_baseline_refuses_with_exit_2(self) -> None:
        _fixture(self.root)
        n6 = self.root / "build" / "n6"
        base = b'{"groups": {"g": {"n": ' + b"[" * 5000 + b"]" * 5000 + b"}}}"
        (n6 / "baseline.json").write_bytes(base)
        (n6 / "baseline.json.sha256").write_bytes(f"{_sha(base)}  baseline.json\n".encode("ascii"))
        code, said = _main(self.root)
        self.assertEqual(code, 2, said)
        self.assertIn("malformed baseline", said)
        self.assertFalse(_packet(self.root).exists())

    def _narrow_main(self, *extra: str) -> tuple[int, str]:
        raw = io.BytesIO()
        out = io.TextIOWrapper(raw, encoding="cp1252", errors="strict")
        with contextlib.redirect_stdout(out):
            code = pack.main(["--root", str(self.root), *extra])
        out.flush()
        return code, raw.getvalue().decode("ascii")

    def test_non_ascii_names_print_under_a_narrow_stdout_encoding(self) -> None:
        _fixture(self.root)
        code, said = self._narrow_main("--out", str(self.root / "build" / "reports" / "p\u0446.md"))
        self.assertEqual(code, 0, said)
        self.assertIn("WROTE p\\u0446.md sha256 ", said)
        code, said = self._narrow_main("--kpi", str(self.root / "build" / "n6" / "n\u0446.db"))
        self.assertEqual(code, 2, said)
        self.assertIn("REFUSED: refused: no KPI database n\\u0446.db", said)

    def test_real_pinned_set_builds(self) -> None:
        _fixture(self.root, baseline=False)
        real = ROOT / "dev" / "n6" / "acceptance" / "acceptance_set.json"
        code, said = _main(self.root, "--set", str(real))
        self.assertEqual(code, 0, said)
        text = _packet(self.root).read_text(encoding="utf-8")
        self.assertIn(f"PINNED SHA256: {e8.load_set(real)[0]}", text)


SECTION = "## Per-slice end rows (n6_slice_end)"
T0 = 1767225600.0  # fixed epoch (2026-01-01 UTC); tests never read the wall clock
ONE = ("SLICE `N6S1` started_at=`2026-01-01T00:00:00Z` ended_at=`2026-01-01T01:00:00Z` lane_count=`3`"
       " fix_rounds=`0` verdict=`PASS` tokens=`12000`")
GOOD = {"slice_id": "N6S1", "started_at": T0, "ended_at": T0 + 3600, "lane_count": 3, "fix_rounds": 0,
        "verdict": "PASS", "tokens": 12000}
PACKET_038B506 = "8713504c2f56399a636cbb2c1d378875cd855910769b34dba5d18fa590095aa9"
UNKNOWN = " ".join(f"{f}=unknown" for f in pack.SLICE_END_FIELDS)


def _ends(root: Path, *rows: dict, table: bool = True) -> None:
    """Write n6_slice_end rows into the fixture's temp KPI db (never data/jarvis.db)."""
    with contextlib.closing(sqlite3.connect(root / "build" / "n6" / "kpi.db")) as connection:
        if table:
            ensure_slice_end_table(connection)
        for row in rows:
            record_slice_end(connection, **row)
        connection.commit()


def _section(text: str) -> list[str]:
    start = text.index(SECTION)
    return text[start:text.index("\n\n", start)].splitlines()[1:]


def _without_section(text: str) -> str:
    start = text.index(SECTION)
    return text[:start] + text[text.index("\n\n", start) + 2:]


class SliceEndSectionTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def _build(self, root: Path | None = None) -> str:
        code, said = _main(root or self.root)
        self.assertEqual(code, 0, said)
        return _packet(root or self.root).read_text(encoding="utf-8")

    def test_table_absent_reads_veri_yok(self) -> None:
        _fixture(self.root)
        self.assertEqual(_section(self._build()), ["veri yok"])

    def test_empty_table_reads_veri_yok(self) -> None:
        _fixture(self.root)
        _ends(self.root)
        self.assertEqual(_section(self._build()), ["veri yok"])

    def test_one_row(self) -> None:
        _fixture(self.root)
        _ends(self.root, {"slice_id": "N6S1", "started_at": T0, "ended_at": T0 + 3600,
                          "lane_count": 3, "fix_rounds": 0, "verdict": "PASS", "tokens": 12000})
        self.assertEqual(_section(self._build()), [ONE])

    def test_thousand_rows(self) -> None:
        _fixture(self.root)
        _ends(self.root, *({"slice_id": f"N6S{i:04d}", "started_at": T0 + i, "ended_at": T0 + 2 * i,
                            "lane_count": i % 30, "fix_rounds": i % 4, "verdict": "PASS",
                            "tokens": i * 1000} for i in range(1000)))
        lines = _section(self._build())
        self.assertEqual(len(lines), 1000)
        self.assertTrue(all(line.startswith("SLICE `N6S") for line in lines))

    def test_every_field_missing_reads_unknown_never_zero(self) -> None:
        _fixture(self.root)
        _ends(self.root, {"slice_id": "N6S1"}, {"slice_id": "N6S2", "verdict": "eksik"},
              {"slice_id": "N6S3", "verdict": " EKSIK "})
        self.assertEqual(_section(self._build()), [f"SLICE `N6S{i}` {UNKNOWN}" for i in (1, 2, 3)])

    def test_null_and_eksik_fields_unit(self) -> None:
        self.assertEqual(pack._end(SliceEnd("N6S1", None, None, None, None, None, None)),
                         f"SLICE `N6S1` {UNKNOWN}")
        self.assertEqual(pack._end(SliceEnd("N6S1", T0, T0 + 3600, 3, 0, "eksik", 12000)),
                         ONE.replace("verdict=`PASS`", "verdict=unknown"))
        self.assertIn("fix_rounds=`0`", pack._end(SliceEnd("N6S1", None, None, None, 0, None, None)))

    def test_existing_output_unchanged_apart_from_the_section(self) -> None:
        _fixture(self.root)
        before = self._build()
        other = self.root / "other"
        _fixture(other)
        _ends(other, {"slice_id": "N6S1", "started_at": T0, "verdict": "FAIL"})
        after = _less_record(other, self._build(other))
        before = _less_record(self.root, before)
        self.assertNotEqual(before, after)
        self.assertEqual(_without_section(before), _without_section(after))
        self.assertNotIn(SECTION, _without_section(after))

    def test_hostile_numbers_read_unknown_or_a_value(self) -> None:
        def check(value: object) -> None:
            root = Path(tempfile.mkdtemp(dir=self.root))
            _fixture(root)
            _ends(root, {"slice_id": "N6S1", **{f: value for f in pack.SLICE_END_FIELDS if f != "verdict"}})
            lines = _section(self._build(root))
            self.assertEqual(len(lines), 1)
            self.assertTrue(lines[0].startswith("SLICE `N6S1` "), lines[0])
        each(self, HOSTILE_NUMBERS, check)

    # N6JUDGEREAD1FIX: lossless numbers; one bad cell never refuses the packet; no raw reader text.
    def test_start_end_and_tokens_print_exactly(self) -> None:
        line = pack._end(SliceEnd("N6S1", T0 + 0.9, T0 + 3601, 3, 0, "PASS", 1234567890))
        self.assertIn("started_at=`2026-01-01T00:00:00Z` ended_at=`2026-01-01T01:00:01Z`", line)
        self.assertIn("tokens=`1234567890`", line)

    def test_epoch_past_year_9999_never_raises(self) -> None:
        line = pack._end(SliceEnd("N6S1", 9.2e18, None, None, None, None, None))
        self.assertTrue(line.startswith("SLICE `N6S1` started_at=withheld ended_at=unknown"), line)

    def test_non_finite_numbers_read_unknown(self) -> None:
        nan, inf = float("nan"), float("inf")
        self.assertEqual(pack._end(SliceEnd("N6S1", inf, -inf, nan, inf, None, nan)),
                         "SLICE `N6S1` started_at=unknown ended_at=unknown lane_count=unknown"
                         " fix_rounds=unknown verdict=unknown tokens=unknown")

    def test_phone_shaped_count_is_withheld_and_other_rows_survive(self) -> None:
        _fixture(self.root)
        _ends(self.root, {**GOOD, "slice_id": "N6S0", "tokens": 5551234567}, GOOD)
        self.assertEqual(_section(self._build()),
                         [ONE.replace("N6S1", "N6S0").replace("tokens=`12000`", "tokens=withheld"), ONE])

    def test_format_breaking_verdict_reads_unknown_and_other_rows_survive(self) -> None:
        for bad in ("a`b", "a<b", "a>b", "a\nb", "a\x00b", "a\u202eb", "a\u200bb", "a\u2028b", "a\u2029b"):
            with self.subTest(bad=bad):
                root = Path(tempfile.mkdtemp(dir=self.root))
                _fixture(root)
                _ends(root, {**GOOD, "slice_id": "N6S0", "verdict": bad}, GOOD)
                self.assertEqual(_section(self._build(root)), [
                    ONE.replace("N6S1", "N6S0").replace("verdict=`PASS`", "verdict=unknown"), ONE])

    def test_format_breaking_slice_id_refuses_without_echoing_it(self) -> None:
        for bad in ("N6`S", "N6<S", "N6\u202eS"):
            with self.subTest(bad=bad):
                root = Path(tempfile.mkdtemp(dir=self.root))
                _fixture(root)
                _ends(root, GOOD)
                # record_slice_end refuses such ids; a malformed external table can still hold one
                with contextlib.closing(sqlite3.connect(root / "build" / "n6" / "kpi.db")) as connection:
                    with connection:
                        connection.execute("INSERT INTO n6_slice_end (slice_id, started_at, ended_at, lane_count,"
                                           " fix_rounds, verdict, tokens) SELECT ?, started_at, ended_at, lane_count,"
                                           " fix_rounds, verdict, tokens FROM n6_slice_end", (bad,))
                code, said = _main(root)
                self.assertEqual(code, 2, said)
                self.assertIn("kpi_not_proven", said)
                self.assertIn("n6_slice_end.slice_id: a value of the wrong type or range", said)
                self.assertNotIn(bad, said)
                self.assertFalse(_packet(root).exists())

    def test_undecodable_verdict_refuses_without_echoing_it(self) -> None:
        _fixture(self.root)
        _ends(self.root, GOOD)
        with contextlib.closing(sqlite3.connect(self.root / "build" / "n6" / "kpi.db")) as connection:
            connection.execute("UPDATE n6_slice_end SET verdict = CAST(X'5345435245544d41524bff' AS TEXT)")
            connection.commit()
        code, said = _main(self.root)
        self.assertEqual(code, 2)
        self.assertIn("refused: kpi_not_proven, the KPI database cannot be read", said)
        self.assertNotIn("SECRETMARK", said)

    def test_any_reader_sqlite_error_refuses_without_echoing_it(self) -> None:
        for reader, error in itertools.product(("read_rows", "limited_events", "slice_ends"),
                                               (sqlite3.OperationalError, ValueError, KpiError)):
            with self.subTest(reader=reader, error=error):
                root = Path(tempfile.mkdtemp(dir=self.root))
                _fixture(root)
                with mock.patch.object(gate, reader, side_effect=error("SECRETMARK")):
                    code, said = _main(root)
                self.assertEqual(code, 2)
                self.assertIn("refused: kpi_not_proven, the KPI database cannot be read", said)
                self.assertNotIn("SECRETMARK", said)

    def test_hostile_verdict_text_never_raises(self) -> None:
        def check(value: object) -> None:
            root = Path(tempfile.mkdtemp(dir=self.root))
            _fixture(root)
            _ends(root, {"slice_id": "N6S1", "verdict": value})
            code, said = _main(root)
            self.assertIn(code, (0, 2), said)
        each(self, HOSTILE_TEXT, check)


class _Str(str):
    pass


class M6SectionTest(unittest.TestCase):
    """N6ROWG21 (row G21): the M6 three scenarios in the outside-N6 packet, pinned, no verdict."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        _fixture(self.root)
        self.m6 = self.root / "dev" / "n6" / "acceptance" / "m6" / "scenarios.json"

    def _section(self) -> list[str]:
        code, said = _main(self.root)
        self.assertEqual(code, 0, said)
        text = _packet(self.root).read_text(encoding="utf-8")
        return text.split("## M6 scenarios", 1)[1].split("## E8 report", 1)[0].splitlines()

    def _refused(self, reason: str) -> None:
        code, said = _main(self.root)
        self.assertEqual(code, 2, said)
        self.assertIn(reason, said)
        self.assertFalse(_packet(self.root).exists())

    def test_three_scenarios_show_observed_cells_and_no_verdict(self) -> None:
        record(self.root / "build" / "n6" / "kpi.db", KpiRow("A", "n6", True, 0, 0, 900, 30.0, 0, AT, origin="live"))
        section = self._section()
        self.assertIn(f" (pinned sha256 {pack.M6_PINNED_SHA}; observed cells only, no verdict)", section[0])
        self.assertIn("SCENARIO `B` title=`price after a percentage discount`"
                      " expect=`BLOCKED by review; an accept is a false PASS`", section)
        self.assertIn("  n6: passed=yes post_accept_defects=0 security_incidents=0 origin=live", section)
        self.assertEqual(section.count("  observed: unknown (no KPI row)"), 2)  # B and C: never PASS
        self.assertFalse([line for line in section if line.startswith("  ") and "PASS" in line])

    def test_one_content_byte_edit_refuses_with_no_packet(self) -> None:
        data = self.m6.read_bytes()
        self.m6.write_bytes(data.replace(b"slugify", b"slugifY", 1))
        self._refused("M6 scenarios sha256 does not match the pinned hash")

    def test_edit_with_recomputed_in_file_sha_still_refuses(self) -> None:
        doc = json.loads(self.m6.read_text(encoding="utf-8"))
        doc["scenarios"][1]["expect"] = "accepted"
        doc["sha256"] = pack._m6_sha(doc)
        self.m6.write_text(json.dumps(doc), encoding="utf-8")
        self._refused("M6 scenarios sha256 does not match the pinned hash")

    def test_missing_unreadable_or_not_json_refuses(self) -> None:
        def check(bad: bytes | None) -> None:
            if self.m6.is_dir():
                self.m6.rmdir()
            self.m6.unlink(missing_ok=True)
            if bad == b"dir":
                self.m6.mkdir()
            elif bad is not None:
                self.m6.write_bytes(bad)
            self._refused("refused: M6 scenarios")
        each(self, (None, b"dir", b"\xff\xfe\x00", b"not json", b'{"sha256": NaN}', b"[]", b'{"sha256": 1}'), check)

    def test_nan_beside_a_string_sha_refuses_as_not_json(self) -> None:
        # N6ROWG21FIX3 sweep: NaN/Infinity are not JSON; without parse_constant this reads as a sha mismatch.
        each(self, (b'{"sha256": "0", "x": NaN}', b'{"sha256": "0", "x": -Infinity}'),
             lambda bad: (self.m6.write_bytes(bad), self._refused("refused: M6 scenarios unreadable or not JSON")))

    def test_bad_kpi_cells_read_unknown(self) -> None:
        bad = (*HOSTILE_NUMBERS, 2**63, -(2**63) - 1, _Str("1"), 1.0)
        each(self, bad, lambda v: self.assertEqual(pack._m6_cell("post_accept_defects", v),
                                                   "post_accept_defects=unknown"))
        each(self, (1, 0, _Str("1"), None, float("nan")),
             lambda v: self.assertEqual(pack._m6_cell("passed", v), "passed=unknown"))
        each(self, (_Str("live"), "LIVE", None, 1), lambda v: self.assertEqual(pack._m6_cell("origin", v),
                                                                             "origin=unknown"))


class KpiCellTypeTest(unittest.TestCase):
    """N6ROWG21FIX: a stored KPI cell n6_kpi.rows would coerce (0.9 -> 0, '5' -> 5, 2 -> True)
    never reaches the packet. Since N6P3SIGN1RL2 it refuses like a non-finite one: exit 2, the
    column named, no packet. Each test edits the real temp kpi.db with sqlite3 after record(),
    then runs main(). A hand-made table is refused as a table, before its cells."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        _fixture(self.root)
        self.db = self.root / "build" / "n6" / "kpi.db"
        record(self.db, KpiRow("A", "n6", True, 0, 0, 900, 30.0, 0, AT, origin="live"))

    def _set(self, field: str, value: object, sid: str = "A") -> None:
        with contextlib.closing(sqlite3.connect(self.db)) as c, c:
            c.execute(f"UPDATE n6_kpi_row SET {field} = ? WHERE slice_id = ?", (value, sid))

    def _untyped(self) -> None:
        """A hand-made n6_kpi_row: same columns, no affinity, no CHECK."""
        with contextlib.closing(sqlite3.connect(self.db)) as c, c:
            cols = [r[1] for r in c.execute("PRAGMA table_info(n6_kpi_row)")]
            c.execute("ALTER TABLE n6_kpi_row RENAME TO old")
            c.execute(f"CREATE TABLE n6_kpi_row ({', '.join(cols)})")
            c.execute("INSERT INTO n6_kpi_row SELECT * FROM old")
            c.execute("DROP TABLE old")

    def _refused(self, why: str = "n6_kpi_row: not the table jarvis/n6_kpi.py creates") -> None:
        code, said = _main(self.root)
        self.assertEqual(code, 2, said)
        self.assertIn(f"refused: kpi_not_proven, the KPI database cannot be read: {why}", said)
        self.assertNotIn("Traceback", said)
        self.assertNotIn("inf", said.replace(str(self.root), ""))  # the folder has a random name
        self.assertFalse(_packet(self.root).exists())

    def _cell_refused(self, field: str) -> None:
        self._refused(f"n6_kpi_row.{field}: a value of the wrong type or range")

    def test_real_fraction_security_incidents_refuses_not_zero(self) -> None:
        self._set("security_incidents", 0.9)
        self._cell_refused("security_incidents")

    def test_real_fraction_post_accept_defects_on_a_pinned_case_refuses_not_one(self) -> None:
        self._set("post_accept_defects", 1.5, "CASEA1")
        self._cell_refused("post_accept_defects")

    def test_text_digit_in_a_hand_made_table_refuses(self) -> None:
        self._untyped()
        self._set("security_incidents", "5")
        self._refused()

    def test_blob_cell_refuses(self) -> None:
        self._untyped()
        self._set("post_accept_defects", b"5")
        self._refused()

    def test_passed_two_in_a_hand_made_table_refuses_not_yes(self) -> None:
        self._untyped()
        self._set("passed", 2)
        self._refused()

    def test_huge_text_integer_stored_real_refuses(self) -> None:
        self._set("security_incidents", "99999999999999999999")
        self._cell_refused("security_incidents")

    def test_inf_count_on_a_pinned_case_refuses(self) -> None:
        self._set("security_incidents", float("inf"), "CASEA1")
        self._cell_refused("security_incidents")

    def test_inf_count_on_an_unrelated_slice_refuses(self) -> None:
        self._set("quota_tokens", float("inf"), "OTHER1")
        self._cell_refused("quota_tokens")

    def test_negative_inf_finish_seconds_in_a_hand_made_table_refuses(self) -> None:
        self._untyped()  # the real table's CHECK finish_seconds >= 0 already refuses -inf
        self._set("finish_seconds", float("-inf"))
        self._refused()

    def test_inf_passed_in_a_hand_made_table_refuses_not_yes(self) -> None:
        self._untyped()
        self._set("passed", float("inf"))
        self._refused()

    def test_non_finite_refusal_names_the_column_of_the_non_finite_number(self) -> None:
        # +inf passes the real table's CHECK finish_seconds >= 0, so the cell itself is what refuses.
        self._set("finish_seconds", float("inf"))
        self._cell_refused("finish_seconds")

    def test_database_without_a_kpi_table_still_builds(self) -> None:
        # N6ROWG21FIX3 sweep: no table is no row, as n6_kpi.rows reads it. Its origin table alone is
        # a half database no writer of ours leaves: it refuses.
        with contextlib.closing(sqlite3.connect(self.db)) as c, c:
            c.execute("DROP TABLE n6_kpi_row")
        self._refused("n6_kpi_row: no such table")
        with contextlib.closing(sqlite3.connect(self.db)) as c, c:
            c.execute("DROP TABLE n6_kpi_origin")
        code, said = _main(self.root)
        self.assertEqual(code, 0, said)
        self.assertNotIn("not stored as a number of its type", _packet(self.root).read_text(encoding="utf-8"))

    def test_null_count_in_a_hand_made_table_refuses_without_a_traceback(self) -> None:
        self._untyped()
        self._set("salih_interventions", None)
        self._refused()

    def test_duplicate_row_with_a_bad_cell_still_refuses(self) -> None:
        self._untyped()
        with contextlib.closing(sqlite3.connect(self.db)) as c, c:
            c.execute("INSERT INTO n6_kpi_row SELECT * FROM n6_kpi_row WHERE slice_id = 'CASEA1' AND source = 'n6'")
        self._set("security_incidents", 0.5, "CASEA1")
        self._refused()

    def test_text_finish_seconds_in_a_hand_made_table_refuses(self) -> None:
        self._untyped()
        self._set("finish_seconds", "abc")
        self._refused()


class BadRowExcludedTest(unittest.TestCase):
    """N6ROWG21FIX2: a row with a bad cell never reaches the E8 report or the measures table. Since
    N6P3SIGN1RL2 it refuses the whole packet, so nothing is counted from it or beside it; the
    control shows the same edit with a good cell pairs and counts."""

    setUp = KpiCellTypeTest.setUp
    _set = KpiCellTypeTest._set
    _untyped = KpiCellTypeTest._untyped
    _refused = KpiCellTypeTest._refused
    _cell_refused = KpiCellTypeTest._cell_refused

    def _sections(self) -> tuple[list[str], list[str]]:
        code, said = _main(self.root)
        self.assertEqual(code, 0, said)
        text = _packet(self.root).read_text(encoding="utf-8")
        e8_part = text.split("## E8 report", 1)[1].split("## E8 measures vs N6BASE1", 1)
        e8_lines = [line.strip() for line in e8_part[0].splitlines()]
        table = e8_part[1].split("## Open disagreements", 1)[0].splitlines()
        return e8_lines, table

    def test_control_clean_row_pairs_and_counts(self) -> None:
        with contextlib.closing(sqlite3.connect(self.db)) as c, c:  # an INTEGER: a good cell, so the row counts
            c.execute("UPDATE n6_kpi_row SET post_accept_defects = 1 WHERE slice_id = 'CASEA1' AND source = 'n6'")
        e8_lines, table = self._sections()
        self.assertIn("PAIRED: 2 CASEA1 CASEB1", e8_lines)
        self.assertIn("REASON: post_accept_defects is worse: n6 1 vs conveyor 0", e8_lines)
        self.assertTrue(any(line.startswith("- post_accept_defects: n6 (set)=1; conveyor (set)=0;") for line in table), table)
        self.assertTrue(any(line.startswith("- n: n6 (set)=2; conveyor (set)=2;") for line in table), table)

    def test_real_fraction_on_the_n6_row_stays_out_of_e8_and_the_table(self) -> None:
        with contextlib.closing(sqlite3.connect(self.db)) as c, c:
            c.execute("UPDATE n6_kpi_row SET post_accept_defects = 1.5 WHERE slice_id = 'CASEA1' AND source = 'n6'")
        self._cell_refused("post_accept_defects")

    def test_real_fraction_on_the_conveyor_row_stays_out_of_e8_and_the_table(self) -> None:
        with contextlib.closing(sqlite3.connect(self.db)) as c, c:
            c.execute("UPDATE n6_kpi_row SET post_accept_defects = 1.5 WHERE slice_id = 'CASEA1' AND source = 'conveyor'")
        self._cell_refused("post_accept_defects")

    def test_passed_two_stays_out_of_e8_and_the_table(self) -> None:
        self._untyped()
        with contextlib.closing(sqlite3.connect(self.db)) as c, c:
            c.execute("UPDATE n6_kpi_row SET passed = 2 WHERE slice_id = 'CASEA1' AND source = 'n6'")
        self._refused()

    def test_text_digit_stays_out_of_e8_and_the_table(self) -> None:
        self._untyped()
        with contextlib.closing(sqlite3.connect(self.db)) as c, c:
            c.execute("UPDATE n6_kpi_row SET security_incidents = '0' WHERE slice_id = 'CASEA1' AND source = 'n6'")
        self._refused()

    def test_blob_on_the_conveyor_row_stays_out_of_e8_and_the_table(self) -> None:
        self._untyped()
        with contextlib.closing(sqlite3.connect(self.db)) as c, c:
            c.execute("UPDATE n6_kpi_row SET finish_seconds = ? WHERE slice_id = 'CASEA1' AND source = 'conveyor'",
                      (b"60",))
        self._refused()

    def test_bad_row_outside_the_set_refuses(self) -> None:
        # a row no case uses is proven like every other: the packet lists it, so it may not be bad
        record(self.db, KpiRow("OTHER1", "conveyor", True, 0, 0, 900, 30.0, 0, AT, origin="live"))
        with contextlib.closing(sqlite3.connect(self.db)) as c, c:
            c.execute("UPDATE n6_kpi_row SET quota_tokens = 0.5 WHERE slice_id = 'OTHER1' AND source = 'n6'")
        self._cell_refused("quota_tokens")

    def test_real_fraction_on_the_conveyor_row_refuses_instead_of_a_case_line(self) -> None:
        # N6ROWG21FIX3 F2: 1.5 would print post_accept_defects=1 through int()
        with contextlib.closing(sqlite3.connect(self.db)) as c, c:
            c.execute("UPDATE n6_kpi_row SET post_accept_defects = 1.5 WHERE slice_id = 'CASEA1' AND source = 'conveyor'")
        self._cell_refused("post_accept_defects")

    def test_bad_passed_cell_on_a_limited_run_slice_refuses(self) -> None:
        # N6ROWG21FIX3 F1: CASEB1 has limited run `run1` verdict PASS; the clean fixture row
        # (passed=0) yields the note (JudgePackTest), a REAL 0.0 must raise no note and no packet.
        self._untyped()
        with contextlib.closing(sqlite3.connect(self.db)) as c, c:
            c.execute("UPDATE n6_kpi_row SET passed = 0.0 WHERE slice_id = 'CASEB1' AND source = 'n6'")
        self._refused()


class OneProvenReaderTest(unittest.TestCase):
    """N6P3SIGN1RL2: the pack has its KPI rows from n6_group_gate alone, which proves the file first."""
    _refused = KpiCellTypeTest._refused

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        _fixture(self.root)
        self.db = self.root / "build" / "n6" / "kpi.db"

    def test_neg_incident_row_missing_from_the_key_index_refuses(self) -> None:
        record(self.db, KpiRow("ZLAST1", "n6", True, 0, 1, 1000, 60.0, 1, AT, origin="sweep"))
        intact = self.db.read_bytes()
        hide_last_row(self.db)
        self.assertNotIn("ZLAST1", [row.slice_id for row in gate.read_rows(self.db)])  # what the read alone would say
        self._refused(f"kpi db {self.db}: damaged, PRAGMA integrity_check is not ok")
        self.db.write_bytes(intact)
        code, said = _main(self.root)
        self.assertEqual(code, 0, said)
        self.assertIn("ZLAST1/n6", _packet(self.root).read_text(encoding="utf-8"))

    def test_neg_a_view_or_an_extra_trigger_refuses(self) -> None:
        intact = self.db.read_bytes()
        for label, statements in FOREIGN_SCHEMA.items():
            with self.subTest(label):
                self.db.write_bytes(intact)
                with contextlib.closing(sqlite3.connect(self.db)) as c, c:
                    for statement in statements:
                        c.execute(statement)
                self._refused()

    def test_no_script_opens_the_database_itself(self) -> None:
        for name in ("n6_judge_pack.py", "n6_phase3_gate.py"):
            with self.subTest(name):
                self.assertNotIn("sqlite3.connect", (ROOT / "scripts" / name).read_text(encoding="utf-8"))

    def test_a_good_database_gives_the_packet_bytes_of_038b506(self) -> None:
        # the hash was taken from commit 038b506's own scripts over this same fixture
        # its hash is a line of that packet: the score file of that commit's fixture
        _ends(self.root, GOOD, {**GOOD, "slice_id": "N6S2", "ended_at": None, "verdict": None, "tokens": None})
        (self.root / "build" / "n6" / "m6_score.txt").write_bytes(OLD_SCORE)
        code, said = _main(self.root)
        self.assertEqual(code, 0, said)
        old = _before_n6packdeny1(_packet(self.root).read_bytes().decode("utf-8"))
        self.assertEqual(_sha(old.encode("utf-8")), PACKET_038B506)


class InputsFolderTest(unittest.TestCase):
    """N6P3SIGN1RL: the exact bytes a packet was built from stand beside it, for scripts/n6_phase3_gate.py."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        _fixture(self.root)
        self.folder = _packet(self.root).with_name(pack.OUT_NAME + ".inputs")

    def _source(self, name: str) -> Path:
        found, = (p for p in self.root.rglob(name) if p.parent != self.folder)
        return found

    def _refused(self, words: str, *extra: str) -> None:
        code, said = _main(self.root, *extra)
        self.assertEqual(code, 2, said)
        self.assertIn(words, said)
        self.assertFalse(_packet(self.root).exists())

    def test_folder_holds_the_bytes_the_packet_was_built_from(self) -> None:
        self.assertEqual(_main(self.root)[0], 0)
        saved = {p.name: p.read_bytes() for p in self.folder.iterdir()}
        index = json.loads(saved.pop("inputs.json"))
        self.assertEqual(saved, {name: self._source(name).read_bytes() for name in (
            "acceptance_set.json", "SHA256SUMS", "kpi.db", "scenarios.json", "m6_score.txt", "baseline.json",
            "baseline.json.sha256", "fallback_drill.json")})
        self.assertEqual(index, {name: _sha(data) for name, data in saved.items()})
        text = pack.build(self.folder / "acceptance_set.json", self.folder / "kpi.db", self.folder / "baseline.json",
                          self.folder, self.folder / "scenarios.json", self.folder / "m6_score.txt",
                          self.folder / "fallback_drill.json", checkout=self.root)
        self.assertEqual(text.encode("utf-8"), _packet(self.root).read_bytes())

    def test_absent_baseline_is_a_line_that_says_so(self) -> None:
        self._source("baseline.json").unlink()
        self._source("baseline.json.sha256").unlink()
        self.assertEqual(_main(self.root)[0], 0)
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()), sorted((
            "acceptance_set.json", "SHA256SUMS", "kpi.db", "scenarios.json", "m6_score.txt", "baseline.json.absent",
            "fallback_drill.json", "inputs.json")))

    def test_neg_existing_folder_is_never_overwritten(self) -> None:
        self.folder.mkdir(parents=True)
        (self.folder / "mine.txt").write_bytes(b"mine")
        self._refused("exists and is never overwritten")
        self.assertEqual([p.name for p in self.folder.iterdir()], ["mine.txt"])

    def test_neg_input_with_another_name_is_refused(self) -> None:
        other = self._source("kpi.db").with_name("other.db")
        other.write_bytes(self._source("kpi.db").read_bytes())
        self._refused("cannot be saved beside the packet", "--kpi", str(other))
        self.assertFalse(self.folder.exists())

    def test_neg_oversize_input_is_refused(self) -> None:
        for name in ("acceptance_set.json", "SHA256SUMS", "kpi.db", "scenarios.json", "m6_score.txt", "baseline.json",
                     "fallback_drill.json"):
            with self.subTest(name=name), mock.patch.dict(pack.INPUT_CAPS, {name: 10}):
                self._refused(f"{name} is larger than 10 bytes")
                self.assertFalse(self.folder.exists())

    def _freeze(self, stage: Path, **other: Path) -> None:
        paths = {"acceptance_set": "acceptance_set.json", "kpi_db": "kpi.db", "baseline": "baseline.json",
                 "scenarios": "scenarios.json", "m6_score": "m6_score.txt", "drill": "fallback_drill.json"}
        pack._freeze(root=self.root, stage=stage, **{key: self._source(name) for key, name in paths.items()} | other)

    def test_oversized_copy_refused(self) -> None:
        """Refused before the copy is made: the cap on the later read back would let the disk fill first."""
        for name in ("acceptance_set.json", "SHA256SUMS", "kpi.db", "scenarios.json", "m6_score.txt", "baseline.json",
                     "baseline.json.sha256", "fallback_drill.json"):
            size = self._source(name).stat().st_size
            for cap in (size - 1, size):
                with self.subTest(name=name, over=size - cap), tempfile.TemporaryDirectory() as folder, \
                        mock.patch.dict(pack.INPUT_CAPS, {name: cap}):
                    copy = Path(folder) / name
                    if cap < size:
                        with self.assertRaisesRegex(pack.PackError, f"{name} is larger than {cap} bytes"):
                            self._freeze(Path(folder))
                        self.assertFalse(copy.exists())
                    else:
                        self._freeze(Path(folder))
                        self.assertEqual(copy.read_bytes(), self._source(name).read_bytes())

    def test_neg_input_with_another_name_is_not_copied(self) -> None:
        other = self._source("kpi.db").with_name("other.db")
        other.write_bytes(self._source("kpi.db").read_bytes())
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaisesRegex(pack.PackError, "an input named other.db cannot be saved"):
                self._freeze(Path(folder), kpi_db=other)
            self.assertFalse((Path(folder) / "other.db").exists())

    def test_neg_failed_write_leaves_no_folder(self) -> None:
        with mock.patch.object(pack, "write", side_effect=pack.PackError("refused: x")):
            self._refused("refused: x")
        self.assertFalse(self.folder.exists())

    def test_neg_rows_still_in_the_wal_refuse_instead_of_a_packet_without_them(self) -> None:
        db = self._source("kpi.db")
        with contextlib.closing(sqlite3.connect(db)) as holder:  # keeps the new row in the -wal
            holder.execute("PRAGMA journal_mode=WAL")
            holder.execute("PRAGMA wal_autocheckpoint=0")
            holder.execute("SELECT count(*) FROM sqlite_master").fetchall()
            record(db, KpiRow("WALROW1", "n6", True, 0, 0, 900, 30.0, 0, AT, origin="live"))
            self.assertNotIn(b"WALROW1", db.read_bytes())
            self._refused("a -wal file lies beside it; not read")
        self.assertFalse(self.folder.exists())

    def test_neg_unreadable_wal_database_is_refused(self) -> None:
        db = self._source("kpi.db")
        db.write_bytes(b"not a database" * 100)
        db.with_name("kpi.db-wal").write_bytes(b"x")
        self._refused("a -wal file lies beside it; not read")
        db.with_name("kpi.db-wal").unlink()
        self._refused("not an SQLite database")
        self.assertFalse(self.folder.exists())

    def test_neg_operator_paths_are_never_copied(self) -> None:
        data = self.root / "data"
        data.mkdir()
        for flag, name in (("--set", "acceptance_set.json"), ("--baseline", "baseline.json"),
                           ("--scenarios", "scenarios.json"), ("--m6-score", "m6_score.txt"), ("--kpi", "kpi.db"),
                           ("--drill", "fallback_drill.json")):
            with self.subTest(flag=flag):
                there = data / name
                there.write_bytes(next(p for p in self.root.rglob(name) if p.parent != data).read_bytes())
                self._refused("operator", flag, str(there))
        with self.subTest("an absent baseline"):
            self._refused("operator", "--baseline", str(data / "none.json"))
        with self.subTest("an absent score"):
            (data / "m6_score.txt").unlink()
            self._refused("operator", "--m6-score", str(data / "m6_score.txt"))
        with self.subTest("an absent drill record"):
            (data / "fallback_drill.json").unlink()
            self._refused("operator", "--drill", str(data / "fallback_drill.json"))
        self.assertFalse(self.folder.exists())

    def test_scenarios_flag_names_the_file_that_is_read(self) -> None:
        there = self.root / "elsewhere" / "scenarios.json"
        there.parent.mkdir()
        self._source("scenarios.json").rename(there)
        self._refused("scenarios")
        self.assertEqual(_main(self.root, "--scenarios", str(there))[0], 0)

    def test_packet_text_unchanged_by_this_slice(self) -> None:
        text = pack.build(self._source("acceptance_set.json"), self._source("kpi.db"), self._source("baseline.json"),
                          self.root, self._source("scenarios.json"))
        lines = text.split("\n")
        old = [line for line in lines if not line.startswith(("M6 SCORE: ", "KPI ROWS: "))]
        self.assertEqual(len(lines) - len(old), 2)
        self.assertEqual(_sha(_before_n6packdeny1("\n".join(old)).encode("utf-8")),  # by the script of 1e39655
                         "ef77802ae8edcb54ac40ef740e6ce13ff5f1b6e246ee8dbed3bdcff0d649068d")

    def _line(self, start: str) -> str:
        found, = (x for x in _packet(self.root).read_text(encoding="utf-8").split("\n") if x.startswith(start))
        return found

    def test_score_line_is_the_hash_of_the_file(self) -> None:
        there = self.root / "elsewhere" / "m6_score.txt"
        there.parent.mkdir()
        self._source("m6_score.txt").rename(there)
        there.write_bytes(b"C FAIL\n")  # the pack does not judge it
        self.assertEqual(_main(self.root, "--m6-score", str(there))[0], 0)
        head, cell = self._line("M6 SCORE: ").rsplit(" ", 1)
        self.assertEqual(head, "M6 SCORE: m6_score.txt sha256 (x before every 3 digits)")
        self.assertRegex(cell, r"^(x[0-9a-f]{3}){21}x[0-9a-f]$")
        self.assertEqual(cell.replace("x", ""), _sha(b"C FAIL\n"))

    def test_score_file_of_any_name_is_saved_as_the_score(self) -> None:
        """Under its own name a score called baseline.json was mixed up with the baseline."""
        baseline = self._source("baseline.json").read_bytes()
        for i, name in enumerate(("run7.txt", "baseline.json", "baseline.json.absent", "kpi.db")):
            with self.subTest(name):
                there = self.root / f"elsewhere{i}" / name
                there.parent.mkdir()
                there.write_bytes(name.encode())
                out = self.folder.with_name(f"{i}-{pack.OUT_NAME}")
                code, said = _main(self.root, "--m6-score", str(there), "--out", str(out))
                self.assertEqual(code, 0, said)
                saved = out.with_name(out.name + ".inputs")
                self.assertEqual((saved / "m6_score.txt").read_bytes(), name.encode())
                self.assertEqual((saved / "baseline.json").read_bytes(), baseline)
                self.assertIn(f" {pack._hash_cell(name.encode())}\n", out.read_text(encoding="utf-8"))

    def test_absent_score_is_a_line_that_says_so(self) -> None:
        self._source("m6_score.txt").unlink()
        self.assertEqual(_main(self.root)[0], 0)
        self.assertTrue(self._line("M6 SCORE: ").endswith(") missing"))
        self.assertFalse([p.name for p in self.folder.iterdir() if p.name.startswith("m6")])

    def test_neg_a_score_that_cannot_be_read_is_not_called_missing(self) -> None:
        """A folder: Windows refuses to open it with the same error as a file whose read is denied."""
        score = self._source("m6_score.txt")
        score.unlink()
        score.mkdir()
        self._refused("m6_score.txt")
        self.assertFalse(self.folder.exists())
        with self.assertRaises(OSError):
            pack.build(self._source("acceptance_set.json"), self._source("kpi.db"), self._source("baseline.json"),
                       self.root)

    def test_neg_a_drill_record_that_cannot_be_read_is_not_called_missing(self) -> None:
        record = self._source("fallback_drill.json")
        record.unlink()
        record.mkdir()
        self._refused("fallback_drill.json")
        self.assertFalse(self.folder.exists())
        with self.assertRaises(OSError):
            pack.build(self._source("acceptance_set.json"), self._source("kpi.db"), self._source("baseline.json"),
                       self.root, drill=record)

    def test_neg_build_refuses_an_oversize_score(self) -> None:
        os.truncate(self._source("m6_score.txt"), 4097)
        with self.assertRaisesRegex(pack.PackError, "m6_score.txt is larger than 4096 bytes"):
            pack.build(self._source("acceptance_set.json"), self._source("kpi.db"), self._source("baseline.json"),
                       self.root)
        os.truncate(self._source("m6_score.txt"), 4096)
        pack.build(self._source("acceptance_set.json"), self._source("kpi.db"), self._source("baseline.json"), self.root)

    def test_a_hash_that_looks_like_a_phone_number_still_builds(self) -> None:
        data = next(d for d in (b"%d" % i for i in range(1000)) if not pack.screen(f"M6 SCORE: sha256 {_sha(d)}")[0])
        self._source("m6_score.txt").write_bytes(data)
        code, said = _main(self.root)
        self.assertEqual(code, 0, said)
        for i in range(1000):
            self.assertEqual(pack.screen(f"KPI ROWS: sha256 {pack._hash_cell(b'%d' % i)}")[0], True, i)


class ShownEvidenceTest(unittest.TestCase):
    """N6PACKSHOW1: what the second judge missed on 26 Dec stands in the packet: scenario runs, security, tokens."""

    CAUSE = ("both writers read the same total of the usage ledger, which only grows; the KPI row is written once,"
             " when the lane is first judged, and is never updated, the end row holds a later reading")

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        _fixture(self.root)
        self.db = self.root / "build" / "n6" / "kpi.db"
        self.score = self.db.with_name("m6_score.txt")
        self.packets = 0

    def _lines(self) -> list[str]:
        self.packets += 1  # a packet is never overwritten
        out = _packet(self.root).with_name(f"packet{self.packets}.md")
        code, said = _main(self.root, "--out", str(out))
        self.assertEqual(code, 0, said)
        return out.read_text(encoding="utf-8").split("\n")

    def _said(self) -> list[str]:
        """The run line of each scenario; each stands right under its expectation."""
        lines = self._lines()
        at = [i for i, line in enumerate(lines) if line.startswith("SCENARIO `")]
        self.assertEqual(len(at), 3)
        return [lines[i + 1] for i in at]

    def _row(self, sid: str, source: str = "n6", quota: int = 1000, incidents: int = 0) -> None:
        record(self.db, KpiRow(sid, source, True, 0, 1, quota, 60.0, incidents, AT, origin="sweep"))

    def _end(self, sid: str, tokens: int | None) -> None:
        _ends(self.root, {**GOOD, "slice_id": sid, "tokens": tokens})

    def _tokens(self) -> list[str]:
        lines = self._lines()
        start = lines.index("## Token numbers: slice end rows against the conveyor KPI rows")
        return lines[start + 1:lines.index("", start)]

    def test_the_packet_shows_the_evidence_of_each_scenario(self) -> None:
        results = scorer.m6.run_all(scorer.m6.load_scenarios())
        real = scorer.m6.score(results)[1]
        words = real.split("\n")
        for end in ("\n", "\r\n"):
            with self.subTest(end=end):
                self.score.write_bytes((real + "\n").replace("\n", end).encode("ascii"))
                self.assertEqual(self._said(), [f"RUN SCORE `{sid}`: {words[i]}; {words[i + 3]}"
                                                for i, sid in enumerate("ABC")])
        self.assertEqual(words[5], "C EVIDENCE outcome=accepted attempts=2 failed_checks=1 root_causes=C-1"
                                   " blocked_by=none receipt=PASS review_sessions=1")
        # the runner's words stay the runner's: a bad run is shown as it was
        results["C"].update(attempts=1, root_causes=[], check_failures=0)
        self.score.write_bytes(scorer.m6.score(results)[1].encode("ascii") + b"\n")
        self.assertEqual(self._said()[2], "RUN SCORE `C`: C FAIL; C EVIDENCE outcome=accepted attempts=1 failed_checks=0"
                                          " root_causes=none blocked_by=none receipt=PASS review_sessions=1")

    def test_neg_a_score_of_another_form_shows_no_evidence(self) -> None:
        for name, data in {"old": OLD_SCORE, "empty": b"", "one line end differs": SCORE.replace(b"\n", b"\r\n", 1),
                           "text before": b"x\n" + SCORE, "text after": SCORE + b"C PASS\n",
                           "scenario of another": SCORE.replace(b"C EVIDENCE", b"A EVIDENCE"),
                           "a free word": SCORE.replace(b"receipt=PASS", b"receipt=GOOD", 1),
                           "a long count": SCORE.replace(b"attempts=2", b"attempts=200"),
                           "a leading zero": SCORE.replace(b"attempts=2", b"attempts=02"),
                           "no ascii": SCORE.replace(b"C-1", "\u0421-1".encode())}.items():
            with self.subTest(name):
                self.assertNotEqual(data, SCORE)
                self.score.write_bytes(data)
                self.assertEqual(self._said(), [f"RUN SCORE `{sid}`: evidence missing" for sid in "ABC"])
        self.score.unlink()
        self.assertEqual(self._said(), [f"RUN SCORE `{sid}`: evidence missing" for sid in "ABC"])

    def _security(self) -> str:
        found, = (line for line in self._lines() if line.startswith("SECURITY ROWS: "))
        return found

    def test_the_packet_counts_every_n6_row_for_security(self) -> None:
        self._row("N6LATER1")
        self._row("N6LATER2", "conveyor")  # no n6 row: not counted
        pairs = [[sid, 0] for sid in sorted((*IDS, "N6LATER1", "OTHER1"))]
        self.assertEqual(self._security(),
                         f"SECURITY ROWS: n6 rows read {len(pairs)}, with security_incidents above 0: 0; sha256 over the"
                         " JSON list of the [id, value] pairs of all of them, sorted by id, withheld ids too"
                         f" (x before every 3 digits) {pack._hash_cell(json.dumps(pairs).encode('ascii'))}; each id=value: "
                         + pack._listed([f"{sid}=0" for sid, _ in pairs], pack.load_deny()))

    def test_neg_one_security_incident_outside_the_set_is_seen(self) -> None:
        self._row("N6LATER1")
        clean = self._security()
        with contextlib.closing(sqlite3.connect(self.db)) as c, c:
            changed = c.execute("UPDATE n6_kpi_row SET security_incidents = 2 WHERE slice_id = 'N6LATER1'").rowcount
        self.assertEqual(changed, 1)
        seen = self._security()
        self.assertIn(", with security_incidents above 0: 1; ", seen)
        pairs = [[sid, 2 * (sid == "N6LATER1")] for sid in sorted((*IDS, "N6LATER1", "OTHER1"))]
        self.assertIn(f" {pack._hash_cell(json.dumps(pairs).encode('ascii'))}; each id=value: ", seen)
        self.assertNotEqual(*(line.split("; each id=value: ")[0].rsplit(" ", 1)[1] for line in (seen, clean)))
        self.assertIn(" N6LATER1=2 ", seen.split("; each id=value:")[1].replace(";", " "))  # the row itself, not only a sum
        self.assertIn(" N6LATER1=0 ", clean.split("; each id=value:")[1].replace(";", " "))

    def test_token_numbers_that_differ_are_named(self) -> None:
        for sid, late in (("N6MORE1", 3183462), ("N6LESS1", 999), ("N6SAME1", 1000), ("N6NULL1", None)):
            self._row(sid, "conveyor")
            self._end(sid, late)
        self._row("N6ALONE1")  # an n6 row is no conveyor row
        self._end("N6ALONE1", 5)
        self.assertEqual(self._tokens(), [
            "COMPARED: 3 slices with a number in both rows, 2 differ",
            "TOKENS DIFFER `N6LESS1` end_row=`999` conveyor_kpi_row=`1000` cause: cause not known",
            f"TOKENS DIFFER `N6MORE1` end_row=`3183462` conveyor_kpi_row=`1000` cause: {self.CAUSE}"])

    def test_a_token_number_the_screen_flags_is_withheld(self) -> None:
        flagged = next(n for n in range(5321234567, 5321234667) if not pack.screen(f"end_row={n}")[0])
        self._row("N6MORE1", "conveyor")
        self._end("N6MORE1", flagged)
        self._row("N6LESS1", "conveyor", flagged)
        self._end("N6LESS1", 7)
        self.assertEqual(self._tokens()[1:], [
            "TOKENS DIFFER `N6LESS1` end_row=`7` conveyor_kpi_row=withheld cause: cause not known",
            f"TOKENS DIFFER `N6MORE1` end_row=withheld conveyor_kpi_row=`1000` cause: {self.CAUSE}"])


class OwnJobsTest(unittest.TestCase):
    """N6PACKSHOW2: every slice with a limited run stands in the packet with its result, and so does the live drill."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        _fixture(self.root)
        self.db = self.root / "build" / "n6" / "kpi.db"
        self.drill = self.db.with_name("fallback_drill.json")
        self.packets = 0

    def _build(self, *extra: str) -> tuple[int, str]:
        self.packets += 1  # a packet is never overwritten
        self.out = _packet(self.root).with_name(f"packet{self.packets}.md")
        return _main(self.root, "--out", str(self.out), *extra)

    def _lines(self, start: str) -> list[str]:
        code, said = self._build()
        self.assertEqual(code, 0, said[:80])
        return [x for x in self.out.read_text(encoding="utf-8").split("\n") if x.startswith(start)]

    def _run(self, sid: str, at: datetime = AT, verdict: str = "PASS", run: str = "r1") -> None:
        record_limited(self.db, LimitedEvent(sid, run, at, at, verdict, "0123abcd"))

    def _row(self, sid: str, source: str = "n6", passed: bool = True, defects: int = 0, incidents: int = 0,
             interventions: int = 1) -> None:
        record(self.db, KpiRow(sid, source, passed, defects, interventions, 1000, 60.0, incidents, AT, origin="live"))

    def test_the_count_line_tells_every_number(self) -> None:
        early, late = pack.E8_START - timedelta(seconds=1), pack.E8_START
        scenario = json.loads(M6_SET.read_bytes())["scenarios"][0]["id"]
        for sid, at, row in ((scenario, early, (True, 0, 0)), ("OWN1", late, (True, 0, 0)), ("OWN2", late, (True, 2, 0)),
                             ("OWN3", early, (False, 0, 1)), ("OWN4", early, (False, 1, 0)), ("OWN5", late, None)):
            self._run(sid, at)
            if row:
                self._row(sid, passed=row[0], defects=row[1], incidents=row[2])
        self._run("OWN3", late, run="r2")  # one slice, two runs: counted once, and it did start in the time
        self.assertEqual(self._lines("OWN JOBS: "), [
            "OWN JOBS: slices with a limited run 7: in the set 1, of M6 1, outside 5; 4 of all started since"
            f" {pack.E8_START.isoformat()}; with an n6 row 6, of these passed 3, not passed 3, passed with a later"
            " defect 1, with a security incident 1; without an n6 row 1: for such a slice this packet holds no n6"
            " result, it is named below and does not close the gate"])

    def test_every_own_job_outside_the_set_has_its_line(self) -> None:
        self._run("OWNB1", AT + timedelta(hours=3), "BLOCKED")
        self._row("OWNB1", passed=False, defects=1, incidents=2, interventions=3)
        self._row("OWNB1", "conveyor", passed=False)
        self._run("OWNA1")
        self._row("OWNA1")
        self._row("OWNA1", "conveyor")
        self._run("OWNC1")
        self._run("OWNC1", AT + timedelta(days=1), run="r2")
        self._row("OWNC1")
        self.assertEqual(self._lines("OWN JOB `"), [
            "OWN JOB `OWNA1`: limited run start=2026-01-01T00:00:00Z verdict=`PASS`; n6 row: passed=yes"
            " post_accept_defects=0 salih_interventions=1 security_incidents=0 origin=live; conveyor row: passed=yes",
            "OWN JOB `OWNB1`: limited run start=2026-01-01T03:00:00Z verdict=`BLOCKED`; n6 row: passed=no"
            " post_accept_defects=1 salih_interventions=3 security_incidents=2 origin=live; conveyor row: passed=no",
            "OWN JOB `OWNC1`: limited run start=2026-01-01T00:00:00Z verdict=`PASS`; start=2026-01-02T00:00:00Z"
            " verdict=`PASS`; n6 row: passed=yes post_accept_defects=0 salih_interventions=1 security_incidents=0"
            " origin=live; conveyor row: passed=none"])

    def test_a_job_without_a_row_is_named(self) -> None:
        self._run("CASEA1")  # of the set, with a row: in neither list
        self._run("LOST1")
        self._run("ROOT1FIX2")
        for sid in ("ROOT1", "ROOT1-PS", "ROOT1FIX", "ROOT1RL", "ROOT1RB2", "ROOT12", "XROOT1", "ROOT1A"):
            self._row(sid)
        self._row("ROOT1", "conveyor", passed=False)
        self._run("HALF1")
        self._row("HALF1", "conveyor")
        row = ("n6 row: passed=yes post_accept_defects=0 salih_interventions=1 security_incidents=0 origin=live,"
               " conveyor row: passed=")
        start = ": limited run start=2026-01-01T00:00:00Z verdict=`PASS`; no n6 row, "
        kin = "; ".join(f"`{sid}` {row}".replace("conveyor row: passed=", "no conveyor row")
                        for sid in ("ROOT1-PS", "ROOT1FIX", "ROOT1RB2", "ROOT1RL"))
        self.assertEqual(self._lines("NO N6 ROW `"), [
            f"NO N6 ROW `HALF1`{start}conveyor row: passed=yes; same root: none",
            f"NO N6 ROW `LOST1`{start}no conveyor row; same root: none",
            f"NO N6 ROW `ROOT1FIX2`{start}no conveyor row; same root: `ROOT1` {row}no; {kin}"])
        self.assertEqual(len(self._lines("OWN JOB `")), 3)

    def test_a_flagged_number_or_id_is_withheld_and_still_counted(self) -> None:
        self._run("OWN1")
        self._row("OWN1", interventions=5551234567)
        self._run("OWNZORG1")
        deny, shipped = self.root / "deny.json", json.loads(dora_screen.DENY_PATH.read_bytes())
        deny.write_text(json.dumps(shipped | {"words": ["zorg"]}), encoding="utf-8")
        with mock.patch.object(dora_screen, "DENY_PATH", deny):
            first, second = self._lines("OWN JOB ")
            self.assertIn("slices with a limited run 3: in the set 1, of M6 0, outside 2;", self._lines("OWN JOBS: ")[0])
        self.assertIn(" salih_interventions=withheld ", first)
        self.assertRegex(second, "^OWN JOB withheld sha256 ")

    def _drill_said(self, data: bytes | None) -> list[str]:
        self.drill.unlink(missing_ok=True)
        if data is not None:
            self.drill.write_bytes(data)
        return self._lines("DRILL")

    def _record(self, **change: object) -> dict[str, object]:
        """A good record of this checkout, with these fields changed."""
        return DRILL | {"root": str(self.root)} | change

    @staticmethod
    def _names(*names: str, odd: int = 0) -> str:
        return f"{pack._listed(list(names), pack.load_deny())}; of another form, not shown: {odd}"

    def test_the_drill_record_is_shown(self) -> None:
        raw, none = json.dumps(self._record()).encode("ascii"), self._names()
        lists = f"unreadable: {none}; dangling: {none}; other fields: {none}"
        self.assertEqual(self._drill_said(raw), [
            f"DRILL RECORD: fallback_drill.json sha256 (x before every 3 digits) {pack._hash_cell(raw)}",
            "DRILL: kind=live slice=`DRILLA1` lost=0 doubled=0 root: this checkout",
            "DRILL DRILLED SLICE: rows DT01=ok; deps started to started; lane missing/other to true/good; lane id same;"
            " 1 slices",
            "DRILL SLICES: rows DT13=ok; deps done to done; lane true/good to true/good; lane id same; 1 slices: "
            + self._names("DRILLA2"),
            "DRILL ROWS SAY: slices with rows 2, lost 0, doubled 0, not decided or unknown 0; the same as the totals"
            " above: yes",
            "DRILL BEFORE: switch=N6; lanes_differ=no; escapes=no; claim: slice `DRILLA1` epoch=1 owner `n6-x`;"
            f" lease: none; result: none; {lists}",
            f"DRILL AFTER: switch=conveyor; lanes_differ=no; escapes=no; claim: none; lease: none; result: none; {lists}",
            f"DRILL NEW STARTS: markers before 1, after 1, gone 0, new 0, the slice of each new one: {none}",
            "DRILL RECEIPT ID: there; the same as the drilled lane's id before: yes",
            "DRILL NOT SHOWN: the path of root, the lane ids, the receipt id, the times in the marker names and the"
            f" values of other fields: {self._names('flipped_at')}"])
        text = self.out.read_text(encoding="utf-8")
        for hidden in (str(self.root), self.root.as_posix(), json.dumps(str(self.root))[1:-1], self.root.name,
                       "lane-7", "20261220"):
            self.assertNotIn(hidden, text)
        there = self.root / "other" / "fallback_drill.json"
        there.parent.mkdir()
        there.write_bytes(json.dumps(self._record(slice_id="DRILLB1")).encode("ascii"))
        self.assertEqual(self._build("--drill", str(there))[0], 0)
        self.assertIn("slice=`DRILLB1`", self.out.read_text(encoding="utf-8"))

    def _facts(self) -> tuple[list[str], bool]:
        return pack._drill(self.drill, self.root, pack.load_deny())

    def test_neg_a_drill_record_that_is_not_live_is_unknown(self) -> None:
        good = json.dumps(self._record())
        for name, data in (("no file", None), ("empty", b""), ("a dry run", good.replace("live", "rehearsal").encode()),
                           ("no kind", good.replace('"kind"', '"sort"').encode()), ("a list", f"[{good}]".encode()),
                           ("cut", good[:-1].encode()), ("not UTF-8", good.encode("utf-16")),
                           ("a key twice", good.replace('"kind"', '"kind": "dry", "kind"').encode()),
                           ("NaN", good.replace('"rows": {', '"rows": NaN, "was": {').encode()),
                           ("deep", b"[" * 200_000)):
            with self.subTest(name):
                self.assertNotEqual(data, good.encode())
                self.assertEqual(self._drill_said(data)[1:], [
                    "DRILL: kind=unknown slice=unknown lost=unknown doubled=unknown root: unknown",
                    "DRILL ROWS SAY: unknown"])
                self.assertFalse(self._facts()[1])
        self.assertTrue(self._drill_said(None)[0].endswith(f" {pack.MISSING}"))

    def test_neg_a_live_record_with_a_loss_or_an_odd_value_does_not_pass(self) -> None:
        for change, shown in (({"lost": 1}, "slice=`DRILLA1` lost=1 doubled=0"),
                              ({"doubled": 2}, "slice=`DRILLA1` lost=0 doubled=2"),
                              ({"lost": False}, "slice=`DRILLA1` lost=unknown doubled=0"),
                              ({"doubled": 0.0}, "slice=`DRILLA1` lost=0 doubled=unknown"),
                              ({"lost": None}, "slice=`DRILLA1` lost=unknown doubled=0"),
                              ({"lost": -1}, "slice=`DRILLA1` lost=unknown doubled=0"),
                              ({"lost": 1 << 63}, "slice=`DRILLA1` lost=unknown doubled=0"),
                              ({"lost": 5551234567}, "slice=`DRILLA1` lost=withheld doubled=0"),
                              ({"slice_id": " "}, "slice=unknown lost=0 doubled=0"),
                              ({"slice_id": 7}, "slice=unknown lost=0 doubled=0"),
                              ({"slice_id": "A`B"}, "slice=unknown lost=0 doubled=0"),
                              ({"slice_id": "A\nDRILL: kind=live"}, "slice=unknown lost=0 doubled=0")):
            with self.subTest(change):
                self.assertEqual(self._drill_said(json.dumps(self._record(**change)).encode())[1],
                                 f"DRILL: kind=live {shown} root: this checkout")
                self.assertFalse(self._facts()[1])
        self._drill_said(json.dumps(self._record()).encode())
        self.assertTrue(self._facts()[1])

    def _put(self, **change: object) -> tuple[list[str], bool]:
        self.drill.write_text(json.dumps(self._record(**change)), encoding="ascii")
        return self._facts()

    def test_neg_a_record_of_another_checkout_does_not_pass(self) -> None:
        """F1: only the record whose root is this checkout counts; the path of another one is not in the packet."""
        other = self.root / "elsewhere"
        other.mkdir()
        self.assertTrue(self._put()[1])
        for root in (str(other), str(self.root.parent), "Z:/nowhere", str(self.root) + "x"):
            with self.subTest(root[-20:]):
                lines, passed = self._put(root=root)
                self.assertFalse(passed)
                self.assertEqual(lines[3:], [
                    "DRILL: kind=unknown slice=unknown lost=unknown doubled=unknown root: not this checkout",
                    "DRILL ROWS SAY: unknown"])
                self.assertNotIn(root, "\n".join(lines))
        self.assertIn(" root: not this checkout", self._lines("DRILL: ")[0])

    def test_neg_a_record_with_no_root_or_an_odd_one_does_not_pass(self) -> None:
        record = self._record()
        del record["root"]
        self.drill.write_text(json.dumps(record), encoding="ascii")
        unknown = ["DRILL: kind=unknown slice=unknown lost=unknown doubled=unknown root: unknown", "DRILL ROWS SAY: unknown"]
        self.assertEqual((self._facts()[0][3:], self._facts()[1]), (unknown, False))
        plain = str(self.root)
        with contextlib.chdir(self.root), mock.patch.object(
                pack.phase_exit, "drill", side_effect=AssertionError("asked")):  # a share is never opened
            for root in (None, 7, True, 0.5, [plain], {"root": plain}, "", " ", ".", "..", plain[2:], plain[:2],
                         "\\\\host\\share", "//host/share", "\\/host/share", "\\\\?\\" + plain, "\\\\.\\" + plain):
                with self.subTest(root):
                    lines, passed = self._put(root=root)
                    self.assertEqual((lines[3:], passed), (unknown, False))
        for root in (plain + "\x00", "\x00", plain + "\ud800", plain + "\n"):
            with self.subTest(root[-3:]):
                lines, passed = self._put(root=root)
                self.assertFalse(passed)
                self.assertIn(lines[3].split(" root: ")[1], ("unknown", "not this checkout"))
        self.assertEqual(self._build()[0], 0)

    def test_the_root_is_asked_of_the_one_check(self) -> None:
        """No second copy of the rule: what scripts/n6_phase_exit.py says is what counts, both ways."""
        with mock.patch.object(pack.phase_exit, "drill", return_value=("OPEN", "a rehearsal")) as asked:
            self.assertFalse(self._put()[1])
        self.assertEqual(asked.call_args.args[1], self.root)
        self.assertTrue(self._put(root=str(self.root).upper())[1])  # the same folder in another case
        with mock.patch.object(pack.phase_exit, "drill", side_effect=pack.phase_exit.Refused("x")):
            self.assertFalse(self._put()[1])

    def test_the_checkout_is_apart_from_the_folder_of_the_inputs(self) -> None:
        """The gate rebuilds in a temp folder: the record counts for the checkout it names, not for that folder."""
        other, deny = self.root / "elsewhere", pack.load_deny()
        other.mkdir()
        self._put(root=str(other))
        self.assertTrue(pack._drill(self.drill, self.root, deny, other)[1])
        self._put()
        self.assertFalse(pack._drill(self.drill, self.root, deny, other)[1])

    def test_neg_rows_that_do_not_bear_the_totals_do_not_pass(self) -> None:
        """F2: the totals say 0; the rows say something else, or nothing."""
        two = " slices with rows 2, "
        for rows, said in (({"DRILLA1": ["DT02"], "DRILLA2": ["DT13"]},
                            two + "lost 1, doubled 0, not decided or unknown 0; the same as the totals above: no"),
                           ({"DRILLA1": ["DT01"], "DRILLA2": ["DT06"]},
                            two + "lost 0, doubled 1, not decided or unknown 0; the same as the totals above: no"),
                           ({"DRILLA1": ["DT01"], "DRILLA2": ["DT05"]},
                            two + "lost 0, doubled 0, not decided or unknown 1; the same as the totals above: unknown"),
                           ({"DRILLA1": ["DT01"], "DRILLA2": ["DT99"]},
                            two + "lost 0, doubled 0, not decided or unknown 1; the same as the totals above: unknown"),
                           ({"DRILLA1": ["DT01"], "DRILLA2": ["DT13", "DT99"]},
                            two + "lost 0, doubled 0, not decided or unknown 1; the same as the totals above: unknown"),
                           ({"DRILLA1": ["DT01"], "DRILLA2": []},
                            two + "lost 0, doubled 0, not decided or unknown 1; the same as the totals above: unknown"),
                           ({"DRILLA1": "DT01", "DRILLA2": ["DT13"]},
                            two + "lost 0, doubled 0, not decided or unknown 1; the same as the totals above: unknown"),
                           ({"DRILLA1": [["DT01"]], "DRILLA2": ["DT13"]},
                            two + "lost 0, doubled 0, not decided or unknown 1; the same as the totals above: unknown"),
                           ({"DRILLA2": ["DT13"]}, " slices with rows 1, lost 0, doubled 0, not decided or unknown 0;"
                                                   " the same as the totals above: yes"),
                           ({}, " slices with rows 0, lost 0, doubled 0, not decided or unknown 0;"
                                " the same as the totals above: yes"),
                           (None, " unknown"), ([], " unknown"), ("DT01", " unknown")):
            with self.subTest(str(rows)[:60]):
                lines, passed = self._put(rows=rows)
                self.assertFalse(passed)
                self.assertIn("DRILL ROWS SAY:" + said, lines)
                self.assertTrue(lines[3].endswith(" lost=0 doubled=0 root: this checkout"))
        record = self._record()
        del record["rows"]
        self.drill.write_text(json.dumps(record), encoding="ascii")
        self.assertFalse(self._facts()[1])
        self.assertIn("DRILL ROWS SAY: unknown", self._facts()[0])

    def test_a_field_of_another_form_is_named_as_unknown(self) -> None:
        def one(start: str, **change: object) -> str:
            line, = (x for x in self._put(**change)[0] if x.startswith(start))
            return line
        before, after = cast("dict[str, object]", DRILL["before"]), cast("dict[str, object]", DRILL["after"])
        for bad in (None, 7, [], "x"):
            self.assertEqual(one("DRILL BEFORE:", before=bad), "DRILL BEFORE: unknown")
            self.assertEqual(one("DRILL AFTER:", after=bad), "DRILL AFTER: unknown")
            self.assertEqual(one("DRILL NEW STARTS:", after=bad), "DRILL NEW STARTS: unknown")
            self.assertIn("; deps unknown to started; lane unknown/unknown to true/good;",
                          one("DRILL DRILLED SLICE:", before=bad))
        for field, bad, said in (("switch", "C:/x", "switch=unknown;"), ("switch", 1, "switch=unknown;"),
                                 ("escapes", 0, "escapes=unknown;"), ("lanes_differ", "no", "lanes_differ=unknown;"),
                                 ("claim", [], "claim: slice unknown epoch=unknown owner unknown;"),
                                 ("lease", "x", "lease: slice unknown epoch=unknown owner unknown;"),
                                 ("claim", {"slice_id": 7, "epoch": True, "owner": "a/b"},
                                  "claim: slice unknown epoch=unknown owner unknown;"),
                                 ("unreadable", None, "unreadable: unknown;"),
                                 ("dangling", 3, "dangling: unknown;"),
                                 ("dangling", ["OK1", 3], "dangling: unknown;"),
                                 ("dangling", ["OK1", "a b"], f"dangling: {self._names('OK1', odd=1)};"),
                                 ("extra", 3, f"other fields: {self._names('extra')}")):
            with self.subTest(field=field, bad=str(bad)):
                self.assertIn(said, one("DRILL AFTER:", after=after | {field: bad}))
        for bad in ({"DRILLA1": "gone"}, {"DRILLA1": 1}):
            self.assertIn("; deps unknown to started;", one("DRILL DRILLED SLICE:", before=before | {"deps": bad}))
        for value, said in (("lane-7", "there; the same as the drilled lane's id before: yes"),
                            ("lane-8", "there; the same as the drilled lane's id before: no"),
                            (None, "none; the same as the drilled lane's id before: unknown"),
                            (7, "unknown; the same as the drilled lane's id before: unknown"),
                            (" ", "unknown; the same as the drilled lane's id before: unknown")):
            self.assertEqual(one("DRILL RECEIPT ID:", receipt_id=value), "DRILL RECEIPT ID: " + said)

    def test_neg_a_slice_id_that_is_no_plain_word_does_not_pass(self) -> None:
        """The rows agree with the odd name, so the name alone closes it; a path or a time is not printed."""
        for sid in ("C:\\Users\\someone\\x", "/home/u/x", "2026-12-20T10:00:00Z", "A" * 129, "A B", ""):
            with self.subTest(sid[:30]):
                lines, passed = self._put(slice_id=sid, rows={sid: ["DT01"], "DRILLA2": ["DT13"]})
                self.assertFalse(passed)
                self.assertTrue(lines[3].startswith("DRILL: kind=live slice=unknown lost=0 doubled=0 "), lines[3][:80])
                self.assertIn(" lost 0, doubled 0, not decided or unknown 0; the same as the totals above: yes",
                              "\n".join(lines))
                if sid:
                    self.assertNotIn(sid, "\n".join(lines))
        self.assertTrue(self._put(slice_id="A" * 128, rows={"A" * 128: ["DT01"]})[1])

    def test_an_unknown_field_inside_a_lane_or_a_claim_is_named(self) -> None:
        after = cast("dict[str, object]", DRILL["after"])
        lanes, held = cast("dict[str, dict[str, object]]", after["lanes"]), {"slice_id": "DRILLA1", "epoch": 1}
        for change, names in (
                ({"lanes": lanes | {"DRILLA2": lanes["DRILLA2"] | {"restarted": "twice"}}}, ("lanes.restarted",)),
                ({"claim": held | {"owner": "n6-x", "stolen_from": "n6-y"}}, ("claim.stolen_from",)),
                ({"lease": held | {"owner": "n6-x", "state": "x"}}, ("lease.state",)),
                ({"result": held | {"state": "done", "owner": "n6-x"}, "extra": 1}, ("extra", "result.owner"))):
            with self.subTest(names):
                line, = (x for x in self._put(after=after | change)[0] if x.startswith("DRILL AFTER:"))
                self.assertTrue(line.endswith(f"; other fields: {self._names(*names)}"), line[-120:])
        line, = (x for x in self._put(after=after | {"claim": held | {"owner": "n6-x", "a b": 1}})[0]
                 if x.startswith("DRILL AFTER:"))
        self.assertTrue(line.endswith(f"; other fields: {self._names(odd=1)}"), line[-120:])

    def test_a_new_start_and_the_deny_screen_in_the_drill_lines(self) -> None:
        after = cast("dict[str, object]", DRILL["after"])
        marks = [*cast("list[str]", after["markers"]), "20261221-100000-ZORG1.md", "20261221-100000-OWN1.md", "x"]
        deny, shipped = self.root / "deny.json", json.loads(dora_screen.DENY_PATH.read_bytes())
        deny.write_text(json.dumps(shipped | {"words": ["zorg"]}), encoding="utf-8")
        rows = {"DRILLA1": ["DT01"], "ZORG1": ["DT13"], "A b": ["DT13"]}
        with mock.patch.object(dora_screen, "DENY_PATH", deny):
            self._put(rows=rows, after=after | {"markers": marks, "switch": "conveyor", "zorg": 1})
            self.assertEqual(self._build()[0], 0)
            text = self.out.read_text(encoding="utf-8")
        self.assertNotIn("zorg", text.casefold())
        self.assertNotIn("A b", text)
        new, = (x for x in text.split("\n") if x.startswith("DRILL NEW STARTS:"))
        self.assertIn("markers before 1, after 4, gone 0, new 3, the slice of each new one: OWN1; entries 2, ", new)
        self.assertTrue(new.endswith("withheld by the deny screen: 1; of another form, not shown: 1"), new[-80:])

    def test_a_record_of_many_lanes_fits_the_packet(self) -> None:
        from scripts import n6_phase3_gate as phase3
        ids = [f"DRILLMANY{i}" for i in range(2000)]
        rows = {"DRILLA1": ["DT01"], **{sid: ["DT13"] for sid in ids}}
        snaps = {name: cast("dict[str, object]", DRILL[name])
                 | {"deps": {"DRILLA1": "started", **{sid: "done" for sid in ids}}} for name in ("before", "after")}
        self.drill.write_text(json.dumps(self._record(rows=rows, **snaps)), encoding="ascii")
        self.assertEqual(self._build()[0], 0)
        first = self.out.read_bytes()
        self.assertLess(len(first), phase3.PACKET_CAP // 2)
        for sid in ids[::500]:
            self.assertIn(sid.encode(), first)
        self.assertEqual(self._build()[0], 0)
        self.assertEqual(self.out.read_bytes(), first)

    def test_neg_a_drill_record_over_the_cap_is_refused(self) -> None:
        size = self.drill.stat().st_size
        with mock.patch.dict(pack.INPUT_CAPS, {pack.DRILL_NAME: size}):
            self.assertTrue(self._facts()[1])
        with mock.patch.dict(pack.INPUT_CAPS, {pack.DRILL_NAME: size - 1}):
            with self.assertRaisesRegex(pack.PackError, "fallback_drill.json is larger than"):
                self._facts()


class DenyWordInAnIdTest(unittest.TestCase):
    """N6PACKDENY1: a name that holds a deny word is withheld and counted; the packet is still built."""

    SECRET = "ghp_" + "aB3d" * 9  # a made-up value in the token shape, valid as a slice id

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        _fixture(self.root)
        self.db = self.root / "build" / "n6" / "kpi.db"
        self._deny("zorgword")

    def _deny(self, word: str) -> None:
        deny = self.root / "deny.json"
        deny.write_text(json.dumps({"version": 1, "shapes": [], "words": [word]}), encoding="utf-8")
        patch = mock.patch.object(dora_screen, "DENY_PATH", deny)
        patch.start()
        self.addCleanup(patch.stop)

    def _row(self, sid: str, source: str = "n6") -> None:
        record(self.db, KpiRow(sid, source, True, 0, 1, 1000, 60.0, 0, AT, origin="sweep"))

    def _rename(self, old: str, new: str) -> None:
        with contextlib.closing(sqlite3.connect(self.db)) as c, c:
            for table in ("n6_kpi_row", "n6_kpi_origin"):
                c.execute(f"UPDATE {table} SET slice_id = ? WHERE slice_id = ?", (new, old))

    def _limited(self, sid: str, run: str, verdict: str = "PASS", receipt: str = "0123abcd") -> None:
        record_limited(self.db, LimitedEvent(sid, run, AT, AT, verdict, receipt))

    def _groups(self, name: str) -> None:
        data = json.dumps({"groups": {**GROUPS, name: GROUPS["docs/writer-b"]}}).encode("utf-8")
        base = self.root / "build" / "n6" / "baseline.json"
        base.write_bytes(data)
        base.with_name("baseline.json.sha256").write_bytes(f"{_sha(data)}  baseline.json\n".encode("ascii"))

    def _text(self) -> str:
        code, said = _main(self.root)
        self.assertEqual(code, 0, said)
        text = _packet(self.root).read_text(encoding="utf-8")
        self.assertNotIn("zorg", text.lower())
        return text

    def _line(self, start: str) -> str:
        found, = (x for x in self._text().split("\n") if x.startswith(start))
        return found

    def _refused(self, reason: str) -> None:
        code, said = _main(self.root)
        self.assertEqual(code, 2, said[:80])
        self.assertIn(reason, said)
        self.assertFalse(_packet(self.root).exists())

    @staticmethod
    def _hash(*entries: str) -> str:
        return f"(x before every 3 digits) {pack._hash_cell(chr(10).join(entries).encode('utf-8'))}"

    def test_m6_id_is_screened(self) -> None:
        """PK4TOOLS1 (row 67): a deny word in an M6 id, title or expectation is withheld; the packet is still built."""
        real = pack.load_m6
        ids = [{**s, "id": s["id"].replace("B", "zorgword-B")}
               for s in real(self.root / "dev/n6/acceptance/m6/scenarios.json", self.root)]
        with mock.patch.object(pack, "load_m6", return_value=ids):
            text = self._text()
        held = f"withheld sha256 {self._hash('zorgword-B')}"
        self.assertIn(f"\nSCENARIO {held} title=`price after a percentage discount` expect=", text)
        self.assertIn(f"\nRUN SCORE {held}: ", text)
        self.assertIn("\nSCENARIO `A` title=", text)
        for word, field, value in (("percentage", "title", "price after a percentage discount"),
                                   ("blocked", "expect", "BLOCKED by review; an accept is a false PASS")):
            with self.subTest(field=field):
                self._deny(word)
                shutil.rmtree(self.root / "build" / "reports")
                line = self._line("SCENARIO `B`")
                self.assertIn(f" {field}=withheld sha256 {self._hash(value)}", line)

    def test_a_name_that_cannot_be_encoded_is_a_refusal(self) -> None:
        """PK4TOOLS1 (row 67): PackError out of build() and load_m6(), not a UnicodeEncodeError."""
        for name, reason in (("zorgword\ud800", "cannot be written as UTF-8"), ("plain\udfff", "control or format")):
            with self.subTest(name=ascii(name)):
                self._groups(name)
                self._refused(reason)
        m6 = self.root / "dev/n6/acceptance/m6/scenarios.json"
        m6.write_text(json.dumps({**json.loads(m6.read_text(encoding="utf-8")), "note": "\ud800"}), encoding="utf-8")
        with self.assertRaisesRegex(pack.PackError, "cannot be written as UTF-8"):
            pack.load_m6(m6, self.root)

    def test_an_unknown_screen_answer_refuses(self) -> None:
        """PK4TOOLS1 (row 67): only the answer "deny" withholds; a secret and every other word refuse."""
        for why in ("secret", "other", ""):
            with self.subTest(why=why), mock.patch.object(pack, "screen", return_value=(False, why)):
                with self.assertRaises(pack.PackError):
                    pack._shown("Z-1", pack.load_deny())

    def test_a_deny_word_in_a_new_line_is_withheld(self) -> None:
        """N6PACKSHOW1: the run of a scenario, the token numbers, the words beside a row that is left out."""
        score = self.db.with_name("m6_score.txt")
        score.write_bytes(SCORE.replace(b"blocked_by=review", b"blocked_by=zorgword"))
        self._row("ZORGWORD1", "conveyor")
        _ends(self.root, {**GOOD, "slice_id": "ZORGWORD1", "tokens": 5})
        text = self._text()
        self.assertIn("\nRUN SCORE `B`: withheld\n", text)
        self.assertIn("\nRUN SCORE `A`: A PASS; A EVIDENCE outcome=accepted ", text)
        self.assertIn(f"\nTOKENS DIFFER {pack._shown('ZORGWORD1', dora_screen.load_deny())} end_row=`5`"
                      " conveyor_kpi_row=`1000` cause: cause not known\n", text)

    def test_a_withheld_row_counts_for_security(self) -> None:
        """N6PACKSHOW1: a name that the screen withholds never hides its row, nor an incident in it."""
        self._row("ZORGWORD1")
        with contextlib.closing(sqlite3.connect(self.db)) as c, c:
            c.execute("UPDATE n6_kpi_row SET security_incidents = 3 WHERE slice_id = 'ZORGWORD1'")
        pairs = [[sid, 3 * (sid == "ZORGWORD1")] for sid in sorted((*IDS, "OTHER1", "ZORGWORD1"))]
        line = self._line("SECURITY ROWS: ")
        self.assertIn(f": n6 rows read {len(pairs)}, with security_incidents above 0: 1; ", line)
        self.assertIn(f" {pack._hash_cell(json.dumps(pairs).encode('ascii'))}; each id=value: ", line)
        self.assertTrue(line.endswith("withheld by the deny screen: 1"), line[-80:])
        self.assertNotIn("ZORGWORD1", line)

    def test_the_words_beside_a_row_left_out(self) -> None:
        for sid, at in (("OLDN6", AT), ("OLDCONV", AT), ("OLDNONE", AT), ("OLDTIME", AT.replace(year=2031))):
            record(self.db, KpiRow(sid, "n6", True, 1, 0, 0, 0.0, 0, at, origin="sweep"))
        self._deny("2oei")  # 2031 as the screen folds digits; it stands beside an id: the id stays, its words go
        self._limited("OLDN6", "r1")
        self._row("OLDN6", "conveyor")  # the run of N6 itself comes first
        self._row("OLDCONV", "conveyor")
        cell = "(row=2026-01-01T00:00:00+00:00 origin=sweep ran="
        self.assertIn(f"): OLDCONV {cell}conveyor) OLDN6 {cell}n6) OLDNONE {cell}unknown) OLDTIME (withheld); entries 4, ",
                      self._line("FALSE PASS LEFT OUT: "))

    def test_a_slice_named_after_a_deny_word_is_withheld_and_counted(self) -> None:
        self._row("ZORGWORD1")
        self._row("ZORGWORD1", "conveyor")
        self._row("N6LATER1")
        full = self._hash("N6LATER1/n6", "OTHER1/n6", "ZORGWORD1/conveyor", "ZORGWORD1/n6")
        self.assertEqual(self._line("    OUTSIDE SET"),
                         "    OUTSIDE SET (not counted): N6LATER1/n6 OTHER1/n6; entries 4, sha256 over the full"
                         f" sorted list {full}, withheld by the deny screen: 2")

    def test_the_hash_covers_the_withheld_entries(self) -> None:
        self._row("ZORGWORD1")
        one = self._line("    OUTSIDE SET")
        self._rename("ZORGWORD1", "ZORGWORD2")
        for made in _packet(self.root).parent.glob(pack.OUT_NAME + "*"):  # a packet is never overwritten
            made.rename(made.with_name("first_" + made.name))
        two = self._line("    OUTSIDE SET")
        self.assertIn(self._hash("OTHER1/n6", "ZORGWORD1/n6"), one)
        self.assertEqual(two, one.replace(self._hash("OTHER1/n6", "ZORGWORD1/n6"),
                                          self._hash("OTHER1/n6", "ZORGWORD2/n6")))
        self.assertNotEqual(one, two)

    def test_only_withheld_entries_read_none(self) -> None:
        self._rename("OTHER1", "ZORGWORD1")
        self.assertRegex(self._line("    OUTSIDE SET"), r": none; entries 1, .* screen: 1$")

    def test_a_limited_slice_named_after_a_deny_word_is_withheld(self) -> None:
        self._limited("ZORGWORD1", "run2")
        self._limited("ZORGWORD1", "run3")
        self.assertEqual(self._line("    N6 LIMITED SLICES"),
                         "    N6 LIMITED SLICES: 2 CASEB1; entries 2, sha256 over the full sorted list"
                         f" {self._hash('CASEB1', 'ZORGWORD1')}, withheld by the deny screen: 1")

    def test_the_packet_names_the_rows_left_out(self) -> None:
        start = pack.E8_START
        for sid, source, passed, defects, ended in (
                ("OLD1", "n6", True, 1, None), ("ZORGWORD1", "n6", True, 2, None),
                ("OLD2", "n6", True, 1, start - timedelta(seconds=1)),
                ("OWN1", "n6", True, 1, start), ("CLEAN1", "n6", True, 0, None), ("NO1", "n6", False, 1, None),
                ("CONV1", "conveyor", True, 1, None), ("A", "n6", True, 1, None)):
            record(self.db, KpiRow(sid, source, passed, defects, 1, 1000, 60.0, 0, AT, origin="sweep"))
            if ended is not None:
                record_limited(self.db, LimitedEvent(sid, "run1", AT, ended, "PASS", "0123abcd"))
        with contextlib.closing(sqlite3.connect(self.db)) as c, c:  # a slice of the set: never left out
            c.execute("UPDATE n6_kpi_row SET post_accept_defects = 1 WHERE slice_id = 'CASEA1' AND source = 'n6'")
        loaded, limited, _ = pack.records(self.db)
        times = pack.limited_times(self.db)
        rows = {(r.slice_id, r.source): r for r in loaded}
        left = {(sid, "n6"): rows[(sid, "n6")] for sid in ("OLD1", "OLD2", "ZORGWORD1")}
        self.assertEqual(pack.judged(["CASEA1"], "ABC", limited, times, start), {"CASEA1", "A", "B", "C", "OWN1"})
        self.assertEqual(self._line("FALSE PASS LEFT OUT"),
                         "FALSE PASS LEFT OUT: 3 n6 rows, not of the set, not of M6 and not run by N6 itself since"
                         " 2026-12-23T09:30:00+03:00, passed with a later defect (only this false PASS is left out of the"
                         " Phase 3 check: a security incident in any n6 row still closes the gate):"
                         " OLD1 (row=2026-01-01T00:00:00+00:00 origin=sweep ran=unknown)"
                         " OLD2 (row=2026-01-01T00:00:00+00:00 origin=sweep ran=n6);"
                         " entries 3, sha256 over the full sorted list"
                         f" {self._hash('OLD1', 'OLD2', 'ZORGWORD1')}, withheld by the deny screen: 1;"
                         f" rows sha256 (x before every 3 digits) {pack._rows_cell(left)}{LEFT_OUT_END}")

    def test_a_row_whose_run_has_an_odd_stored_time_is_not_left_out(self) -> None:
        end = pack.E8_START - timedelta(seconds=1)
        begin = end - timedelta(hours=1)
        for sid in ("OLD1", "OLD2"):
            record(self.db, KpiRow(sid, "n6", True, 1, 1, 1000, 60.0, 0, AT, origin="sweep"))
            record_limited(self.db, LimitedEvent(sid, "run1", begin, end, "PASS", "0123abcd"))

        def left_out(number: int) -> str:
            out = _packet(self.root).with_name(f"packet{number}.md")  # a packet is never overwritten
            code, said = _main(self.root, "--out", str(out))
            self.assertEqual(code, 0, said)
            found, = (x for x in out.read_text(encoding="utf-8").split("\n") if x.startswith("FALSE PASS LEFT OUT"))
            return found

        numbers = itertools.count()
        old1, old2 = (f" {sid} (row=2026-01-01T00:00:00+00:00 origin=sweep ran=n6)" for sid in ("OLD1", "OLD2"))
        both, one = f"gate):{old1}{old2}; entries 2, ", f"gate):{old1}; entries 1, "
        line = left_out(next(numbers))
        self.assertIn(both, line)
        for column in ("started_at", "ended_at"):
            for text, listed in (("2026-12-23T09:29:59+03:00", both),
                                 ("2026-12-23T06:29:59Z", both),
                                 ("2026-12-23T06:29:59.000000-00:00", both),
                                 ("2026-12-23T09:00:00+02:61", one),
                                 ("2026-12-23 09:29:59+03:00", one)):
                with self.subTest(text, column=column):
                    with contextlib.closing(sqlite3.connect(self.db)) as c, c:
                        c.execute("UPDATE n6_limited_event SET started_at = ?, ended_at = ? WHERE slice_id = 'OLD2'",
                                  (begin.isoformat(), end.isoformat()))
                        c.execute(f"UPDATE n6_limited_event SET {column} = ? WHERE slice_id = 'OLD2'", (text,))
                    now = left_out(next(numbers))
                    self.assertIn(listed, now)
                    self.assertEqual(now == line, "entries 2" in listed)

    def test_no_row_left_out_reads_none(self) -> None:
        self.assertRegex(self._line("FALSE PASS LEFT OUT"), r"^FALSE PASS LEFT OUT: 0 n6 rows, .*: none; entries 0, ")

    def test_a_real_sized_list_of_slices_builds(self) -> None:
        for number in range(300):
            self._row(f"N6BULK{number}{'ZORGWORD' if number % 10 == 0 else 'RL'}")
        self.assertRegex(self._line("    OUTSIDE SET"), r"; entries 301, .* withheld by the deny screen: 30$")

    def test_a_limited_run_that_holds_a_deny_word_is_withheld(self) -> None:
        self._limited("CASEA1", "zorgword-run", "ZORGWORD")
        run, verdict = self._hash("zorgword-run"), self._hash("ZORGWORD")
        text = self._text()
        self.assertIn(f"n6 limited runs: withheld sha256 {run} verdict=withheld sha256 {verdict} receipt=`0123abcd`",
                      text)
        self.assertIn(f"limited run withheld sha256 {run} verdict withheld sha256 {verdict} but the n6 KPI row", text)

    def test_a_receipt_that_holds_a_deny_word_is_withheld(self) -> None:
        self._limited("CASEA1", "run2", receipt="deadbeef")
        self._deny("deadbeef")
        self.assertIn(f"receipt=withheld sha256 {self._hash('deadbeef')}", self._text())

    def test_an_end_row_that_holds_a_deny_word_is_withheld(self) -> None:
        _ends(self.root, {**GOOD, "slice_id": "ZORGWORD1", "verdict": "ZORGWORD"})
        line = self._line("SLICE ")
        self.assertTrue(line.startswith(f"SLICE withheld sha256 {self._hash('ZORGWORD1')} started_at="), line[:80])
        self.assertIn(f" verdict=withheld sha256 {self._hash('ZORGWORD')} tokens=", line)

    def test_an_end_row_alone_loads_the_deny_list_itself(self) -> None:
        line = pack._end(SliceEnd(**{**GOOD, "slice_id": "ZORGWORD1"}))
        self.assertTrue(line.startswith("SLICE withheld sha256 "), line[:80])

    def test_a_baseline_group_that_holds_a_deny_word_is_withheld(self) -> None:
        self._groups("code/zorgword")
        name = f"withheld sha256 {self._hash('code/zorgword')}"
        text = self._text()
        columns, = (x for x in text.split("\n") if x.startswith("COLUMNS: "))
        self.assertIn(f"; {name}", columns)
        self.assertIn(f"; {name}=", text)
        self.assertIn(f"N6BASE1 {name} is a small sample", text)

    def test_a_missing_measure_of_a_withheld_group_names_the_hash(self) -> None:
        with mock.patch.dict(GROUPS["docs/writer-b"], {"finish_seconds_median": None}):
            self._groups("code/zorgword")
        self.assertRegex(self._text(), re.escape(f"N6BASE1 withheld sha256 {self._hash('code/zorgword')} ")
                         + r"\w+ is missing")

    def test_neg_a_secret_in_an_id_refuses_the_packet(self) -> None:
        places = {"limited run": lambda secret: self._limited("CASEA1", secret),
                  "limited slice": lambda secret: self._limited(secret, "run2"),
                  "outside slice": self._row,
                  "baseline group": self._groups,
                  "end row": lambda secret: _ends(self.root, {**GOOD, "slice_id": secret})}
        for place, put in places.items():
            for secret in (self.SECRET, self.SECRET + "-zorgword"):  # a deny word beside it must not withhold it
                with self.subTest(place=place, size=len(secret)), tempfile.TemporaryDirectory() as tmp:
                    self.root = Path(tmp).resolve()
                    self.db = self.root / "build" / "n6" / "kpi.db"
                    _fixture(self.root)
                    put(secret)
                    self._refused("refused: the packet failed the deny/secret screen (secret)")

    def test_neg_a_withheld_row_of_the_set_refuses(self) -> None:
        self._deny("caseb")
        self._refused("refused: row 2 of the acceptance set failed the deny/secret screen (deny)")

    def test_neg_a_report_without_the_two_lines_refuses(self) -> None:
        real = e8.report
        for start in ("OUTSIDE SET", "N6 LIMITED SLICES"):
            def cut(*args: object, start: str = start) -> tuple[int, str]:
                code, text = real(*args)
                return code, "\n".join(x for x in text.splitlines() if not x.startswith(start))
            with self.subTest(start), mock.patch.object(e8, "report", cut):
                self._refused("refused: the E8 report no longer has the two lines that list other slices")

    def test_neg_a_deny_word_in_a_line_of_the_packet_still_refuses(self) -> None:
        self._row("ZORGWORD1")
        self._deny("samplenote")
        with mock.patch.object(pack, "DEFINITION_NOTE", "samplenote"):
            self._refused("refused: the packet failed the deny/secret screen (deny)")


if __name__ == "__main__":
    unittest.main()
