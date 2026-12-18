"""N6P2EXIT1: the read-only Phase 2 exit check of dev/n6/N6_KIT.md (negative-first)."""

import ast
import contextlib
import dataclasses
import hashlib
import importlib.util
import inspect
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from jarvis import n6_kpi

ROOT = Path(__file__).resolve().parents[1]
T0 = datetime(2026, 11, 7, 9, 0, tzinfo=timezone.utc)
_SPEC = importlib.util.spec_from_file_location("n6_phase_exit", ROOT / "scripts" / "n6_phase_exit.py")
px = importlib.util.module_from_spec(_SPEC)
sys.modules["n6_phase_exit"] = px
_SPEC.loader.exec_module(px)

IDS = [f"S{i:02d}" for i in range(12)]
GROUP = {"n": 20, "accepted": 10, "small_sample": False, "pass_rate": 0.5, "post_accept_failures": 2,
         "kpi_rows_measured": 10, "interventions": 10, "interventions_n": 20,
         "quota_per_accepted": 1000.0, "finish_seconds_median": 100.0}
ROW = n6_kpi.KpiRow("S00", "n6", True, 0, 0, 500, 105.0, 0, T0, "live")
END = {"started_at": 1000.0, "ended_at": 1105.0, "tokens": 500}  # wall time 105 s (threshold 110)
TEST_ID = "tests.test_n6_lease.LeaseTests.test_neg_two_managers_exactly_one_wins"
CI = {"green": True, "accounted": True, "failures": 0, "errors": 0, "skips": [],
      "dispatched": ["tests.test_n6_lease.LeaseTests"], "durations": [[0.1, TEST_ID]]}


def n6dir(root):
    return root / "build" / "n6"


def write_json(path, doc):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc), encoding="utf-8")


def write_baseline(root, group=None, pinned=None):
    data = json.dumps({"version": 1, "groups": {"code/claude": group or GROUP}}).encode()
    n6dir(root).mkdir(parents=True, exist_ok=True)
    (n6dir(root) / "baseline.json").write_bytes(data)
    (n6dir(root) / "baseline.json.sha256").write_text(
        f"{pinned or hashlib.sha256(data).hexdigest()}  baseline.json\n", encoding="ascii")


def record_end(root, sid, **fields):
    with contextlib.closing(sqlite3.connect(n6dir(root) / "kpi.db")) as connection:
        result = n6_kpi.record_slice_end(connection, slice_id=sid, **fields)
    assert result.status == "written" and not result.dropped, result  # a bad seed never passes silently


def seed(root, slices=10, rows=None, tier="T1", ends=None, end=None, **row):
    """ends: how many seeded rows also get an n6_slice_end row (default all); end: its overrides."""
    db = n6dir(root) / "kpi.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    for sid in IDS[:slices]:
        n6_kpi.record_limited(db, n6_kpi.LimitedEvent(sid, "run1", T0, T0, "PASS", "0123abcd"))
    for sid in IDS[:slices if rows is None else rows]:
        n6_kpi.record(db, dataclasses.replace(ROW, slice_id=sid, **row))
    for sid in IDS[:(slices if rows is None else rows) if ends is None else ends]:
        record_end(root, sid, **{**END, **(end or {})})
    write_json(root / "build" / "conveyor" / "backlog.json",
               {"slices": [{"id": sid, "tier": tier} for sid in IDS]})


def full(root, **seeding):
    seed(root, **seeding)
    write_baseline(root)
    write_json(n6dir(root) / "ci-report.json", CI)
    write_json(n6dir(root) / "fallback_drill.json",
               {"kind": "live", "root": str(root), "slice_id": "S00", "lost": 0, "doubled": 0})


def run(root, *argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = px.main(list(argv), root=root)
    text = out.getvalue()
    return code, text, dict(line.split(": ", 1) for line in text.splitlines())


def status(lines, name):
    return lines[name].split(" | ")[0]


def snapshot(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def assert_single_def(case, cls, name):
    """Exactly one real ``def`` binds the name in this file's class body; the method is that def."""
    tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
    body = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == cls.__name__).body
    binds = [type(n) for n in body
             if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name
             or isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in n.targets)
             or isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name) and n.target.id == name]
    case.assertEqual(binds, [ast.FunctionDef], name)
    method = cls.__dict__[name]
    case.assertEqual((method.__qualname__, method.__module__), (f"{cls.__name__}.{name}", __name__))
    case.assertEqual(Path(method.__code__.co_filename).resolve(), Path(__file__).resolve())


def spy(log, on_select=None):
    """sqlite3.connect wrapped: logs each connect and every statement with in_transaction."""
    real = sqlite3.connect

    def connect(*args, **kwargs):
        connection = real(*args, **kwargs)
        log.append(("connect", args, kwargs))

        def trace(sql, c=connection):
            log.append((id(c), sql.lstrip().upper(), c.in_transaction))
            if on_select and sql.lstrip().upper().startswith("SELECT"):
                on_select()
        connection.set_trace_callback(trace)
        return connection
    return mock.patch("sqlite3.connect", connect)


def loosen(db, table, column, value):
    """The table rebuilt with typeless columns (no affinity coercion), then column = value on every row."""
    with contextlib.closing(sqlite3.connect(db)) as connection, connection:
        columns = [row[1] for row in connection.execute(f"PRAGMA table_info({table})")]
        connection.execute(f"ALTER TABLE {table} RENAME TO loose_old")
        connection.execute(f"CREATE TABLE {table} ({', '.join(columns)})")
        connection.execute(f"INSERT INTO {table} SELECT * FROM loose_old")  # nosec B608 - test-constant names
        connection.execute("DROP TABLE loose_old")
        connection.execute(f"UPDATE {table} SET {column} = ?", (value,))  # nosec B608 - test-constant names


def rename(db, *tables):
    """Case-varied table names (SQLite refuses a case-only rename, so via a temp name)."""
    with contextlib.closing(sqlite3.connect(db)) as connection:
        for table in tables:
            connection.execute(f"ALTER TABLE {table} RENAME TO {table}_tmp")
            connection.execute(f"ALTER TABLE {table}_tmp RENAME TO {table.upper()}")


class PhaseExitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_every_criterion_evidenced_is_pass_and_writes_only_the_report(self):
        full(self.root)
        before = snapshot(self.root)
        code, text, lines = run(self.root)
        self.assertEqual(code, 0, text)
        self.assertEqual(lines.pop("OVERALL"), "PASS")
        self.assertEqual(len(lines), 10)
        self.assertTrue(all(v.startswith("PASS | ") for v in lines.values()), text)
        self.assertIn(TEST_ID, lines["TWO_MANAGER"])
        after = snapshot(self.root)
        report = px.REPORT.as_posix()
        self.assertEqual(after.pop(report).decode("utf-8").splitlines(), text.splitlines())
        self.assertEqual(after, before)  # nothing else written, no -wal/-shm, db bytes unchanged

    def test_spec_named_tests_exist_and_are_not_skipped(self):
        # N6EXIT2-PS: the N6EXIT2 spec names these; a rename, removal or skip must fail here
        for name in ("test_neg_false_pass_on_a_limited_slice_still_fails_the_phase",
                     "test_neg_shadow_only_false_pass_row_is_listed_not_counted",
                     "test_neg_security_incident_on_a_shadow_only_row_still_fails",
                     "test_neg_e8d_counted_slice_with_null_tokens_is_not_yet_never_zero",
                     "test_neg_e8e_counted_slice_without_slice_end_times_is_not_yet",
                     "test_neg_shadow_row_zero_quota_and_finish_are_not_read_for_e8",
                     "test_e8e_uses_slice_end_wall_time",
                     "test_neg_any_missing_reading_is_not_yet_never_pass",
                     "test_neg_counted_slice_without_live_kpi_row_is_not_yet",
                     "test_neg_one_false_pass_or_incident_fails_regardless_of_the_rest",
                     "test_neg_rehearsal_drill_is_labelled_rehearsal_not_counted",
                     "test_neg_live_drill_receipt_without_slice_id_is_not_yet",
                     "test_t2_limited_slice_counted",  # N6EXIT2-PSFIX2 G3
                     "test_tierless_limited_slice_counted",
                     "test_limited_slice_without_kpi_row_not_yet",
                     "test_immutable_open_creates_no_side_file",  # N6EXIT2-PSFIX2 F2
                     "test_neg_membership_uses_a_set_built_once"):  # N6EXIT2-PSFIX2-PS F11
            with self.subTest(name=name):
                method = PhaseExitTests.__dict__.get(name)  # on this class, not inherited
                self.assertTrue(callable(method) and method.__name__ == name, name)  # no alias
                self.assertFalse(getattr(method, "__unittest_skip__", False), name)
                self.assertFalse(getattr(method, "__unittest_expecting_failure__", False), name)
                self.assertNotIn("SkipTest", inspect.getsource(method).replace("skipTest", "SkipTest"))
                assert_single_def(self, PhaseExitTests, name)

    def test_neg_one_read_only_connection_and_one_transaction(self):
        # N6EXIT2-PSFIX F1 V3/V4/V7: one ?mode=ro connection, BEGIN first, every read inside it
        full(self.root)
        log = []
        with spy(log):
            code, text, _ = run(self.root)
        self.assertEqual(code, 0, text)
        connects = [entry for entry in log if entry[0] == "connect"]
        self.assertEqual(len(connects), 1, connects)
        (_, args, kwargs), = connects
        self.assertTrue(str(args[0]).startswith("file:")
                        and str(args[0]).endswith("?mode=ro&immutable=1"), args)  # PSFIX2 F2
        self.assertIs(kwargs.get("uri"), True)
        statements = [entry for entry in log if entry[0] != "connect"]
        self.assertEqual(statements[0][1], "BEGIN")
        selects = [entry for entry in statements if entry[1].startswith("SELECT")]
        self.assertTrue(all(in_transaction for _, _, in_transaction in selects), selects)
        for table in ("N6_LIMITED_EVENT", "N6_KPI_ORIGIN", "N6_KPI_ROW", "FROM N6_SLICE_END ORDER"):
            self.assertTrue(any(table in entry[1] for entry in selects), table)
        self.assertFalse([s for s in statements if not s[1].startswith(("BEGIN", "SELECT", "ROLLBACK"))])

    def test_neg_writer_during_the_read_is_refused(self):
        # PSFIX2 F2: immutable=1 takes no lock, so a commit landing between two reads is caught by the
        # before/after (side files, size, mtime, header) check: refused, never a torn snapshot evaluated
        full(self.root)
        db = n6dir(self.root) / "kpi.db"
        writer = sqlite3.connect(db, timeout=0, isolation_level=None)
        self.addCleanup(writer.close)
        log, outcomes = [], []

        def write():
            if not outcomes and sum(1 for e in log if e[0] != "connect" and e[1].startswith("SELECT")) > 1:
                writer.execute("CREATE TABLE probe (x)")
                outcomes.append("committed")
        with spy(log, write):
            code, text, _ = run(self.root)
        self.assertEqual(outcomes, ["committed"])
        self.assertEqual(code, 2, text)
        self.assertIn("changed while being read", text)

    def test_neg_side_file_beside_kpi_db_is_refused(self):
        # PSFIX2 F2: a WAL db or a writer mid-write is never read (immutable=1 would ignore it)
        full(self.root)
        db = n6dir(self.root) / "kpi.db"
        for suffix in ("-wal", "-shm", "-journal"):
            with self.subTest(suffix):
                side = Path(f"{db}{suffix}")
                side.write_bytes(b"")
                try:
                    code, text, _ = run(self.root)
                finally:
                    side.unlink()
                self.assertEqual(code, 2, text)
                self.assertIn(f"a {suffix} file exists beside it", text)

    def test_immutable_open_creates_no_side_file(self):
        # PSFIX2 F2: the TEMP db dir lists the same before, during every SELECT and after the read
        full(self.root)
        db = n6dir(self.root) / "kpi.db"

        def names():
            return tuple(sorted(p.name for p in db.parent.iterdir()))
        before, data, seen = names(), db.read_bytes(), []
        with spy([], lambda: seen.append(names())):
            px.read_db(db)
        self.assertGreater(len(seen), 3)
        self.assertEqual(set(seen) | {names()}, {before})
        self.assertEqual(db.read_bytes(), data)

    def test_neg_kpi_cells_of_a_wrong_type_are_refused(self):
        # PSFIX2 F3: passed only the int 0/1, counters only an exact int in [0, 2**53], ids a str of 1..200
        for column, value in (("passed", "1"), ("passed", 2), ("passed", 1.0),
                              ("post_accept_defects", 0.5), ("post_accept_defects", "0"),
                              ("quota_tokens", 2 ** 53 + 1), ("quota_tokens", -1),
                              ("finish_seconds", -1.0), ("finish_seconds", float("inf")),
                              ("slice_id", 7), ("slice_id", "S" * 201), ("slice_id", "")):
            with self.subTest(column=column, value=value), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                full(root)
                loosen(n6dir(root) / "kpi.db", "n6_kpi_row", column, value)
                code, text, _ = run(root)
                self.assertEqual(code, 2, text)
                self.assertIn(f"{column}: not", text)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            full(root)
            loosen(n6dir(root) / "kpi.db", "n6_kpi_row", "quota_tokens", 2 ** 53)
            code, text, _ = run(root)
            self.assertNotEqual(code, 2, text)  # 2**53 itself is in range
        for check in (px._flag, px._count):
            with self.assertRaises(px.Refused):
                check(True, "x")  # a bool is not an int here

    def test_neg_decoded_budget_and_out_of_memory_are_refused(self):
        # PSFIX2 F7: over the decoded-size budget or a MemoryError -> exit 2, never a traceback or PASS
        full(self.root)
        for patch, needle in ((mock.patch.object(px, "MAX_DECODED", 10), "char budget"),
                              (mock.patch.object(px, "slice_ends", side_effect=MemoryError), "out of memory")):
            with self.subTest(needle), patch:
                code, text, _ = run(self.root)
                self.assertEqual(code, 2, text)
                self.assertIn(needle, text)
                self.assertNotIn("Traceback", text)

    def test_neg_duplicate_refusal_names_an_escaped_cut_id(self):
        # PSFIX2 F10: the refusal is built from the ASCII-escaped id cut to 80 chars, never the raw id
        full(self.root)
        with contextlib.closing(sqlite3.connect(n6dir(self.root) / "kpi.db")) as connection, connection:
            connection.execute("ALTER TABLE n6_slice_end RENAME TO old_end")
            connection.execute("CREATE TABLE n6_slice_end AS SELECT * FROM old_end")
            connection.execute("INSERT INTO n6_slice_end SELECT * FROM old_end WHERE slice_id = 'S00'")
            connection.execute("DROP TABLE old_end")
            connection.execute("UPDATE n6_slice_end SET slice_id = ? WHERE slice_id = 'S00'", ("ğ" * 100 + "\n",))
        code, text, _ = run(self.root)
        self.assertEqual(code, 2, text)
        self.assertTrue(text.isascii(), text)
        line = next(row for row in text.splitlines() if "duplicate slice_id " in row)
        self.assertEqual(line.split("duplicate slice_id ", 1)[1], ("\\u011f" * 14)[:80])

    def test_neg_absent_kpi_db_is_not_created(self):
        # F1 V6
        full(self.root)
        db = n6dir(self.root) / "kpi.db"
        db.unlink()
        code, text, lines = run(self.root)
        self.assertEqual((code, lines["OVERALL"]), (1, "NOT_YET"), text)
        self.assertFalse(db.exists())

    def test_neg_kpi_db_over_the_caps_or_not_sqlite_is_refused(self):
        # F1 V8 / F5 (CK09): size, per-table rows and the header are checked before any reading
        full(self.root)
        record_end(self.root, "S10", **END)
        record_end(self.root, "S11", **END)  # 12 slice ends, 10 events, 10 rows
        db = n6dir(self.root) / "kpi.db"
        for name, value, needle in (("MAX_DB_BYTES", db.stat().st_size - 1, "byte cap"),
                                    ("MAX_ROWS", 9, "n6_limited_event: more than 9 rows"),
                                    ("MAX_ROWS", 11, "n6_slice_end: more than 11 rows")):
            with self.subTest(needle=needle), mock.patch.object(px, name, value):
                code, text, _ = run(self.root)
                self.assertEqual(code, 2, text)
                self.assertIn(needle, text)
        db.write_bytes(b"not an sqlite file" + bytes(100))
        code, text, _ = run(self.root)
        self.assertEqual(code, 2, text)
        self.assertIn("not an SQLite database", text)

    def test_neg_duplicate_slice_end_is_refused(self):
        # F9: a slice_end table without its UNIQUE must not let a second row overwrite the first
        full(self.root)
        with contextlib.closing(sqlite3.connect(n6dir(self.root) / "kpi.db")) as connection, connection:
            connection.execute("ALTER TABLE n6_slice_end RENAME TO old_end")
            connection.execute("CREATE TABLE n6_slice_end AS SELECT * FROM old_end")
            connection.execute("INSERT INTO n6_slice_end SELECT * FROM old_end WHERE slice_id = 'S00'")
            connection.execute("DROP TABLE old_end")
        code, text, _ = run(self.root)
        self.assertEqual(code, 2, text)
        self.assertIn("duplicate slice_id S00", text)

    def test_neg_case_varied_table_names_are_read_or_refused(self):
        # F7: the sqlite_master lookup is NOCASE; n6_kpi.slice_ends is not, so that one fails closed
        full(self.root)
        db = n6dir(self.root) / "kpi.db"
        rename(db, "n6_limited_event", "n6_kpi_origin", "n6_kpi_row")
        code, text, lines = run(self.root)
        self.assertEqual((code, lines["OVERALL"]), (0, "PASS"), text)
        rename(db, "n6_slice_end")
        code, text, _ = run(self.root)
        self.assertEqual(code, 2, text)
        self.assertIn("n6_slice_end: read 0 of 10 rows", text)

    def test_neg_sqlite_error_text_is_ascii_and_truncated(self):
        # F10
        full(self.root)
        with mock.patch.object(px, "slice_ends", side_effect=sqlite3.OperationalError("ğ" * 500)):
            code, text, _ = run(self.root)
        self.assertEqual(code, 2, text)
        self.assertTrue(text.isascii(), text)
        self.assertIn("\\u011f", text)
        self.assertLess(text.count("\\u011f"), 40)  # 200 escaped characters, not 500 escapes

    def test_neg_nine_slices_is_not_yet(self):
        full(self.root, slices=9)
        code, text, lines = run(self.root)
        self.assertEqual((code, status(lines, "SLICES"), lines["OVERALL"]), (1, "NOT_YET", "NOT_YET"))
        self.assertIn("9 N6-run slices", lines["SLICES"])

    def test_t2_limited_slice_counted(self):
        # N6EXIT2-PSFIX2 G3: every slice with an n6_limited record counts, whatever its tier
        full(self.root, tier="T2")
        code, text, lines = run(self.root)
        self.assertEqual((code, status(lines, "SLICES"), lines["OVERALL"]), (0, "PASS", "PASS"), text)
        self.assertIn("10 N6-run slices", lines["SLICES"])
        self.assertIn("tier unknown (counted): S00", lines["SLICES"])

    def test_tierless_limited_slice_counted(self):
        # G3: a limited slice missing from the backlog, or listed without a tier, still counts
        for name, slices in (("not listed", []), ("no tier", [{"id": sid} for sid in IDS])):
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                full(root)
                write_json(root / "build" / "conveyor" / "backlog.json", {"slices": slices})
                code, text, lines = run(root)
                self.assertEqual((code, status(lines, "SLICES"), lines["OVERALL"]), (0, "PASS", "PASS"), text)
                self.assertIn("10 N6-run slices", lines["SLICES"])

    def test_limited_slice_without_kpi_row_not_yet(self):
        # G3: a limited slice (any tier) with no live kpi row makes what it feeds NOT_YET, never PASS
        full(self.root)
        n6_kpi.record_limited(n6dir(self.root) / "kpi.db",
                              n6_kpi.LimitedEvent("S10", "run1", T0, T0, "PASS", "0123abcd"))
        code, text, lines = run(self.root)
        self.assertEqual((code, status(lines, "SLICES"), lines["OVERALL"]), (1, "PASS", "NOT_YET"), text)
        for key in ("E8a_PASS_RATE", "E8b_POST_ACCEPT", "E8c_INTERVENTIONS", "E8d_QUOTA", "E8e_FINISH",
                    "FALSE_PASS", "SECURITY"):
            self.assertEqual(status(lines, key), "NOT_YET", key)
        self.assertIn("no live n6 kpi row for S10", lines["E8a_PASS_RATE"])

    def test_neg_any_missing_reading_is_not_yet_never_pass(self):
        def no(name):
            return lambda root: (n6dir(root) / name).unlink()
        cases = {
            "E8d_QUOTA": lambda root: write_baseline(root, dict(GROUP, quota_per_accepted="missing")),
            "E8a_PASS_RATE": lambda root: write_baseline(root, dict(GROUP, small_sample=True)),
            "E8e_FINISH": lambda root: write_baseline(root, dict(GROUP, finish_seconds_median=90.0)),
            "E8c_INTERVENTIONS": no("baseline.json"),
            "TWO_MANAGER": no("ci-report.json"),
            "FALLBACK_DRILL": no("fallback_drill.json"),
            "SLICES": no("kpi.db"),
        }
        for name, knock in cases.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                full(root)
                knock(root)
                code, text, lines = run(root)
                self.assertEqual((code, status(lines, name), lines["OVERALL"]), (1, "NOT_YET", "NOT_YET"), text)
        for name, ci in (("skipped", dict(CI, skips=[[TEST_ID, "no"]])), ("red", dict(CI, green=False)),
                         ("failures", dict(CI, failures=1)), ("bool zero", dict(CI, errors=False)),
                         ("absent", dict(CI, dispatched=[], durations=[]))):
            with self.subTest(ci=name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                full(root)
                write_json(n6dir(root) / "ci-report.json", ci)
                code, text, lines = run(root)
                self.assertEqual((code, status(lines, "TWO_MANAGER"), lines["OVERALL"]), (1, "NOT_YET", "NOT_YET"))

    def test_neg_counted_slice_without_live_kpi_row_is_not_yet(self):
        for name, seeding in (("no row", {"rows": 9}), ("sweep origin", {"origin": "sweep"})):
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                full(root, **seeding)
                code, text, lines = run(root)
                self.assertEqual(lines["OVERALL"], "NOT_YET", text)
                for key in ("E8a_PASS_RATE", "E8b_POST_ACCEPT", "E8c_INTERVENTIONS", "E8d_QUOTA", "E8e_FINISH"):
                    self.assertEqual(status(lines, key), "NOT_YET")
                self.assertIn("no live n6 kpi row for", lines["E8a_PASS_RATE"])

    def test_neg_one_false_pass_or_incident_fails_regardless_of_the_rest(self):
        for name, seeding in (("false pass", {"post_accept_defects": 1}), ("incident", {"security_incidents": 1})):
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                full(root, **seeding)
                code, text, lines = run(root)
                self.assertEqual((code, lines["OVERALL"]), (1, "FAIL"), text)
            with self.subTest(name + ", nothing else evidenced"), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                seed(root, slices=1, **seeding)
                code, text, lines = run(root)
                self.assertEqual((code, lines["OVERALL"]), (1, "FAIL"), text)

    def test_neg_false_pass_on_a_limited_slice_still_fails_the_phase(self):
        full(self.root)
        db = n6dir(self.root) / "kpi.db"
        n6_kpi.record_limited(db, n6_kpi.LimitedEvent("S10", "run2", T0, T0, "PASS", "0123abcd"))
        n6_kpi.record(db, dataclasses.replace(ROW, slice_id="S10", post_accept_defects=1, origin="sweep"))
        write_json(self.root / "build" / "conveyor" / "backlog.json",  # S10 is T2: limited, not T1-counted
                   {"slices": [{"id": sid, "tier": "T2" if sid == "S10" else "T1"} for sid in IDS]})
        code, text, lines = run(self.root)
        self.assertEqual((code, status(lines, "FALSE_PASS"), lines["OVERALL"]), (1, "FAIL", "FAIL"), text)
        self.assertIn("1 over 11 limited slices: S10;", lines["FALSE_PASS"])

    def test_neg_shadow_only_false_pass_row_is_listed_not_counted(self):
        full(self.root)
        n6_kpi.record(n6dir(self.root) / "kpi.db",
                      dataclasses.replace(ROW, slice_id="S11", post_accept_defects=1, origin="sweep"))
        code, text, lines = run(self.root)
        self.assertEqual((code, status(lines, "FALSE_PASS"), lines["OVERALL"]), (0, "PASS", "PASS"), text)
        self.assertIn("0 over 10 limited slices: none;", lines["FALSE_PASS"])
        self.assertIn("shadow-only rows not in the limited window: S11", lines["FALSE_PASS"])

    def test_neg_membership_uses_a_set_built_once(self):
        # N6EXIT2-PSFIX2-PS F11: limited/live/ends lookups hash into containers built once; a list,
        # tuple or per-row rebuilt set costs n*m compares or hashes, counted here (no timing)
        class Counted(str):
            calls = 0

            def __eq__(self, other):
                Counted.calls += 1
                return str.__eq__(self, other)

            def __hash__(self):
                Counted.calls += 1
                return str.__hash__(self)

            def __ne__(self, other):  # an `all(s != x ...)` scan
                Counted.calls += 1
                return str.__ne__(self, other)

        full(self.root)
        n, m = 1500, 1500
        real = px.read_db

        def fresh(prefix, count):  # read_db yields a distinct str object per table row
            return [Counted(f"{prefix}{i:04d}") for i in range(count)]

        def big(db):
            events, _, _ = real(db)
            rows = [dataclasses.replace(ROW, slice_id=s, post_accept_defects=int(i == 0))
                    for i, s in enumerate(fresh("L", n))]
            rows += [dataclasses.replace(ROW, slice_id=s, post_accept_defects=1, origin="sweep")
                     for s in fresh("W", m)]
            ends = {s: n6_kpi.SliceEnd(s, **END) for s in fresh("L", n)}
            out = [dataclasses.replace(events[0], slice_id=s) for s in fresh("L", n)]
            Counted.calls = 0
            return out, rows, ends

        with mock.patch.object(px, "read_db", big):
            _, text, lines = run(self.root)
        self.assertLess(Counted.calls, 40 * (n + m), Counted.calls)  # quadratic is >= n*m
        self.assertEqual(status(lines, "FALSE_PASS"), "FAIL", text)
        self.assertIn(f"1 over {n} limited slices: L0000;", lines["FALSE_PASS"])
        self.assertTrue(lines["FALSE_PASS"].endswith(" W1498 W1499"), text)
        self.assertIn(f"{n} N6-run slices", lines["SLICES"])
        # a per-row copy (set(live), dict(ends), set(limited)) reuses stored hashes so the count
        # misses it: every membership test here must hit a bare name built once
        for fn in (px.evaluate, px.n6_rates, px.end_gaps):
            for node in ast.walk(ast.parse(inspect.getsource(fn))):
                if isinstance(node, ast.Compare):
                    for op, right in zip(node.ops, node.comparators):
                        if isinstance(op, (ast.In, ast.NotIn)):
                            self.assertIsInstance(right, (ast.Name, ast.Attribute),
                                                  (fn.__name__, ast.unparse(node)))

    def test_neg_security_incident_on_a_shadow_only_row_still_fails(self):
        full(self.root)
        n6_kpi.record(n6dir(self.root) / "kpi.db",
                      dataclasses.replace(ROW, slice_id="S11", security_incidents=1, origin="sweep"))
        code, text, lines = run(self.root)
        self.assertEqual((code, status(lines, "SECURITY"), lines["OVERALL"]), (1, "FAIL", "FAIL"), text)
        self.assertIn("1 over 11 n6 rows: S11", lines["SECURITY"])

    def test_neg_e8d_counted_slice_with_null_tokens_is_not_yet_never_zero(self):
        full(self.root, ends=9)
        record_end(self.root, "S09", started_at=1000.0, ended_at=1105.0)  # tokens NULL
        code, text, lines = run(self.root)
        self.assertEqual((code, status(lines, "E8d_QUOTA"), lines["OVERALL"]), (1, "NOT_YET", "NOT_YET"), text)
        self.assertIn("missing tokens: S09", lines["E8d_QUOTA"])
        self.assertNotIn("n6 ", lines["E8d_QUOTA"])  # no partial or zero reading is shown
        self.assertEqual(status(lines, "E8e_FINISH"), "PASS", text)

    def test_neg_e8e_counted_slice_without_slice_end_times_is_not_yet(self):
        with self.subTest("no slice_end row"), tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            full(root, ends=9)
            code, text, lines = run(root)
            self.assertEqual(lines["OVERALL"], "NOT_YET", text)
            for key in ("E8d_QUOTA", "E8e_FINISH"):
                self.assertEqual(status(lines, key), "NOT_YET", text)
                self.assertIn("missing slice_end: S09", lines[key])
        with self.subTest("NULL started_at and ended_at"), tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            full(root, ends=9)
            record_end(root, "S09", tokens=500)
            code, text, lines = run(root)
            self.assertEqual((status(lines, "E8e_FINISH"), lines["OVERALL"]), ("NOT_YET", "NOT_YET"), text)
            self.assertIn("missing started_at: S09", lines["E8e_FINISH"])
            self.assertIn("missing ended_at: S09", lines["E8e_FINISH"])
            self.assertEqual(status(lines, "E8d_QUOTA"), "PASS", text)

    def test_neg_shadow_row_zero_quota_and_finish_are_not_read_for_e8(self):
        full(self.root, quota_tokens=0, finish_seconds=0.0, end={"tokens": 5000, "ended_at": 1500.0})
        code, text, lines = run(self.root)
        self.assertEqual(lines["OVERALL"], "NOT_YET", text)
        self.assertEqual(status(lines, "E8d_QUOTA"), "NOT_YET")
        self.assertIn("n6 5000 vs", lines["E8d_QUOTA"])
        self.assertEqual(status(lines, "E8e_FINISH"), "NOT_YET")
        self.assertIn("n6 500 vs", lines["E8e_FINISH"])

    def test_e8e_uses_slice_end_wall_time(self):
        full(self.root, finish_seconds=999.0)
        code, text, lines = run(self.root)
        self.assertEqual((code, status(lines, "E8e_FINISH")), (0, "PASS"), text)
        self.assertIn("n6 105 vs", lines["E8e_FINISH"])
        with self.subTest("slow wall time"), tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            full(root, end={"ended_at": 1200.0})
            code, text, lines = run(root)
            self.assertEqual((status(lines, "E8e_FINISH"), lines["OVERALL"]), ("NOT_YET", "NOT_YET"), text)
            self.assertIn("n6 200 vs", lines["E8e_FINISH"])

    def test_neg_baseline_hash_mismatch_refuses_and_writes_nothing(self):
        full(self.root)
        write_baseline(self.root, pinned="0" * 64)
        before = snapshot(self.root)
        code, text, _ = run(self.root)
        self.assertEqual(code, 2)
        self.assertTrue(text.startswith("REFUSED: baseline hash mismatch"), text)
        self.assertNotIn("OVERALL", text)
        self.assertEqual(snapshot(self.root), before)
        (n6dir(self.root) / "baseline.json.sha256").write_text("garbage\n", encoding="ascii")
        self.assertEqual(run(self.root)[0], 2)
        self.assertFalse((self.root / px.REPORT).exists())

    def test_neg_rehearsal_drill_is_labelled_rehearsal_not_counted(self):
        full(self.root)
        with tempfile.TemporaryDirectory() as copy:
            for receipt in ({"kind": "rehearsal", "root": str(self.root), "lost": 0, "doubled": 0},
                            {"kind": "live", "root": copy, "lost": 0, "doubled": 0},
                            {"lost": 0, "doubled": 0}):
                with self.subTest(receipt=receipt):
                    write_json(n6dir(self.root) / "fallback_drill.json", receipt)
                    code, text, lines = run(self.root)
                    self.assertEqual((code, status(lines, "FALLBACK_DRILL"), lines["OVERALL"]),
                                     (1, "NOT_YET", "NOT_YET"))
                    self.assertIn("rehearsal", lines["FALLBACK_DRILL"])
                    self.assertIn("not counted as the live drill", lines["FALLBACK_DRILL"])
        write_json(n6dir(self.root) / "fallback_drill.json", {"kind": "live", "root": str(self.root),
                                                             "lost": 1, "doubled": 0})
        self.assertEqual(status(run(self.root)[2], "FALLBACK_DRILL"), "NOT_YET")

    def test_neg_operator_database_is_never_opened(self):
        full(self.root)
        for db in (self.root / "data" / "jarvis.db", self.root / "data" / "other.db", self.root / "x" / "jarvis.db"):
            with self.subTest(db=db.as_posix()):
                code, text, _ = run(self.root, "--db", str(db))
                self.assertEqual(code, 2, text)
                self.assertFalse(db.exists())
                self.assertFalse(db.parent.exists())
        self.assertFalse((self.root / px.REPORT).exists())

    def test_neg_live_drill_receipt_without_slice_id_is_not_yet(self):
        full(self.root)
        base = {"kind": "live", "root": str(self.root), "lost": 0, "doubled": 0}
        for name, extra in (("absent", {}), ("null", {"slice_id": None}), ("empty", {"slice_id": ""}),
                            ("blank", {"slice_id": "   "}), ("int", {"slice_id": 0}), ("list", {"slice_id": ["S00"]}),
                            ("zero-width", {"slice_id": "​"}), ("lone surrogate", {"slice_id": "\ud800"})):
            with self.subTest(name):
                write_json(n6dir(self.root) / "fallback_drill.json", dict(base, **extra))
                code, text, lines = run(self.root)
                self.assertEqual((code, status(lines, "FALLBACK_DRILL"), lines["OVERALL"]),
                                 (1, "NOT_YET", "NOT_YET"), text)
                self.assertIn("no slice_id", lines["FALLBACK_DRILL"])

    def test_neg_malformed_input_is_refused_exit_2_and_writes_nothing(self):
        def ci(**fields):
            return lambda root: write_json(n6dir(root) / "ci-report.json", dict(CI, **fields))

        def base(**fields):
            return lambda root: write_baseline(root, dict(GROUP, **fields))

        def raw_baseline(text):  # JSON json.dumps cannot write (a huge int)
            def knock(root):
                data = text.encode()
                (n6dir(root) / "baseline.json").write_bytes(data)
                (n6dir(root) / "baseline.json.sha256").write_text(
                    f"{hashlib.sha256(data).hexdigest()}  baseline.json\n", encoding="ascii")
            return knock

        group = json.dumps(GROUP)[:-1]
        cases = {
            "dispatched=1": ci(dispatched=1), "dispatched str": ci(dispatched="x"), "dispatched dict": ci(dispatched={}),
            "dispatched [1]": ci(dispatched=[1]), "skips [[[]]]": ci(skips=[[[]]]), "skips 1": ci(skips=1),
            "skips [[]]": ci(skips=[[]]), "durations [[1, []]]": ci(durations=[[1, []]]),
            "durations [1]": ci(durations=[1]), "durations str seconds": ci(durations=[["x", TEST_ID]]),
            "durations NaN seconds": ci(durations=[[float("nan"), TEST_ID]]),
            "ci deep nesting": lambda root: (n6dir(root) / "ci-report.json").write_text(
                "[" * 200000 + "]" * 200000, encoding="utf-8"),
            "pass_rate 10**400": raw_baseline(
                '{"version": 1, "groups": {"code/claude": ' + group + ', "pass_rate": 1' + "0" * 400 + "}}}"),
            "pass_rate NaN": base(pass_rate=float("nan")), "finish Infinity": base(finish_seconds_median=float("inf")),
            "pass_rate -1": base(pass_rate=-1), "pass_rate 1.5": base(pass_rate=1.5),
            "interventions -1": base(interventions=-1), "finish 1.7e308 x 1.10": base(finish_seconds_median=1.7e308),
            "ratio 1e300/1e-300": base(post_accept_failures=1e300, kpi_rows_measured=1e-300),
        }
        for name, knock in cases.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                full(root)
                knock(root)
                before = snapshot(root)
                code, text, _ = run(root)
                self.assertEqual(code, 2, text)
                self.assertTrue(text.startswith("REFUSED: "), text)
                self.assertNotIn("OVERALL", text)
                self.assertEqual(snapshot(root), before)

    def test_two_manager_pass_states_the_ci_record_has_no_tree_identity(self):
        full(self.root)
        code, text, lines = run(self.root)
        self.assertEqual(code, 0, text)
        self.assertIn("no commit/tree identity", lines["TWO_MANAGER"])

    def test_non_ascii_evidence_is_escaped_so_no_stdout_encoding_crashes(self):
        full(self.root)
        write_json(n6dir(self.root) / "fallback_drill.json",
                   {"kind": "live", "root": str(self.root), "slice_id": "日本", "lost": 0, "doubled": 0})
        code, text, lines = run(self.root)
        self.assertEqual(code, 0, text)
        self.assertTrue(text.isascii(), text)
        self.assertIn("\\u65e5", lines["FALLBACK_DRILL"])


if __name__ == "__main__":
    unittest.main()
