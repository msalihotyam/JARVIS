"""N6-02: KPI rows for the E8 measures, an additive table inside a schema-10 database."""

import contextlib
import dataclasses
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from jarvis import memory, n6_kpi
from jarvis.memory import SQLiteMemoryStore
from tests.adversarial import HOSTILE_NUMBERS, each

ROOT = Path(__file__).resolve().parents[1]
LIVE_DB = (ROOT / "data" / "jarvis.db").resolve()
T0 = datetime(2026, 11, 7, 9, 0, tzinfo=timezone.utc)
MEASURES = ("post_accept_defects", "salih_interventions", "quota_tokens", "finish_seconds",
            "security_incidents")


def _row(**over):
    base = dict(slice_id="N6-02", source="n6", passed=True, post_accept_defects=0,
                salih_interventions=1, quota_tokens=1_260_000, finish_seconds=1800.5,
                security_incidents=0, recorded_at=T0)
    base.update(over)
    return n6_kpi.KpiRow(**base)


def _schema(path):
    with sqlite3.connect(path) as connection:
        return dict(connection.execute(
            "SELECT name, sql FROM sqlite_master WHERE type = 'table'").fetchall())


class N6KpiTests(unittest.TestCase):
    def setUp(self):
        real_connect = sqlite3.connect
        self.opened = []

        def spy(database, *args, **kwargs):
            self.opened.append(str(database))
            return real_connect(database, *args, **kwargs)

        patch = mock.patch("sqlite3.connect", spy)
        patch.start()
        self.addCleanup(patch.stop)
        temp = tempfile.TemporaryDirectory(dir=os.environ.get("TEMP"), ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / "kpi.db"

    def tearDown(self):
        # NEG: no test in this module ever touches the live database.
        for opened in self.opened:
            self.assertNotEqual(Path(opened).resolve(), LIVE_DB)

    def test_round_trip_of_one_row(self):
        n6_kpi.record(self.db, _row())
        self.assertEqual(n6_kpi.rows(self.db), (_row(),))

    def test_conveyor_and_n6_rows_for_one_slice_sit_side_by_side(self):
        n6_kpi.record(self.db, _row(source="conveyor", passed=False))
        n6_kpi.record(self.db, _row(source="n6"))
        self.assertEqual([r.source for r in n6_kpi.rows(self.db)], ["conveyor", "n6"])
        self.assertEqual([r.passed for r in n6_kpi.rows(self.db, source="n6")], [True])

    def test_rows_without_the_table_is_empty_and_creates_nothing(self):
        SQLiteMemoryStore(self.db)
        before = _schema(self.db)
        self.assertEqual(n6_kpi.rows(self.db), ())
        self.assertEqual(_schema(self.db), before)

    def test_schema_10_reader_opens_the_database_unchanged(self):
        SQLiteMemoryStore(self.db)
        before = _schema(self.db)
        n6_kpi.record(self.db, _row())
        after = _schema(self.db)
        self.assertEqual(set(after) - set(before), {"n6_kpi_row", "n6_kpi_origin"})
        self.assertEqual({k: after[k] for k in before}, before)  # no ALTER of any table
        SQLiteMemoryStore(self.db)  # a schema-10 reader still opens it ...
        self.assertEqual(memory.SCHEMA_VERSION, 10)
        with sqlite3.connect(self.db) as connection:  # ... and the version row is untouched
            self.assertEqual(connection.execute(
                "SELECT version FROM schema_version ORDER BY rowid DESC").fetchone()[0], 10)
        self.assertEqual(n6_kpi.rows(self.db), (_row(),))
        self.assertEqual({k: _schema(self.db)[k] for k in before}, before)

    def test_origin_round_trips_and_defaults_to_unknown(self):
        n6_kpi.record(self.db, _row(slice_id="A"))
        n6_kpi.record(self.db, _row(slice_id="B", origin="live"))
        n6_kpi.record(self.db, _row(slice_id="C", origin="sweep"))
        self.assertEqual([(r.slice_id, r.origin) for r in n6_kpi.rows(self.db)],
                         [("A", "unknown"), ("B", "live"), ("C", "sweep")])

    def test_unknown_origin_value_is_refused(self):
        with self.assertRaises(n6_kpi.KpiError):
            _row(origin="manual")

    def test_row_written_before_the_origin_table_reads_unknown(self):
        n6_kpi.record(self.db, _row())
        with sqlite3.connect(self.db) as connection:
            connection.execute("DROP TABLE n6_kpi_origin")
        self.assertEqual([r.origin for r in n6_kpi.rows(self.db)], ["unknown"])

    def test_ensure_table_is_idempotent(self):
        with sqlite3.connect(self.db) as connection:
            n6_kpi.ensure_table(connection)
            n6_kpi.ensure_table(connection)

    def test_neg_a_missing_measure_is_refused_not_filled_with_zero(self):
        for name in MEASURES + ("passed",):
            with self.subTest(missing=name):
                kwargs = dataclasses.asdict(_row())
                del kwargs[name]
                with self.assertRaises(TypeError):
                    n6_kpi.KpiRow(**kwargs)
                with self.assertRaises(n6_kpi.KpiError):
                    _row(**{name: None})
        self.assertEqual(n6_kpi.rows(self.db), ())

    def test_neg_the_table_itself_refuses_a_null_measure(self):
        n6_kpi.record(self.db, _row(slice_id="N6-03"))
        columns = ", ".join(n6_kpi._COLUMNS)
        for index, name in enumerate(n6_kpi._COLUMNS[2:], start=2):
            with self.subTest(null=name):
                values = [x for x in ("X-1", "n6", 1, 0, 0, 5, 1.0, 0, "t")]
                values[index] = None
                with sqlite3.connect(self.db) as connection:
                    with self.assertRaises(sqlite3.IntegrityError):
                        connection.execute(
                            f"INSERT INTO n6_kpi_row ({columns}) VALUES (?,?,?,?,?,?,?,?,?)",
                            values)
        self.assertEqual(len(n6_kpi.rows(self.db)), 1)

    def test_neg_out_of_range_or_mistyped_measures_are_refused(self):
        bad = [("post_accept_defects", -1), ("salih_interventions", 1.5),
               ("quota_tokens", "9"), ("quota_tokens", True), ("security_incidents", -2),
               ("finish_seconds", -0.1), ("finish_seconds", float("nan")),
               ("finish_seconds", float("inf")), ("finish_seconds", "soon"),
               ("passed", 1), ("passed", "yes"), ("source", "orchestrator"), ("source", ""),
               ("slice_id", ""), ("slice_id", "../x"), ("slice_id", None),
               ("recorded_at", datetime(2026, 11, 7)), ("recorded_at", "2026-11-07")]
        for name, value in bad:
            with self.subTest(name=name, value=value):
                with self.assertRaises(n6_kpi.KpiError):
                    _row(**{name: value})
        self.assertFalse(self.db.exists())

    def test_neg_a_duplicate_slice_and_source_is_refused_not_overwritten(self):
        n6_kpi.record(self.db, _row())
        with self.assertRaises(n6_kpi.KpiError):
            n6_kpi.record(self.db, _row(passed=False, quota_tokens=1))
        self.assertEqual(n6_kpi.rows(self.db), (_row(),))

    def _limited(self, **over):
        base = dict(slice_id="S1", run_id="7", started_at=T0, ended_at=T0, verdict="PASS",
                    receipt_id="abcd1234")
        base.update(over)
        return n6_kpi.LimitedEvent(**base)

    def test_limited_event_round_trips_and_duplicate_slice_run_is_refused(self):
        n6_kpi.record_limited(self.db, self._limited())
        with self.assertRaises(n6_kpi.KpiError):
            n6_kpi.record_limited(self.db, self._limited(verdict="BLOCKED"))
        self.assertEqual(n6_kpi.limited_events(self.db), (self._limited(),))

    def test_limited_events_without_the_table_is_empty(self):
        self.assertEqual(n6_kpi.limited_events(self.db), ())

    def test_limited_times_are_the_stored_text(self):
        self.assertEqual(n6_kpi.limited_times(self.db), ())  # no table yet
        for run in ("7", "8"):
            n6_kpi.record_limited(self.db, self._limited(run_id=run))
        self.assertEqual(n6_kpi.limited_times(self.db), (("S1", T0.isoformat(), T0.isoformat()),) * 2)
        with contextlib.closing(sqlite3.connect(self.db)) as c, c:
            c.execute("UPDATE n6_limited_event SET started_at = '2026-01-01t00:00:00+0300 ', ended_at = '+02:61'"
                      " WHERE run_id = '8'")
        self.assertEqual(n6_kpi.limited_times(self.db), (("S1", T0.isoformat(), T0.isoformat()),
                                                         ("S1", "2026-01-01t00:00:00+0300 ", "+02:61")))

    def test_neg_malformed_limited_event_is_refused(self):
        for over in ({"receipt_id": "NOT-HEX!"}, {"receipt_id": ""}, {"run_id": ""},
                     {"verdict": "pass"}, {"started_at": datetime(2026, 1, 1)},
                     {"started_at": T0.replace(hour=10)}):
            with self.subTest(over=over), self.assertRaises(n6_kpi.KpiError):
                self._limited(**over)

    def test_zero_is_a_real_reading_when_given(self):
        n6_kpi.record(self.db, _row(quota_tokens=0, finish_seconds=0, salih_interventions=0))
        stored = n6_kpi.rows(self.db)[0]
        self.assertEqual((stored.quota_tokens, stored.finish_seconds), (0, 0.0))


class _Sid(str):
    pass


class SliceEndTests(unittest.TestCase):
    """N6KPIROW1B (G07/R32): one end row per slice; NULL means missing, never 0."""

    setUp, tearDown = N6KpiTests.setUp, N6KpiTests.tearDown

    def connect(self):
        connection = sqlite3.connect(self.db)
        self.addCleanup(connection.close)
        return connection

    def test_acc_round_trip_and_missing_fields_read_none_not_zero(self):
        c = self.connect()
        full = dict(started_at=10.5, ended_at=70, lane_count=1, fix_rounds=0, verdict="PASS", tokens=0)
        self.assertEqual(n6_kpi.record_slice_end(c, slice_id="B", **full), n6_kpi.SliceEndResult("written"))
        self.assertEqual(n6_kpi.record_slice_end(c, slice_id="A"), n6_kpi.SliceEndResult("written"))
        self.assertEqual(n6_kpi.slice_ends(c), (n6_kpi.SliceEnd("A"), n6_kpi.SliceEnd("B", **full)))
        self.assertEqual(c.execute("SELECT tokens, lane_count FROM n6_slice_end WHERE slice_id = 'A'")
                         .fetchone(), (None, None))  # stored NULL, not 0

    def test_neg_duplicate_end_changes_nothing_and_is_typed(self):
        c = self.connect()
        n6_kpi.record_slice_end(c, slice_id="A", verdict="PASS", tokens=5)
        self.assertEqual(n6_kpi.record_slice_end(c, slice_id="A", verdict="FAIL", tokens=None),
                         n6_kpi.SliceEndResult("duplicate"))
        self.assertEqual(n6_kpi.slice_ends(c), (n6_kpi.SliceEnd("A", verdict="PASS", tokens=5),))

    def test_fill_slice_tokens_fills_null_once(self):
        c = self.connect()
        n6_kpi.record_slice_end(c, slice_id="A", verdict="PASS")
        n6_kpi.record_slice_end(c, slice_id="B")
        self.assertEqual(n6_kpi.fill_slice_tokens(c, "A", 1234), n6_kpi.SliceEndResult("written"))
        self.assertEqual(n6_kpi.fill_slice_tokens(c, "A", 99), n6_kpi.SliceEndResult("duplicate"))
        self.assertEqual(n6_kpi.fill_slice_tokens(c, "B", 0), n6_kpi.SliceEndResult("written"))  # a real 0
        self.assertEqual(n6_kpi.fill_slice_tokens(c, "Z", 5), n6_kpi.SliceEndResult("duplicate"))  # no row
        self.assertEqual(n6_kpi.slice_ends(c), (n6_kpi.SliceEnd("A", verdict="PASS", tokens=1234),
                                                n6_kpi.SliceEnd("B", tokens=0)))

    def test_neg_fill_slice_tokens_never_overwrites_a_non_null_value(self):
        c = self.connect()
        n6_kpi.record_slice_end(c, slice_id="A", tokens=7)
        self.assertEqual(n6_kpi.fill_slice_tokens(c, "A", 9), n6_kpi.SliceEndResult("duplicate"))
        self.assertEqual(n6_kpi.slice_ends(c), (n6_kpi.SliceEnd("A", tokens=7),))

    def test_neg_fill_slice_tokens_rejects_negative_or_bool(self):
        c = self.connect()
        n6_kpi.record_slice_end(c, slice_id="A")
        for bad in (-1, True, False, 1.5, 5.0, "5", None, 2**63):
            with self.subTest(tokens=bad):
                self.assertEqual(n6_kpi.fill_slice_tokens(c, "A", bad),
                                 n6_kpi.SliceEndResult("refused", ("tokens",)))
        for sid in ("", "a b", 5, None):
            with self.subTest(slice_id=sid):
                self.assertEqual(n6_kpi.fill_slice_tokens(c, sid, 5), n6_kpi.SliceEndResult("refused"))
        self.assertEqual(n6_kpi.slice_ends(c), (n6_kpi.SliceEnd("A"),))  # still NULL, never 0
        fresh = sqlite3.connect(":memory:")  # no table: one UPDATE, no table created
        self.addCleanup(fresh.close)
        self.assertEqual(n6_kpi.fill_slice_tokens(fresh, "A", 5), n6_kpi.SliceEndResult("error"))
        self.assertIsNone(fresh.execute("SELECT name FROM sqlite_master WHERE name='n6_slice_end'").fetchone())

    def test_neg_megabyte_verdict_is_cut(self):
        c = self.connect()
        n6_kpi.record_slice_end(c, slice_id="A", verdict="x" * 1_000_000)
        self.assertEqual(n6_kpi.slice_ends(c)[0].verdict, "x" * n6_kpi.VERDICT_MAX)

    def test_neg_bad_slice_id_is_refused_and_writes_nothing(self):
        c = self.connect()
        each(self, (None, 1, True, b"A", "", " ", "a b", "x" * 65, ["A"]), lambda sid: self.assertEqual(
            n6_kpi.record_slice_end(c, slice_id=sid, verdict="PASS"), n6_kpi.SliceEndResult("refused")))
        self.assertEqual(n6_kpi.record_slice_end(c, verdict="PASS"), n6_kpi.SliceEndResult("refused"))
        self.assertEqual(_schema(self.db), {})

    def test_str_subclass_slice_id_is_stored_as_plain_str(self):
        c = self.connect()
        self.assertEqual(n6_kpi.record_slice_end(c, slice_id=_Sid("A")).status, "written")
        self.assertIs(type(n6_kpi.slice_ends(c)[0].slice_id), str)

    def test_neg_hostile_values_become_null_and_are_counted(self):
        c = self.connect()
        bad = (*HOSTILE_NUMBERS, -1, -0.5, 10**30, 2**63, "PASS", ["x"])

        def check(value):
            for name in n6_kpi.SLICE_END_FIELDS:
                sid = f"S{len(n6_kpi.slice_ends(c))}"
                result = n6_kpi.record_slice_end(c, slice_id=sid, **{name: value})
                stored = getattr(next(e for e in n6_kpi.slice_ends(c) if e.slice_id == sid), name)
                if name in ("started_at", "ended_at") and value == 0 and type(value) is float:
                    self.assertEqual((result, stored), (n6_kpi.SliceEndResult("written"), 0.0))
                elif name == "verdict" and isinstance(value, str):
                    self.assertEqual(stored, value)
                elif value is None:
                    self.assertEqual((result, stored), (n6_kpi.SliceEndResult("written"), None))
                else:
                    self.assertEqual((result, stored), (n6_kpi.SliceEndResult("written", (name,)), None))

        each(self, bad, check)

    def test_unknown_field_is_ignored_and_counted(self):
        c = self.connect()
        self.assertEqual(n6_kpi.record_slice_end(c, slice_id="A", lanes=3),
                         n6_kpi.SliceEndResult("written", ("lanes",)))

    def test_neg_closed_connection_is_an_error_result_not_an_exception(self):
        c = sqlite3.connect(self.db)
        c.close()
        self.assertEqual(n6_kpi.record_slice_end(c, slice_id="A").status, "error")
        self.assertEqual(n6_kpi.record_slice_end(object(), slice_id="A").status, "error")

    def test_fresh_db_gets_the_table_and_slice_ends_is_a_pure_read(self):
        c = self.connect()
        self.assertEqual(n6_kpi.slice_ends(c), ())
        self.assertEqual(_schema(self.db), {})  # reading created nothing
        n6_kpi.record_slice_end(c, slice_id="A")
        self.assertEqual(set(_schema(self.db)), {"n6_slice_end"})
        self.assertEqual(n6_kpi.slice_ends(c), n6_kpi.slice_ends(c))

    def test_neg_existing_db_keeps_every_old_row_and_table(self):
        SQLiteMemoryStore(self.db)
        n6_kpi.record(self.db, _row())
        n6_kpi.record_limited(self.db, n6_kpi.LimitedEvent("A", "7", T0, T0, "PASS", "abcd1234"))
        before = _schema(self.db)

        def dump():  # every old table's schema and rows, as SQL text
            with contextlib.closing(sqlite3.connect(self.db)) as connection:
                return [line for line in connection.iterdump() if "n6_slice_end" not in line]

        old = dump()
        c = self.connect()
        self.assertEqual(n6_kpi.record_slice_end(c, slice_id="A", verdict="PASS").status, "written")
        after = _schema(self.db)
        self.assertEqual(set(after) - set(before), {"n6_slice_end"})
        self.assertEqual({k: after[k] for k in before}, before)
        self.assertEqual(dump(), old)
        self.assertEqual(memory.SCHEMA_VERSION, 10)

    def test_neg_lone_surrogate_verdict_is_null_and_counted_row_kept(self):
        c = self.connect()
        self.assertEqual(n6_kpi.record_slice_end(c, slice_id="A", verdict="\ud800", tokens=3),
                         n6_kpi.SliceEndResult("written", ("verdict",)))
        self.assertEqual(n6_kpi.slice_ends(c), (n6_kpi.SliceEnd("A", tokens=3),))

    def seed_events(self, *events):
        """Raw n6_limited_event rows (slice, run, started, ended, verdict), as an older build wrote them."""
        n6_kpi.record_limited(self.db, n6_kpi.LimitedEvent("Z", "0", T0, T0, "PASS", "abcd1234"))
        with contextlib.closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("DELETE FROM n6_limited_event")
            connection.executemany("INSERT INTO n6_limited_event VALUES (?,?,?,?,?,'abcd1234')", events)

    def test_backfill_pre_seeded_event_gets_one_end_row_and_a_rerun_changes_nothing(self):
        self.seed_events(("A-1", "7", "2026-11-15T10:00:00+00:00", "2026-11-15T10:01:00.500000+00:00", "PASS"))
        c = self.connect()
        self.assertEqual(n6_kpi.backfill_slice_ends(c), 1)
        want = (n6_kpi.SliceEnd("A-1", 1794736800.0, 1794736860.5, None, None, "PASS", None),)
        self.assertEqual(n6_kpi.slice_ends(c), want)
        self.assertEqual(n6_kpi.backfill_slice_ends(c), 0)
        self.assertEqual(n6_kpi.slice_ends(c), want)

    def test_neg_backfill_never_resets_an_existing_end_row(self):
        self.seed_events(("A", "7", "2026-11-15T10:00:00+00:00", "2026-11-15T10:01:00+00:00", "FAIL"))
        c = self.connect()
        n6_kpi.record_slice_end(c, slice_id="A", started_at=1.0, verdict="PASS", tokens=5)
        self.assertEqual(n6_kpi.backfill_slice_ends(c), 0)
        self.assertEqual(n6_kpi.slice_ends(c), (n6_kpi.SliceEnd("A", 1.0, verdict="PASS", tokens=5),))

    def test_neg_backfill_takes_the_first_event_by_instant_not_table_order_or_offset_text(self):
        self.seed_events(
            ("A", "9", "2026-11-15T10:00:00+00:00", "2026-11-15T10:05:00+00:00", "LATE"),
            ("A", "8", "2026-11-15T12:59:00+03:00", "2026-11-15T13:00:00+03:00", "FIRST"),  # 09:59Z
            ("A", "2", "2026-11-15T10:00:00+00:00", "2026-11-15T10:02:00+00:00", "TIE"),
            ("B", "1", "2026-11-15T10:00:00+00:00", "2026-11-15T10:00:00+00:00", "x" * 3000))
        c = self.connect()
        self.assertEqual(n6_kpi.backfill_slice_ends(c), 2)
        a, b = n6_kpi.slice_ends(c)
        self.assertEqual((a.verdict, a.started_at, a.ended_at), ("FIRST", 1794736740.0, 1794736800.0))
        self.assertEqual(b.verdict, "x" * n6_kpi.VERDICT_MAX)

    def test_neg_backfill_skips_malformed_events_and_keeps_the_rest(self):
        good = ("2026-11-15T10:00:00+00:00", "2026-11-15T10:01:00+00:00")
        self.seed_events(("bad id", "1", *good, "PASS"), ("N", "1", "2026-11-15T10:00:00", good[1], "PASS"),
                         ("J", "1", "junk", good[1], "PASS"), ("E", "1", good[0], "", "PASS"),
                         ("K", "1", *good, "PASS"))
        c = self.connect()
        self.assertEqual(n6_kpi.backfill_slice_ends(c), 1)
        self.assertEqual([e.slice_id for e in n6_kpi.slice_ends(c)], ["K"])

    def test_neg_backfill_invalid_utf8_text_is_skipped_or_null_not_an_abort(self):
        good = ("2026-11-15T10:00:00+00:00", "2026-11-15T10:01:00+00:00")
        self.seed_events(("S", "1", "x", good[1], "PASS"), ("V", "1", *good, "PASS"), ("K", "1", *good, "PASS"))
        with contextlib.closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("UPDATE n6_limited_event SET started_at = CAST(x'ff' AS TEXT) WHERE slice_id = 'S'")
            connection.execute("UPDATE n6_limited_event SET verdict = CAST(x'ff' AS TEXT) WHERE slice_id = 'V'")
        c = self.connect()
        self.assertEqual(n6_kpi.backfill_slice_ends(c), 2)
        self.assertEqual([(e.slice_id, e.verdict) for e in n6_kpi.slice_ends(c)], [("K", "PASS"), ("V", None)])
        self.assertIs(c.text_factory, str)  # the caller's decoder is restored

    def test_backfill_without_the_event_table_is_zero_and_creates_nothing(self):
        self.assertEqual(n6_kpi.backfill_slice_ends(self.connect()), 0)
        self.assertEqual(_schema(self.db), {})

    def test_static_no_alter_and_schema_version_literal_unchanged(self):
        for path in (ROOT / "jarvis" / "n6_kpi.py", ROOT / "scripts" / "n6_limited_run.py"):
            self.assertNotIn("alter table", path.read_text(encoding="utf-8").lower())
        self.assertIn("\nSCHEMA_VERSION = 10\n", (ROOT / "jarvis" / "memory.py").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
