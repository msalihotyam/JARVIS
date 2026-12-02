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
import sqlite3
import struct
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location("n6_judge_pack", ROOT / "scripts" / "n6_judge_pack.py")
assert _SPEC is not None and _SPEC.loader is not None
pack = importlib.util.module_from_spec(_SPEC)
sys.modules["n6_judge_pack"] = pack
_SPEC.loader.exec_module(pack)

from jarvis import dora_screen  # noqa: E402
from jarvis.n6_kpi import (KpiError, KpiRow, LimitedEvent, SliceEnd, ensure_slice_end_table,  # noqa: E402
                           record, record_limited, record_slice_end)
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
    for sid, source, passed in (("CASEA1", "n6", True), ("CASEA1", "conveyor", True),
                                ("CASEB1", "n6", False), ("CASEB1", "conveyor", True),
                                ("CASEC1", "n6", True), ("OTHER1", "n6", True)):
        record(n6 / "kpi.db", KpiRow(sid, source, passed, 0, 1, 1000, 60.0, 0, AT, origin="sweep"))
    record_limited(n6 / "kpi.db", LimitedEvent("CASEB1", "run1", AT, AT, "PASS", "0123abcd"))
    if baseline:
        base = json.dumps({"groups": GROUPS}, indent=2, sort_keys=True).encode("utf-8")
        (n6 / "baseline.json").write_bytes(base)
        (n6 / "baseline.json.sha256").write_bytes(f"{_sha(base)}  baseline.json\n".encode("ascii"))


def _main(root: Path, *extra: str) -> tuple[int, str]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = pack.main(["--root", str(root), *extra])
    return code, out.getvalue()


def _packet(root: Path) -> Path:
    return root / "build" / "reports" / pack.OUT_NAME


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
            self.assertEqual(first, _packet(second).read_bytes())
        self.assertEqual(_main(self.root)[0], 0)
        self.assertEqual(first, _packet(self.root).read_bytes())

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
                         sorted([pack.OUT_NAME, pack.OUT_NAME + ".part"]))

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
                # mismatch; "operator data" is only said before any read.
                self.assertIn("operator data", said)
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
                self.assertIn("is a link or not a plain file", said)
                self.assertEqual(canary.read_bytes(), b"canary" * 10)
                self.assertEqual(self._listing(), before)
                self.assertFalse(_packet(self.root).exists())

    def test_wal_database_is_read_from_a_copy_and_nothing_appears_beside_it(self) -> None:
        _fixture(self.root)
        db = self._wal_kpi()
        before = self._listing()  # a fresh WAL db: no -wal/-shm yet
        self.assertEqual(_main(self.root)[0], 0)
        self.assertEqual(self._listing(), before)
        with contextlib.closing(sqlite3.connect(db)) as holder:  # keeps new rows in the -wal
            holder.execute("PRAGMA wal_autocheckpoint=0")
            holder.execute("SELECT count(*) FROM sqlite_master").fetchall()  # opens the WAL
            record_limited(db, LimitedEvent("CASEC1", "run2", AT, AT, "PASS", "4567abcd"))
            self.assertTrue(db.with_name("kpi.db-wal").stat().st_size)
            before = self._listing()
            code, said = _main(self.root)
            self.assertEqual(code, 0, said)
            self.assertEqual(self._listing(), before)
        self.assertIn("`run2` verdict=`PASS` receipt=`4567abcd`", _packet(self.root).read_text(encoding="utf-8"))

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
                    self.assertIn("rollback journal", said)
                    self.assertEqual(canary.read_bytes(), b"hello world")
                    self.assertFalse(_packet(self.root).exists())

    def test_empty_rollback_journal_is_ignored(self) -> None:
        _fixture(self.root)
        self._journal(b"")
        code, said = _main(self.root)
        self.assertEqual(code, 0, said)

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
        _ends(self.root, {"slice_id": "N6S1", "started_at": T0, "verdict": "FAIL"})
        after = self._build()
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

    def test_format_breaking_slice_id_reads_unknown(self) -> None:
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
                self.assertCountEqual(_section(self._build(root)),
                                      [ONE.replace("SLICE `N6S1`", "SLICE unknown"), ONE])

    def test_undecodable_verdict_refuses_without_echoing_it(self) -> None:
        _fixture(self.root)
        _ends(self.root, GOOD)
        with contextlib.closing(sqlite3.connect(self.root / "build" / "n6" / "kpi.db")) as connection:
            connection.execute("UPDATE n6_slice_end SET verdict = CAST(X'5345435245544d41524bff' AS TEXT)")
            connection.commit()
        code, said = _main(self.root)
        self.assertEqual(code, 2)
        self.assertIn("refused: the KPI database cannot be read", said)
        self.assertNotIn("SECRETMARK", said)

    def test_any_reader_sqlite_error_refuses_without_echoing_it(self) -> None:
        for reader, error in itertools.product(("read_rows", "limited_events", "slice_ends"),
                                               (sqlite3.OperationalError, ValueError, KpiError)):
            with self.subTest(reader=reader, error=error):
                root = Path(tempfile.mkdtemp(dir=self.root))
                _fixture(root)
                with mock.patch.object(pack, reader, side_effect=error("SECRETMARK")):
                    code, said = _main(root)
                self.assertEqual(code, 2)
                self.assertIn("refused: the KPI database cannot be read", said)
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
    reads unknown end to end; a non-finite one refuses with exit 2 and no packet. Each test edits
    the real temp kpi.db with sqlite3 after record(), then runs main()."""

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

    def _unknown(self, field: str) -> str:
        code, said = _main(self.root)
        self.assertEqual(code, 0, said)
        text = _packet(self.root).read_text(encoding="utf-8")
        self.assertIn(f"{field} not stored as a number of its type; read unknown", text)
        return text

    def _m6_line(self, text: str) -> str:
        return next(line for line in text.split("## M6 scenarios", 1)[1].splitlines() if line.startswith("  n6: "))

    def _refused(self) -> None:
        code, said = _main(self.root)
        self.assertEqual(code, 2, said)
        self.assertIn("refused: the KPI database", said)
        self.assertNotIn("Traceback", said)
        self.assertNotIn("inf", said.replace("refused", ""))
        self.assertFalse(_packet(self.root).exists())

    def test_real_fraction_security_incidents_reads_unknown_not_zero(self) -> None:
        self._set("security_incidents", 0.9)
        text = self._unknown("security_incidents")
        self.assertEqual(self._m6_line(text), "  n6: passed=yes post_accept_defects=0 security_incidents=unknown origin=live")

    def test_real_fraction_post_accept_defects_on_a_pinned_case_reads_unknown_not_one(self) -> None:
        self._set("post_accept_defects", 1.5, "CASEA1")
        text = self._unknown("post_accept_defects")
        case = text.split("\nCASE ", 2)[1].splitlines()  # first case is CASEA1
        self.assertIn("CASEA1", case[0])
        self.assertIn("n6: passed=yes post_accept_defects=unknown salih_interventions=1", case[1])

    def test_text_digit_in_a_hand_made_table_reads_unknown(self) -> None:
        self._untyped()
        self._set("security_incidents", "5")
        self.assertIn("security_incidents=unknown", self._m6_line(self._unknown("security_incidents")))

    def test_blob_cell_reads_unknown(self) -> None:
        self._untyped()
        self._set("post_accept_defects", b"5")
        self.assertIn("post_accept_defects=unknown", self._m6_line(self._unknown("post_accept_defects")))

    def test_passed_two_in_a_hand_made_table_reads_unknown_not_yes(self) -> None:
        self._untyped()
        self._set("passed", 2)
        self.assertIn("passed=unknown", self._m6_line(self._unknown("passed")))

    def test_huge_text_integer_stored_real_reads_unknown(self) -> None:
        self._set("security_incidents", "99999999999999999999")
        self.assertIn("security_incidents=unknown", self._m6_line(self._unknown("security_incidents")))

    def test_inf_count_on_a_pinned_case_refuses(self) -> None:
        self._set("security_incidents", float("inf"), "CASEA1")
        self._refused()

    def test_inf_count_on_an_unrelated_slice_refuses(self) -> None:
        self._set("quota_tokens", float("inf"), "OTHER1")
        self._refused()

    def test_negative_inf_finish_seconds_in_a_hand_made_table_refuses(self) -> None:
        self._untyped()  # the real table's CHECK finish_seconds >= 0 already refuses -inf
        self._set("finish_seconds", float("-inf"))
        self._refused()

    def test_inf_passed_in_a_hand_made_table_refuses_not_yes(self) -> None:
        self._untyped()
        self._set("passed", float("inf"))
        self._refused()

    def test_non_finite_refusal_names_the_non_finite_number(self) -> None:
        # N6ROWG21FIX3 sweep: PackError is a ValueError; without the re-raise in _kpi this reads "cannot be read".
        self._untyped()
        self._set("finish_seconds", float("-inf"))
        code, said = _main(self.root)
        self.assertEqual(code, 2, said)
        self.assertIn("refused: the KPI database holds a non-finite number", said)
        self.assertNotIn("cannot be read", said)

    def test_database_without_a_kpi_table_still_builds(self) -> None:
        # N6ROWG21FIX3 sweep: _bad_cells must read no table as no bad cell, as n6_kpi.rows reads no rows.
        with contextlib.closing(sqlite3.connect(self.db)) as c, c:
            c.execute("DROP TABLE n6_kpi_row")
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
    """N6ROWG21FIX2: a row with an unknown cell never reaches the E8 report or the measures table.
    The _left_out tests fail if the E8 filter in build() is removed and most also if the measures-table
    filter is (the row would pair CASEA1 and count); the rest cover the CASE lines and the notes."""

    setUp = KpiCellTypeTest.setUp
    _set = KpiCellTypeTest._set
    _untyped = KpiCellTypeTest._untyped

    def _sections(self) -> tuple[list[str], list[str]]:
        code, said = _main(self.root)
        self.assertEqual(code, 0, said)
        text = _packet(self.root).read_text(encoding="utf-8")
        e8_part = text.split("## E8 report", 1)[1].split("## E8 measures vs N6BASE1", 1)
        e8_lines = [line.strip() for line in e8_part[0].splitlines()]
        table = e8_part[1].split("## Open disagreements", 1)[0].splitlines()
        return e8_lines, table

    def _left_out(self, sid: str = "CASEA1", src: str = "n6") -> None:
        e8_lines, table = self._sections()
        self.assertIn("PAIRED: 1 CASEB1", e8_lines)
        self.assertIn("UNPAIRED (not counted): CASEA1 CASEC1", e8_lines)
        self.assertIn("REASON: set slice CASEA1 lacks an n6 or conveyor row", e8_lines)
        self.assertFalse([line for line in e8_lines if "post_accept_defects is worse" in line], e8_lines)
        self.assertTrue(any(line.startswith("- post_accept_defects: n6 (set)=0; conveyor (set)=0;") for line in table), table)
        self.assertTrue(any(line.startswith("- n: n6 (set)=1; conveyor (set)=1;") for line in table), table)
        self.assertIn(f"KPI row `{sid}`/`{src}`:", _packet(self.root).read_text(encoding="utf-8"))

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
        self._left_out()

    def test_real_fraction_on_the_conveyor_row_stays_out_of_e8_and_the_table(self) -> None:
        with contextlib.closing(sqlite3.connect(self.db)) as c, c:
            c.execute("UPDATE n6_kpi_row SET post_accept_defects = 1.5 WHERE slice_id = 'CASEA1' AND source = 'conveyor'")
        self._left_out(src="conveyor")

    def test_passed_two_stays_out_of_e8_and_the_table(self) -> None:
        self._untyped()
        with contextlib.closing(sqlite3.connect(self.db)) as c, c:
            c.execute("UPDATE n6_kpi_row SET passed = 2 WHERE slice_id = 'CASEA1' AND source = 'n6'")
        self._left_out()

    def test_text_digit_stays_out_of_e8_and_the_table(self) -> None:
        self._untyped()
        with contextlib.closing(sqlite3.connect(self.db)) as c, c:
            c.execute("UPDATE n6_kpi_row SET security_incidents = '0' WHERE slice_id = 'CASEA1' AND source = 'n6'")
        self._left_out()

    def test_blob_on_the_conveyor_row_stays_out_of_e8_and_the_table(self) -> None:
        self._untyped()
        with contextlib.closing(sqlite3.connect(self.db)) as c, c:
            c.execute("UPDATE n6_kpi_row SET finish_seconds = ? WHERE slice_id = 'CASEA1' AND source = 'conveyor'",
                      (b"60",))
        self._left_out(src="conveyor")

    def test_bad_row_outside_the_set_is_not_listed_outside_set(self) -> None:
        # a clean partner row: the filter is keyed on (slice_id, source), so it stays listed
        record(self.db, KpiRow("OTHER1", "conveyor", True, 0, 0, 900, 30.0, 0, AT, origin="live"))
        with contextlib.closing(sqlite3.connect(self.db)) as c, c:
            c.execute("UPDATE n6_kpi_row SET quota_tokens = 0.5 WHERE slice_id = 'OTHER1' AND source = 'n6'")
        e8_lines, _ = self._sections()
        self.assertIn("OUTSIDE SET (not counted): A/n6 OTHER1/conveyor", e8_lines)
        self.assertIn("PAIRED: 2 CASEA1 CASEB1", e8_lines)

    def _text(self) -> str:
        code, said = _main(self.root)
        self.assertEqual(code, 0, said)
        return _packet(self.root).read_text(encoding="utf-8")

    def _case(self, text: str, sid: str, src: str) -> str:
        block = text.split(f"\nCASE `{sid}`\n", 1)[1].splitlines()
        return next(line for line in block if line.startswith(f"  {src}: "))

    def test_bad_passed_cell_on_a_limited_run_slice_raises_no_passed_disagreement(self) -> None:
        # N6ROWG21FIX3 F1: CASEB1 has limited run `run1` verdict PASS; the clean fixture row
        # (passed=0) yields the note (JudgePackTest), a REAL 0.0 reads unknown and must not.
        self._untyped()
        with contextlib.closing(sqlite3.connect(self.db)) as c, c:
            c.execute("UPDATE n6_kpi_row SET passed = 0.0 WHERE slice_id = 'CASEB1' AND source = 'n6'")
        text = self._text()
        self.assertIn("KPI row `CASEB1`/`n6`: passed not stored as a number of its type", text)
        self.assertIn("passed=unknown", self._case(text, "CASEB1", "n6"))
        self.assertNotIn("but the n6 KPI row says passed=", text)

    def test_real_fraction_on_the_conveyor_row_reads_unknown_on_its_case_line(self) -> None:
        # N6ROWG21FIX3 F2: 1.5 would print post_accept_defects=1 through int()
        with contextlib.closing(sqlite3.connect(self.db)) as c, c:
            c.execute("UPDATE n6_kpi_row SET post_accept_defects = 1.5 WHERE slice_id = 'CASEA1' AND source = 'conveyor'")
        line = self._case(self._text(), "CASEA1", "conveyor")
        self.assertIn("post_accept_defects=unknown", line)
        self.assertNotIn("post_accept_defects=1", line)


if __name__ == "__main__":
    unittest.main()
