"""N6BASE1: E8 conveyor baseline per lane class and writer, recomputed read-only."""

import ast
import contextlib
import hashlib
import importlib.util
import inspect
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from jarvis import n6_kpi

ROOT = Path(__file__).resolve().parents[1]
T0 = datetime(2026, 11, 1, 9, 0)
_SPEC = importlib.util.spec_from_file_location("n6_baseline", ROOT / "scripts" / "n6_baseline.py")
nb = importlib.util.module_from_spec(_SPEC)
sys.modules["n6_baseline"] = nb
_SPEC.loader.exec_module(nb)
MEASURES = ("pass_rate", "post_accept_failures", "interventions", "quota_per_accepted",
            "finish_seconds_median")


def lane(name, minutes, status="PASS", route="slice model", start=0, salih=0, codex_commit=False,
         extra=()):
    t = T0 + timedelta(hours=start)
    out = [{"event": "dispatch", "lane": name, "ts": t.isoformat(), "route": route}]
    out += [{"event": "reader", "lane": name, "reading": {"kind": "needs_salih"}}] * salih
    out += [dict(e, lane=name) for e in extra]
    if codex_commit:
        out.append({"event": "codex_commit", "lane": name})
    if status is not None:
        end = t + timedelta(minutes=minutes)
        out.append({"event": "finish", "lane": name, "ts": end.isoformat(), "status": status})
    return out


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


def spy(log):
    """sqlite3.connect wrapped: logs each connect and every statement with in_transaction."""
    real = sqlite3.connect

    def connect(*args, **kwargs):
        connection = real(*args, **kwargs)
        log.append(("connect", args, kwargs))
        connection.set_trace_callback(lambda sql, c=connection: log.append(
            (id(c), sql.lstrip().upper(), c.in_transaction)))
        return connection
    return mock.patch("sqlite3.connect", connect)


def rename(db, *tables):
    """Case-varied table names (SQLite refuses a case-only rename, so via a temp name)."""
    with contextlib.closing(sqlite3.connect(db)) as connection:
        for table in tables:
            connection.execute(f"ALTER TABLE {table} RENAME TO {table}_tmp")
            connection.execute(f"ALTER TABLE {table}_tmp RENAME TO {table.upper()}")


class Fixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.events = self.root / "build" / "conveyor" / "events.jsonl"
        self.kpi = self.root / "build" / "n6" / "kpi.db"
        self.out = self.root / "build" / "n6" / "baseline.json"
        self.events.parent.mkdir(parents=True)
        self.kpi.parent.mkdir(parents=True)
        home = mock.patch.object(nb, "OPERATOR_HOME", self.root / "home" / ".jarvis")
        home.start()
        self.addCleanup(home.stop)

    def tearDown(self):
        self._tmp.cleanup()

    def run_out(self, *argv, root=None):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = nb.main(list(argv), root=root or self.root)
        return code, buf.getvalue()

    def snapshot(self):
        return {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}

    def ledger(self, *lanes, raw=b""):
        lines = [json.dumps(e) for group in lanes for e in group]
        self.events.write_bytes("".join(x + "\n" for x in lines).encode() + raw)

    def kpi_row(self, name, post, quota):
        n6_kpi.record(self.kpi, n6_kpi.KpiRow(name, "conveyor", True, post, 0, quota, 1.0, 0,
                                              datetime(2026, 11, 2, tzinfo=timezone.utc)))

    def run_main(self, *argv):
        with contextlib.redirect_stdout(io.StringIO()):
            return nb.main(list(argv), root=self.root)

    def doc(self, *argv):
        self.assertEqual(self.run_main(*argv), 0)
        return json.loads(self.out.read_bytes())

    def standard(self):
        self.ledger(lane("A1", 10), lane("A2", 20), lane("A3", 30, status="BLOCKED", salih=1),
                    lane("CDX-A1", 5, route="Codex wrapper"), lane("CODEX1", 40, codex_commit=True))
        self.kpi_row("A1", 1, 100)
        self.kpi_row("A2", 0, 300)


class AcceptanceTests(Fixture):
    def test_every_measure_and_n_per_class_and_writer(self):
        self.standard()
        groups = self.doc()["groups"]
        self.assertEqual(sorted(groups), ["code/claude", "code/codex", "review/claude", "review/codex"])
        for group in groups.values():
            for key in MEASURES + ("n", "small_sample", "kpi_rows_measured"):
                self.assertIn(key, group)
        code = groups["code/claude"]
        self.assertEqual((code["n"], code["accepted"], code["pass_rate"]), (3, 2, 0.666667))
        self.assertEqual((code["post_accept_failures"], code["quota_per_accepted"]), (1, 200.0))
        self.assertEqual((code["interventions"], code["interventions_n"]), (1, 1))
        self.assertEqual(code["finish_seconds_median"], 1200.0)
        self.assertEqual(groups["review/claude"]["n"], 1)  # "Codex wrapper" is a Claude CDX lane
        self.assertEqual(groups["review/codex"]["n"], 0)
        self.assertEqual(groups["code/codex"]["n"], 1)
        self.assertEqual(groups["code/codex"]["finish_seconds_median"], 2400.0)

    def test_accepted_is_conveyor_good_and_writer_from_ledger(self):
        self.ledger(lane("A1", 10, status="COMPLETE"), lane("A2", 10, status="DONE"),
                    lane("A3", 10, status="FAILED"),
                    lane("AUTO1", 10, status="BLOCKED", extra=[{"event": "route", "worker": "codex"}]),
                    lane("J1", 10, extra=[{"event": "jules_state", "new": "RUNNING"}]),
                    lane("J2", 10, extra=[{"event": "route", "worker": "jules"}]))
        doc = self.doc()
        code, codex = doc["groups"]["code/claude"], doc["groups"]["code/codex"]
        self.assertEqual((code["n"], code["accepted"], code["pass_rate"]), (3, 2, 0.666667))
        self.assertEqual((codex["n"], codex["accepted"], codex["pass_rate"]), (1, 0, 0.0))
        self.assertEqual(doc["excluded"], {"jules_lane": 2})

    def test_rerun_is_byte_identical_and_hash_file_matches(self):
        self.standard()
        self.assertEqual(self.run_main(), 0)
        first = self.out.read_bytes()
        sums = self.out.with_name("baseline.json.sha256")
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.out.read_bytes(), first)
        self.assertEqual(sums.read_bytes(),
                         f"{hashlib.sha256(first).hexdigest()}  baseline.json\n".encode())

    def test_window_and_source_files_recorded(self):
        self.ledger(lane("OLD1", 5, start=-48), lane("A1", 10), lane("LATE1", 5, start=48))
        self.kpi_row("A1", 0, 50)
        doc = self.doc("--since", "2026-11-01T00:00:00", "--until", "2026-11-02T00:00:00")
        self.assertEqual(doc["window"], {"since": "2026-11-01T00:00:00", "until": "2026-11-02T00:00:00",
                                         "first_dispatch": "2026-11-01T09:00:00",
                                         "last_finish": "2026-11-01T09:10:00"})
        self.assertEqual(doc["excluded"], {"outside_window": 2})
        events = doc["sources"]["events"]
        self.assertEqual(events["path"], str(self.events.resolve()))
        self.assertEqual(events["sha256"], hashlib.sha256(self.events.read_bytes()).hexdigest())
        self.assertEqual(events["lines"], 6)
        kpi = doc["sources"]["kpi_db"]
        self.assertEqual((kpi["path"], kpi["present"], kpi["conveyor_rows"]),
                         (str(self.kpi.resolve()), True, 1))
        self.assertEqual(kpi["sha256"], hashlib.sha256(self.kpi.read_bytes()).hexdigest())


class NegativeTests(Fixture):
    def test_missing_measure_is_missing_never_zero(self):
        self.ledger(lane("A1", 10), lane("A2", 20))  # no kpi.db at all
        doc = self.doc()
        code = doc["groups"]["code/claude"]
        for key in ("post_accept_failures", "quota_per_accepted", "interventions"):
            self.assertEqual(code[key], "missing")  # no reader event either: not 0
        self.assertEqual((code["kpi_rows_measured"], code["interventions_n"]), (0, 0))
        for key in MEASURES:  # an empty group has no reading at all
            self.assertEqual(doc["groups"]["review/claude"][key], "missing")
        self.assertFalse(self.kpi.exists())  # never created by the read
        self.assertEqual(doc["sources"]["kpi_db"]["sha256"], "missing")

    def test_n_below_ten_is_small_sample(self):
        self.ledger(*(lane(f"A{i}", 10) for i in range(9)), *(lane(f"CDX-{i}", 10) for i in range(10)))
        groups = self.doc()["groups"]
        self.assertEqual((groups["code/claude"]["n"], groups["code/claude"]["small_sample"]), (9, True))
        self.assertEqual((groups["review/claude"]["n"], groups["review/claude"]["small_sample"]),
                         (10, False))

    def test_fix_and_int_lanes_are_not_slices(self):
        self.ledger(lane("INT-A1", 5), lane("DRY-1", 5), lane("A1FIX", 5), lane("INT-A1-AFX", 5),
                    lane("B1-S", 5), lane("MERGE1", 5, route="integration"), lane("A1", 5))
        doc = self.doc()
        self.assertEqual(doc["excluded"], {"fix_lane": 3, "int_lane": 3})
        self.assertEqual(sum(g["n"] for g in doc["groups"].values()), 1)

    def limited(self, *names):
        t = datetime(2026, 11, 1, 9, 0, tzinfo=timezone.utc)
        for name in names:
            n6_kpi.record_limited(self.kpi, n6_kpi.LimitedEvent(name, "run1", t, t, "PASS", "0123abcd"))

    def test_neg_n6_run_slice_is_excluded_from_the_baseline(self):
        # N6EXIT2-PSFIX F3: A1 and A2 differ in status and time, so the kept lane is provably A1
        self.ledger(lane("A1", 10), lane("A2", 30, status="BLOCKED"))
        self.limited("A2")
        before = self.kpi.read_bytes()
        doc = self.doc()
        self.assertEqual(doc["excluded"], {"n6_run": 1})  # N6 is never measured against itself
        code = doc["groups"]["code/claude"]
        self.assertEqual((code["n"], code["accepted"], code["pass_rate"], code["finish_seconds_median"]),
                         (1, 1, 1.0, 600.0))  # A2 kept instead would read (1, 0, 0.0, 1800.0)
        self.assertEqual(self.kpi.read_bytes(), before)  # read-only

    def test_neg_n6_run_membership_uses_a_set_built_once(self):
        # N6EXIT2-PSFIX2-PS F11: `name in limited` hits the frozenset load_kpi_db builds once; a
        # list, tuple or per-lane rebuilt set costs n*m compares or hashes, counted here (no timing)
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

        self.limited("A1")
        self.assertIs(type(nb.load_kpi_db(self.kpi)[1]), frozenset)
        n, m = 1500, 1500
        events = [e for i in range(n) for e in lane(f"A{i}", 10)]
        class Limited(frozenset):
            hits = 0

            def __contains__(self, item):
                Limited.hits += 1
                return frozenset.__contains__(self, item)

        limited = Limited([Counted(f"A{i}") for i in range(0, n, 2)] + [Counted(f"X{i}") for i in range(m)])
        Counted.calls = 0
        doc = nb.compute(events, {}, limited=limited)
        self.assertLess(Counted.calls, 4 * (n + m), Counted.calls)  # quadratic is >= n*m
        # a per-lane set(limited) copies stored hashes (no __hash__ call): the given set is never asked
        self.assertEqual(Limited.hits, n)
        self.assertEqual(doc["excluded"], {"n6_run": n // 2})
        self.assertEqual(doc["groups"]["code/claude"]["n"], n // 2)
        # a per-lane copy of a container built once reuses stored hashes so the count misses it
        for fn in (nb.compute, nb._group):
            for node in ast.walk(ast.parse(inspect.getsource(fn))):
                if isinstance(node, ast.Compare):
                    for op, right in zip(node.ops, node.comparators):
                        if isinstance(op, (ast.In, ast.NotIn)):
                            self.assertIsInstance(right, (ast.Name, ast.Attribute),
                                                  (fn.__name__, ast.unparse(node)))
        # build() hands compute the frozenset load_kpi_db built, not a sorted or listed copy
        self.events.write_text("", encoding="utf-8")
        with mock.patch.object(nb, "compute", wraps=nb.compute) as spy:
            nb.build(self.events, self.kpi, self.root)
        self.assertIs(type(spy.call_args.args[4]), frozenset)

    def test_neg_case_varied_tables_are_still_read(self):
        # F7: the sqlite_master lookup is NOCASE
        self.ledger(lane("A1", 10), lane("A2", 10))
        self.limited("A2")
        self.kpi_row("A1", 1, 100)
        rename(self.kpi, "n6_limited_event", "n6_kpi_row")
        doc = self.doc()
        self.assertEqual(doc["excluded"], {"n6_run": 1})
        self.assertEqual(doc["groups"]["code/claude"]["kpi_rows_measured"], 1)

    def test_neg_kpi_db_over_the_caps_or_not_sqlite_is_refused(self):
        # F5 (CK09): size, per-table rows and the header are checked; nothing is written
        self.standard()  # 2 conveyor kpi rows
        self.limited("A1", "A2", "A3")  # 3 limited events
        for name, value, needle in (("MAX_KPI_BYTES", self.kpi.stat().st_size - 1, "byte cap"),
                                    ("MAX_KPI_ROWS", 1, "n6_kpi_row has more than 1 rows"),
                                    ("MAX_KPI_ROWS", 2, "n6_limited_event has more than 2 rows")):
            with self.subTest(needle=needle), mock.patch.object(nb, name, value):
                code, text = self.run_out()
                self.assertEqual(code, 2, text)
                self.assertIn(needle, text)
                self.assertFalse(self.out.exists())
        self.kpi.write_bytes(b"not an sqlite file" + bytes(100))
        code, text = self.run_out()
        self.assertEqual(code, 2, text)
        self.assertIn("not an SQLite database", text)
        self.assertFalse(self.out.exists())

    def test_neg_kpi_db_read_is_one_read_only_transaction(self):
        # F11: one ?mode=ro connection, BEGIN first, both reads inside it, nothing written
        self.standard()
        self.limited("A2")
        log = []
        with spy(log):
            self.doc()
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
        for table in ("FROM N6_KPI_ROW WHERE", "FROM N6_LIMITED_EVENT"):
            self.assertTrue(any(table in entry[1] for entry in selects), table)
        self.assertFalse([s for s in statements if not s[1].startswith(("BEGIN", "SELECT", "ROLLBACK"))])

    def test_neg_side_file_beside_kpi_db_is_refused(self):
        # N6EXIT2-PSFIX2 F2: a WAL db or a writer mid-write is never read; no side file is created
        self.standard()
        names = sorted(p.name for p in self.kpi.parent.iterdir())
        nb.load_kpi_db(self.kpi)
        self.assertEqual(sorted(p.name for p in self.kpi.parent.iterdir()), names)  # immutable open
        for suffix in ("-wal", "-shm", "-journal"):
            with self.subTest(suffix):
                side = Path(f"{self.kpi}{suffix}")
                side.write_bytes(b"")
                try:
                    code, text = self.run_out()
                finally:
                    side.unlink()
                self.assertEqual(code, 2, text)
                self.assertIn(f"a {suffix} file exists beside", text)
                self.assertFalse(self.out.exists())

    def test_neg_writer_during_the_read_is_refused(self):
        # PSFIX2 F2: immutable=1 takes no lock; a commit landing before the post-read check is refused
        self.standard()
        real = sqlite3.connect
        kpi = self.kpi

        class Proxy:
            def __init__(self, connection):
                self.connection = connection

            def __getattr__(self, name):
                return getattr(self.connection, name)

            def rollback(self):  # after both reads: a writer commits before the before/after compare
                self.connection.rollback()
                with contextlib.closing(real(kpi)) as writer, writer:
                    writer.execute("CREATE TABLE probe (x)")
        with mock.patch("sqlite3.connect", lambda *a, **k: Proxy(real(*a, **k))):
            code, text = self.run_out()
        self.assertEqual(code, 2, text)
        self.assertIn("changed while being read", text)
        self.assertFalse(self.out.exists())

    def test_neg_kpi_cells_of_a_wrong_type_are_refused(self):
        # PSFIX2 F3: counters only an exact int in [0, 2**53] (no bool, float or str), ids a str of 1..200
        def loosen(column, value):
            with contextlib.closing(sqlite3.connect(self.kpi)) as connection, connection:
                columns = [row[1] for row in connection.execute("PRAGMA table_info(n6_kpi_row)")]
                connection.execute("ALTER TABLE n6_kpi_row RENAME TO loose_old")
                connection.execute(f"CREATE TABLE n6_kpi_row ({', '.join(columns)})")  # typeless: no coercion
                connection.execute("INSERT INTO n6_kpi_row SELECT * FROM loose_old")
                connection.execute("DROP TABLE loose_old")
                connection.execute(f"UPDATE n6_kpi_row SET {column} = ?", (value,))  # nosec B608 - test constants
        self.standard()
        pristine = self.kpi.read_bytes()
        for column, value in (("post_accept_defects", 0.5), ("post_accept_defects", "1"),
                              ("quota_tokens", 2 ** 53 + 1), ("quota_tokens", -1), ("quota_tokens", 1.0),
                              ("slice_id", 7), ("slice_id", "A" * 201)):
            with self.subTest(column=column, value=value):
                self.kpi.write_bytes(pristine)
                self.out.unlink(missing_ok=True)
                loosen(column, value)
                code, text = self.run_out()
                self.assertEqual(code, 2, text)
                self.assertIn(f"n6_kpi_row.{column}: not", text)
                self.assertFalse(self.out.exists())
        self.kpi.write_bytes(pristine)
        loosen("quota_tokens", 2 ** 53)
        self.assertEqual(self.run_out()[0], 0)  # 2**53 itself is in range
        with self.assertRaises(nb.BaselineError):
            nb._kpi_count(True, "x")  # a bool is not an int here

    def test_neg_decoded_budget_and_out_of_memory_are_refused(self):
        # PSFIX2 F7: over the decoded-size budget or a MemoryError -> exit 2, never a traceback
        self.standard()
        for patch, needle in ((mock.patch.object(nb, "MAX_KPI_DECODED", 1), "char budget"),
                              (mock.patch("sqlite3.connect", side_effect=MemoryError), "out of memory")):
            with self.subTest(needle), patch:
                code, text = self.run_out()
                self.assertEqual(code, 2, text)
                self.assertIn(needle, text)
                self.assertNotIn("Traceback", text)
                self.assertFalse(self.out.exists())

    def test_neg_sqlite_error_text_is_ascii_and_truncated(self):
        # F10
        self.standard()
        with mock.patch("sqlite3.connect", side_effect=sqlite3.OperationalError("ğ" * 500)):
            code, text = self.run_out()
        self.assertEqual(code, 2, text)
        self.assertTrue(text.isascii(), text)
        self.assertIn("\\u011f", text)
        self.assertLess(text.count("\\u011f"), 40)  # 200 escaped characters, not 500 escapes

    def test_spec_named_tests_exist_and_are_not_skipped(self):
        # N6EXIT2-PS: the N6EXIT2 spec names this test; a rename, removal or skip must fail here
        name = "test_neg_n6_run_slice_is_excluded_from_the_baseline"
        method = NegativeTests.__dict__.get(name)  # on this class, not inherited
        self.assertTrue(callable(method) and method.__name__ == name)  # no alias
        self.assertFalse(getattr(method, "__unittest_skip__", False))
        self.assertFalse(getattr(method, "__unittest_expecting_failure__", False))
        self.assertNotIn("SkipTest", inspect.getsource(method).replace("skipTest", "SkipTest"))
        assert_single_def(self, NegativeTests, name)

    def test_refuses_to_write_under_conveyor_or_acceptance(self):
        self.standard()
        other = tempfile.TemporaryDirectory()  # another checkout, outside --root
        self.addCleanup(other.cleanup)
        elsewhere = Path(other.name)
        for out in (self.root / "build" / "conveyor" / "baseline.json",
                    self.root / "dev" / "n6" / "acceptance" / "x" / "baseline.json",
                    self.root / "build" / "n6" / ".." / "conveyor" / "b.json",
                    elsewhere / "build" / "conveyor" / "b.json",
                    elsewhere / "Dev" / "N6" / "Acceptance" / "b.json"):
            with self.subTest(out=str(out)):
                self.assertEqual(self.run_main("--out", str(out)), 2)
                self.assertFalse(out.exists())
                self.assertFalse(out.with_name(out.name + ".sha256").exists())
        self.assertFalse((self.root / "dev").exists())
        self.assertEqual(sorted(p.name for p in self.events.parent.iterdir()), ["events.jsonl"])

    def test_refuses_operator_database(self):
        self.standard()
        self.assertEqual(self.run_main("--kpi-db", str(self.root / "elsewhere" / "jarvis.db")), 2)
        self.assertEqual(self.run_main("--kpi-db", str(self.root / "data" / "kpi.db")), 2)
        self.assertEqual(self.run_main("--events", str(self.root / "x" / "jarvis.db")), 2)
        self.assertEqual(self.run_main("--events", str(self.root / "data" / "events.jsonl")), 2)
        self.assertFalse(self.out.exists())

    def assert_refused(self, argv, reason, root=None):
        before = self.snapshot()
        code, text = self.run_out(*argv, root=root)
        self.assertEqual(code, 2, text[:80])
        self.assertIn(reason, text)
        self.assertEqual(self.snapshot(), before)  # nothing written, created or overwritten

    def test_out_refuses_operator_data(self):  # CDX-N6BASE1 F1
        self.standard()
        data, home = self.root / "data", self.root / "home" / ".jarvis"
        outs = [data / "jarvis.db", data / "b.json", data / "x" / ".." / "b.json",
                self.root / "elsewhere" / "JARVIS.DB", home / "b.json"]
        if os.name == "nt":  # case-insensitive filesystem: DATA is data
            outs.append(self.root / "DATA" / "b.json")
        for out in outs:
            with self.subTest(out=str(out)):
                self.assert_refused(("--out", str(out)), "operator data")
        self.assertFalse(data.exists())
        self.assertFalse(home.exists())
        # a worktree root: the main checkout's data/ is operator data too
        work = self.root / "main" / ".claude" / "worktrees" / "w1"
        self.assert_refused(("--events", str(self.events), "--kpi-db", str(self.kpi),
                             "--out", str(self.root / "main" / "data" / "b.json")),
                            "operator data", root=work)
        self.assertFalse((self.root / "main").exists())

    def test_out_refuses_its_own_sources(self):  # CDX-N6BASE1 F1
        self.standard()
        ledger = self.root / "ledger" / "events.jsonl"  # not under build/conveyor: _guard alone passes
        ledger.parent.mkdir()
        ledger.write_bytes(self.events.read_bytes())
        os.link(ledger, ledger.with_name("hard.jsonl"))
        sums_src = self.root / "ledger" / "x.json.sha256"
        sums_src.write_bytes(b"keep")
        fresh = self.root / "ledger" / "new.db"  # a --kpi-db not yet present
        cases = [(ledger, self.kpi, ledger),
                 (ledger, self.kpi, self.root / "ledger" / ".." / "ledger" / "events.jsonl"),
                 (ledger, self.kpi, ledger.with_name("hard.jsonl")),
                 (ledger, self.kpi, self.kpi),
                 (ledger, self.kpi, self.kpi.with_name("kpi.db-wal")),
                 (ledger, self.kpi, self.kpi.with_name("kpi.db-journal")),
                 (ledger, sums_src, sums_src.with_name("x.json")),  # out.sha256 == --kpi-db
                 (ledger, fresh, fresh)]
        if os.name == "nt":  # NTFS is case-insensitive: another spelling is the same file
            cases.append((ledger, self.kpi, self.kpi.with_name("KPI.DB")))
        for events, kpi, out in cases:
            with self.subTest(out=str(out), kpi=kpi.name):
                self.assert_refused(("--events", str(events), "--kpi-db", str(kpi), "--out", str(out)),
                                    "would overwrite the source")
        self.assertFalse(fresh.exists())

    def test_non_ascii_out_name_writes_utf8_checksum(self):  # CDX-N6BASE1 F2
        self.standard()
        out = self.root / "build" / "n6" / "çıktı_ğüş.json"
        code, text = self.run_out("--out", str(out))
        self.assertEqual(code, 0, text[:80])
        digest = hashlib.sha256(out.read_bytes()).hexdigest()
        self.assertEqual(out.with_name(out.name + ".sha256").read_bytes(),
                         f"{digest}  çıktı_ğüş.json\n".encode("utf-8"))

    def test_out_refuses_ambiguous_spellings_and_db_sidecars(self):  # N6BASE1FIX F2 probes
        self.standard()
        (self.root / "data").mkdir()
        self.assert_refused(("--out", str(self.root / "elsewhere" / "jarvis.db-wal")), "operator data")
        ambiguous = [self.root / "data " / "b.json", Path(str(self.kpi) + ":s"), Path(str(self.root / "data") + ":s"),
                     self.root / "home" / ".jarvis." / "b.json", Path("\\\\?\\" + str(self.root / "data" / "b.json"))]
        for out in ambiguous if os.name == "nt" else ambiguous[:4]:
            with self.subTest(out=str(out)):
                self.assert_refused(("--out", str(out)), "REFUSED")
        self.assertEqual(list((self.root / "data").iterdir()), [])
        self.assertFalse((self.root / "home").exists())

    def test_prints_survive_a_cp1254_stdout(self):  # POLISHN6B1 F1
        self.standard()
        good = self.root / "build" / "n6" / "Ω.json"  # Ω is not in cp1254
        for out, want, word in ((self.root / "data" / "Ω.json", 2, "REFUSED"), (good, 0, "WROTE")):
            with self.subTest(out=str(out)):
                raw = io.BytesIO()
                stream = io.TextIOWrapper(raw, encoding="cp1254")  # strict, like a piped Turkish console
                with contextlib.redirect_stdout(stream):
                    code = nb.main(["--out", str(out)], root=self.root)
                stream.flush()
                text = raw.getvalue().decode("cp1254")
                self.assertEqual(code, want, text[:80])
                self.assertIn(word, text)
                self.assertIn("\\u03a9", text)
        self.assertTrue(good.with_name("Ω.json.sha256").is_file())

    def test_out_refuses_main_data_from_a_detached_temp_worktree(self):  # POLISHN6B1 F2
        self.standard()
        main = self.root / "main"
        (main / ".git").mkdir(parents=True)  # the main checkout: data/ beside a .git
        work = self.root / "jarvis-base-x"  # a detached TEMP worktree, not under .claude/worktrees
        work.mkdir()
        (work / ".git").write_text(f"gitdir: {main / '.git' / 'worktrees' / 'x'}\n", encoding="utf-8")
        self.assert_refused(("--events", str(self.events), "--kpi-db", str(self.kpi),
                             "--out", str(main / "data" / "b.json")), "operator data", root=work)
        self.assertFalse((main / "data").exists())

    def test_out_refuses_unc_share_spelling(self):  # POLISHN6B1 F3
        rest = str(self.root / "data" / "b.json").replace("\\", "/").replace(":", "$", 1).lstrip("/")
        out = Path("//localhost/" + rest)  # \\localhost\C$\<root>\data\b.json
        # refused before resolve(): resolving a UNC path opens an SMB connection to the host
        with mock.patch.object(Path, "resolve", side_effect=AssertionError("resolve() touched the share")):
            with self.assertRaisesRegex(nb.BaselineError, "ambiguous path spelling"):
                nb._targets(out, self.root, ())
        # a mapped drive resolves to the UNC form: refused after resolve() too
        with mock.patch.object(Path, "resolve", lambda self, strict=False: out):
            with self.assertRaisesRegex(nb.BaselineError, "ambiguous path spelling"):
                nb._targets(Path("Z:/b.json"), self.root, ())

    def test_nul_in_out_is_refused_not_a_traceback(self):
        self.standard()
        self.assert_refused(("--out", str(self.root / "build" / "n6" / "a\x00b.json")), "REFUSED")

    def test_sums_write_failure_leaves_no_baseline(self):
        self.standard()
        self.out.with_name("baseline.json.sha256").mkdir()  # the .sha256 write fails
        code, text = self.run_out()
        self.assertEqual(code, 2, text[:80])
        self.assertFalse(self.out.exists())

    def test_nul_byte_alone_raises(self):
        self.ledger(lane("A1", 10), raw=b'{"event": "note"}\x00\n')
        with self.assertRaisesRegex(nb.BaselineError, "NUL"):
            nb.read_events(self.events)

    def test_torn_or_corrupt_ledger_line_raises(self):
        good = lane("A1", 10)
        cases = {"nul": b'{"event": "dispatch", "lane": "B\x00\x00\n',
                 "truncated": b'{"event": "finish", "lane": "A1"',
                 "corrupt": b'{"event": "dispatch",, }\n',
                 "not_object": b'[1, 2]\n',
                 "blank": b'\n',
                 "bad_ts": b'{"event": "finish", "lane": "A1", "ts": "yesterday"}\n'}
        for name, raw in cases.items():
            with self.subTest(case=name):
                self.ledger(good, raw=raw)
                with self.assertRaises(nb.BaselineError):
                    nb.read_events(self.events)
                self.assertEqual(self.run_main(), 2)
                self.assertFalse(self.out.exists())


if __name__ == "__main__":
    unittest.main()
