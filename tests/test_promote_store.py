"""PROMOTE1A2: insert-only promotion store keyed on typed operations only (jarvis.promote_store, K184/K190).

Every test uses its own TEMP database file and passes ts explicitly (no clock).
"""

import ast
import contextlib
import http.client
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from jarvis import cmd_guard, typed_ops
from jarvis import promote_store as ps
from jarvis.memory import SCHEMA_VERSION
from jarvis.risk_table import TABLE, Lane
from tests.adversarial import HOSTILE_TEXT, each

ROOT = Path(__file__).resolve().parents[1]
TRUSTED = {"python": "C:\\Py\\python.exe", "git": "C:\\Git\\git.exe"}
WORKDIR = "C:\\w"
KEY = typed_ops.shape_key(typed_ops.ListDir(), WORKDIR, TRUSTED)
TS = "2026-12-11T10:00:00Z"
NOT_TYPED = ps.Refused("not_typed_op")


class _DbCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "promote.db"
        self.conn = self.open()

    def open(self):
        conn = ps.connect(self.path)
        self.assertIsInstance(conn, sqlite3.Connection)
        self.addCleanup(conn.close)
        return conn

    def put(self, event, times=1, key=KEY):
        for i in range(times):
            self.assertIsInstance(ps.record(self.conn, key, event, f"{TS}#{i}"), int)

    def rows(self):
        return self.conn.execute("SELECT id, ts, shape_key, event FROM cmd_shape_events ORDER BY id").fetchall()

    def assert_never_promoted(self, key):
        """5 approved_ok, then a promotion: all refused, nothing stored, readers fail closed."""
        before = self.rows()
        for i in range(ps.N):
            self.assertEqual(ps.record(self.conn, key, "approved_ok", f"{TS}#{i}"), NOT_TYPED)
        self.assertEqual(ps.promote(self.conn, key, TS), NOT_TYPED)
        self.assertEqual(ps.record(self.conn, key, "promoted", TS), NOT_TYPED)
        self.assertIs(ps.should_ask(self.conn, key), False)
        self.assertIs(ps.is_promoted(self.conn, key), False)
        self.assertEqual(ps.count_since_revoke(self.conn, key), 0)
        self.assertEqual(self.rows(), before)


class PromotionFlowTest(_DbCase):
    def test_key_is_the_typed_ops_shape_key(self):
        self.assertEqual(KEY, "op:list_dir|in:C:\\W")
        self.assertIs(ps.is_typed_key(KEY), True)

    def test_five_approved_ok_on_typed_key_should_ask(self):
        self.put("approved_ok", 4)
        self.assertEqual(ps.count_since_revoke(self.conn, KEY), 4)
        self.assertIs(ps.should_ask(self.conn, KEY), False)
        self.put("approved_ok")
        self.assertEqual(ps.N, 5)
        self.assertIs(ps.should_ask(self.conn, KEY), True)
        self.put("approved_ok")
        self.assertIs(ps.should_ask(self.conn, KEY), False)  # exactly at N

    def test_rejection_between_resets_count(self):
        self.put("approved_ok", 3)
        self.put("rejected")
        self.put("approved_ok", 2)
        self.assertEqual(ps.count_since_revoke(self.conn, KEY), 2)
        self.assertIs(ps.should_ask(self.conn, KEY), False)
        self.put("approved_ok", 3)
        self.assertIs(ps.should_ask(self.conn, KEY), True)

    def test_approved_failed_resets_count(self):
        self.put("approved_ok", 4)
        self.put("approved_failed")
        self.assertEqual(ps.count_since_revoke(self.conn, KEY), 0)

    def test_revoke_after_promote_unpromotes_and_restarts_count(self):
        self.put("approved_ok", 5)
        self.assertIsInstance(ps.promote(self.conn, KEY, TS), int)
        self.assertIs(ps.is_promoted(self.conn, KEY), True)
        self.assertIs(ps.should_ask(self.conn, KEY), False)
        self.put("revoked")
        self.assertIs(ps.is_promoted(self.conn, KEY), False)
        self.assertEqual(ps.count_since_revoke(self.conn, KEY), 0)
        self.assertIs(ps.should_ask(self.conn, KEY), False)
        self.put("approved_ok", 5)
        self.assertIs(ps.should_ask(self.conn, KEY), True)
        self.assertEqual([r[3] for r in self.rows()].count("approved_ok"), 10)  # history kept

    def test_keys_are_independent(self):
        sub = typed_ops.shape_key(typed_ops.ListDir("sub"), WORKDIR, TRUSTED)
        self.assertEqual(sub, "op:list_dir|in:C:\\W\\SUB")
        self.put("approved_ok", 5, key=sub)
        self.assertEqual(ps.count_since_revoke(self.conn, KEY), 0)
        self.assertIs(ps.should_ask(self.conn, sub), True)

    def test_connect_is_idempotent(self):
        self.put("approved_ok")
        self.assertEqual(ps.count_since_revoke(self.open(), KEY), 1)


class EligibilityTest(_DbCase):
    def test_every_typed_op_key_accepted_and_ops_match_typed_ops(self):
        t = typed_ops
        reqs = (t.ListDir(), t.ReadFile("a.txt"), t.SearchText("s\\a.txt", "x"), t.WriteFile("a.txt", "x"),
                t.CopyFile("a.txt", "d\\b.txt"), t.GitStatus(), t.GitLog(), t.GitDiff(), t.GitShow())
        for req in reqs:
            key = t.shape_key(req, "C:\\Wörk\\a b.c", TRUSTED)
            with self.subTest(key=key):
                self.assertIs(ps.is_typed_key(key), True)
                self.put("approved_ok", 5, key=key)
                self.assertIs(ps.should_ask(self.conn, key), True)
        source = (ROOT / "jarvis" / "typed_ops.py").read_text(encoding="utf-8")
        self.assertEqual({n for n in ps.OPS if f'"{n}"' in source}, ps.OPS)

    def test_shell_text_and_cmd_guard_keys_refused(self):
        self.assertIsNone(cmd_guard.shape_key("Get-ChildItem -Recurse .", "powershell", WORKDIR))
        for key in (None, "Get-ChildItem -Recurse .", "dir /s", "powershell|get-childitem|-recurse|1|other",
                    "cmd|dir||0|none", "op:list_dir|in:C:\\W & del x", "op:list_dir|in:C:\\W\nrm -rf"):
            with self.subTest(key=key):
                self.assert_never_promoted(key)

    def test_every_risk_class_refused_whatever_its_lane(self):
        self.assertIn(cmd_guard.PLAIN, TABLE)
        self.assertIn(cmd_guard.SILENT, TABLE)
        self.assertIn("admin_task", TABLE)
        self.assertTrue(any(v[1] is Lane.FORBIDDEN for v in TABLE.values()))
        self.assertTrue(any(v[1] is Lane.ALWAYS_CARD for v in TABLE.values()))
        for cls in sorted(TABLE):
            for key in (cls, f"op:{cls}|in:C:\\W", f"op:list_dir|in:C:\\{cls}"):
                with self.subTest(key=key):
                    self.assert_never_promoted(key)

    def test_command_name_shapes_refused(self):
        names = sorted({n for c in cmd_guard.NAMES for n in cmd_guard.NAMES[c]})
        self.assertTrue(names)
        self.assertFalse(ps.OPS & set(names))
        for name in names:
            for key in (name, f"powershell|{name}||0|none", f"op:{name}|in:C:\\W"):
                with self.subTest(key=key):
                    self.assertIs(ps.is_typed_key(key), False)
        self.assert_never_promoted("powershell|Restart-Computer||0|none")


class EarnedPromotionTest(_DbCase):
    """NEG F1: a promoted row is stored only after N approved_ok on the same key since its last reset."""

    def assert_refused(self, reason="not_earned"):
        before, promoted = self.rows(), ps.is_promoted(self.conn, KEY)
        self.assertEqual(ps.promote(self.conn, KEY, TS), ps.Refused(reason))
        self.assertEqual(ps.record(self.conn, KEY, "promoted", TS), ps.Refused(reason))
        self.assertIs(ps.is_promoted(self.conn, KEY), promoted)
        self.assertEqual(self.rows(), before)

    def promoted_rows(self):
        return [r[3] for r in self.rows()].count("promoted")

    def test_zero_to_n_minus_one_runs_refused_n_earned(self):
        for runs in range(ps.N):
            with self.subTest(runs=runs):
                self.assertEqual(ps.count_since_revoke(self.conn, KEY), runs)
                self.assert_refused()
                self.assertIs(ps.is_promoted(self.conn, KEY), False)
            self.put("approved_ok")
        self.assertIsInstance(ps.promote(self.conn, KEY, TS), int)
        self.assertIs(ps.is_promoted(self.conn, KEY), True)
        self.assertEqual(self.promoted_rows(), 1)

    def test_record_promoted_shares_the_gate(self):
        self.put("approved_ok", ps.N - 1)
        self.assertEqual(ps.record(self.conn, KEY, "promoted", TS), ps.Refused("not_earned"))
        self.assertEqual(self.promoted_rows(), 0)
        self.put("approved_ok")
        self.assertIsInstance(ps.record(self.conn, KEY, "promoted", TS), int)
        self.assertEqual(ps.promote(self.conn, KEY, TS), ps.Refused("already_promoted"))

    def test_more_than_n_runs_earned(self):
        self.put("approved_ok", ps.N + 1)
        self.assertIsInstance(ps.promote(self.conn, KEY, TS), int)

    def test_reset_after_n_runs_refused(self):
        for reset in ("rejected", "approved_failed"):
            with self.subTest(reset=reset):
                self.put("approved_ok", ps.N)
                self.put(reset)
                self.assert_refused()

    def test_revoked_promotion_needs_n_new_runs(self):
        self.put("approved_ok", ps.N)
        self.assertIsInstance(ps.promote(self.conn, KEY, TS), int)
        self.put("revoked")
        self.assert_refused()
        self.put("approved_ok", ps.N - 1)
        self.assert_refused()
        self.put("approved_ok")
        self.assertIsInstance(ps.promote(self.conn, KEY, TS), int)
        self.assertEqual(self.promoted_rows(), 2)

    def test_runs_on_another_key_do_not_count(self):
        other = typed_ops.shape_key(typed_ops.ListDir("sub"), WORKDIR, TRUSTED)
        self.put("approved_ok", ps.N, key=other)
        self.assert_refused()

    def test_already_promoted_refused(self):
        self.put("approved_ok", ps.N)
        self.assertIsInstance(ps.promote(self.conn, KEY, TS), int)
        self.assert_refused("already_promoted")
        self.put("approved_ok", ps.N)
        self.assert_refused("already_promoted")
        self.assertEqual(self.promoted_rows(), 1)

    def test_text_factory_cannot_skip_already_promoted(self):
        # a caller's text_factory must not hide the promoted row from the gate or the reader
        self.put("approved_ok", ps.N)
        self.conn.text_factory = bytes
        self.assertIsInstance(ps.promote(self.conn, KEY, TS), int)
        self.assertEqual(ps.promote(self.conn, KEY, TS), ps.Refused("already_promoted"))
        self.assertIs(ps.is_promoted(self.conn, KEY), True)
        self.conn.text_factory = str
        self.assertEqual(self.promoted_rows(), 1)

    def test_check_and_insert_hold_the_write_lock(self):
        # an outside writer between the earned check and the insert must find the database locked
        self.put("approved_ok", ps.N)
        seen, real = [], ps._promoted

        def outside_writer(conn, key):
            other = sqlite3.connect(self.path, timeout=0)
            try:
                with other:
                    other.execute("INSERT INTO cmd_shape_events (ts, shape_key, event) VALUES (?, ?, 'promoted')",
                                  (TS, KEY))
                seen.append("inserted")
            except sqlite3.OperationalError:
                seen.append("locked")
            finally:
                other.close()
            return real(conn, key)

        with mock.patch.object(ps, "_promoted", outside_writer):
            self.assertIsInstance(ps.promote(self.conn, KEY, TS), int)
        self.assertEqual(seen, ["locked"])
        self.assertEqual(self.promoted_rows(), 1)

    def test_error_inside_the_gate_refused_and_rolled_back(self):
        self.put("approved_ok", ps.N)
        for name in ("_count", "_promoted"):
            with self.subTest(name=name), mock.patch.object(ps, name, side_effect=sqlite3.OperationalError("x")):
                self.assertEqual(ps.promote(self.conn, KEY, TS), ps.Refused("database_error"))
            self.assertIs(self.conn.in_transaction, False)
        self.assertEqual(self.promoted_rows(), 0)
        self.assertIsInstance(ps.promote(self.conn, KEY, TS), int)

    def test_caller_transaction_or_closed_connection_refused(self):
        self.put("approved_ok", ps.N)
        self.conn.execute("BEGIN")
        self.assertEqual(ps.promote(self.conn, KEY, TS), ps.Refused("database_error"))
        self.conn.rollback()
        self.assertEqual(self.promoted_rows(), 0)
        self.conn.close()
        self.assertEqual(ps.promote(self.conn, KEY, TS), ps.Refused("database_error"))


class MalformedKeyTest(_DbCase):
    def test_malformed_typed_keys_refused(self):
        bad = ("op:list_dir|in:C:\\w", "op:list_dir|in:c:\\W", "op:delete_all|in:C:\\W", "op:list_dir",
               "op:list_dir|C:\\W", "op:list_dir|in:", "op:list_dir|in:C:\\W\\..\\X", "op:list_dir|in:C:\\W\\.",
               "op:list_dir|in:C:\\W|", "op:list_dir|in:C:\\W\\", "op:list_dir|in:C:\\W\\\\X",
               "op:list_dir|in:C:\\W:X", "op:list_dir|in:C:\\W\\X.", "op:list_dir|in:C:\\ W", "op:list_dir|in:C:\\W ",
               "op:list_dir|in:C:\\PROGRA~1", "op:list_dir|in:C:\\A/B", "op:list_dir|in:C:\\A\tB",
               " op:list_dir|in:C:\\W", "OP:LIST_DIR|in:C:\\W", "op:list_dir|in:\\\\SRV\\SHARE", "op:|in:C:\\W",
               "op:list_dir|in:CC:\\W", "op:list_dir|in:C:\\W\x00", "op:list_dir|in:C:\\W\n", "",
               # F2: no folder part, device names, and parts typed_ops' character or case-length rule refuses
               "op:list_dir|in:C:", "op:list_dir|in:C:\\CON", "op:list_dir|in:C:\\NUL\\X", "op:list_dir|in:C:\\W\\AUX",
               "op:list_dir|in:C:\\COM1", "op:list_dir|in:C:\\LPT9", "op:list_dir|in:C:\\CON.TXT",
               "op:list_dir|in:C:\\PRN .X", "op:list_dir|in:C:\\COM\u00b9", "op:list_dir|in:C:\\A\u202e",
               "op:list_dir|in:C:\\A\u00a0B", "op:list_dir|in:C:\\\uff21", "op:list_dir|in:C:\\A\u0301",
               "op:list_dir|in:C:\\A\x7f", "op:list_dir|in:C:\\\u00a9", "op:list_dir|in:C:\\\u00df")
        for key in bad:
            with self.subTest(key=key):
                self.assertIs(ps.is_typed_key(key), False)
                self.assert_never_promoted(key)

    def test_folder_parts_match_typed_ops(self):
        kept = []
        for seg in ("CON", "PRN", "AUX", "NUL", "COM1", "COM9", "LPT1", "LPT9", "CON.TXT", "CON .X", "AUX.TAR.GZ",
                    "NUL ", "COM\u00b9", "LPT\u00b2", "A\u202e", "A\u200b", "A\u00a0B", "\uff21", "\ufb01", "\u2160",
                    "\u00bd", "A\u0301", "\u00a9", "A\x7f", "\u00df", "\u0149", "\u01c5", "\u00b5", "A\U0001f600",
                    "COM0", "COM10", "LPT0", "CONX", "CONSOLE", "W\u00f6RK", "A B.C", "\u0661", "\u4e2d", "\u0131",
                    "\u1e9e"):
            for folder in ("C:\\" + seg, "C:\\W\\" + seg + "\\X"):
                key = "op:list_dir|in:" + folder
                with self.subTest(key=key):
                    built = typed_ops.shape_key(typed_ops.ListDir(), folder, TRUSTED)
                    self.assertIs(ps.is_typed_key(key), built == key)
            if ps.is_typed_key("op:list_dir|in:C:\\" + seg):
                kept.append(seg)
        self.assertEqual(kept, ["COM0", "COM10", "LPT0", "CONX", "CONSOLE", "W\u00f6RK", "A B.C", "\u0661", "\u4e2d",
                                "\u0131", "\u1e9e"])

    def test_device_pattern_is_typed_ops_pattern(self):
        # same text; typed_ops adds re.S, which only matters for a newline the part check refuses first
        self.assertEqual(ps._DEV.pattern, typed_ops._DEV.pattern)

    def test_length_bound_512(self):
        head = "op:list_dir|in:C:\\"
        at_limit = head + "A" * (ps.MAX_KEY_CHARS - len(head))
        self.assertEqual(len(at_limit), 512)
        self.assertIs(ps.is_typed_key(at_limit), True)
        self.assertIsInstance(ps.record(self.conn, at_limit, "approved_ok", TS), int)
        self.assert_never_promoted(at_limit + "A")
        self.assert_never_promoted(head + "A" * 100_000)

    def test_non_text_keys_refused(self):
        for key in (None, 5, b"op:list_dir|in:C:\\W", ["op:list_dir|in:C:\\W"], ps.Refused("x")):
            with self.subTest(key=key):
                self.assertIs(ps.is_typed_key(key), False)
                self.assert_never_promoted(key)

    def test_str_subclass_refused(self):
        class Sneaky(str):
            pass

        self.assertIs(ps.is_typed_key(Sneaky(KEY)), False)


class RefusalTest(_DbCase):
    def test_typed_refusals(self):
        self.assertEqual(ps.record(None, KEY, "approved_ok", TS), ps.Refused("bad_connection"))
        self.assertEqual(ps.record(self.conn, KEY, "approved", TS), ps.Refused("unknown_event"))
        self.assertEqual(ps.record(self.conn, KEY, None, TS), ps.Refused("unknown_event"))
        self.assertEqual(ps.record(self.conn, KEY, "approved_ok", ""), ps.Refused("bad_ts"))
        self.assertEqual(ps.record(self.conn, KEY, "approved_ok", "t" * 65), ps.Refused("bad_ts"))
        self.assertEqual(ps.record(self.conn, KEY, "approved_ok", 5), ps.Refused("bad_ts"))
        self.assertEqual(ps.promote(self.conn, KEY, None), ps.Refused("bad_ts"))
        self.assertEqual(ps.connect(None), ps.Refused("bad_path"))
        self.assertEqual(ps.connect(5), ps.Refused("bad_path"))
        self.assertEqual(ps.connect(self.tmp.name), ps.Refused("database_error"))  # a folder
        self.assertEqual(self.rows(), [])

    def test_hostile_text_never_raises(self):
        values = HOSTILE_TEXT + ("\ud800", "a\x00b", "k" * 10_000, KEY + "\u202e", KEY.replace("W", "\u0130"))

        def check(value):
            for key, ts in ((value, TS), (KEY, value), (f"op:list_dir|in:C:\\{value}", TS)):
                self.assertIsInstance(ps.record(self.conn, key, "approved_ok", ts), (int, ps.Refused))
                self.assertIsInstance(ps.promote(self.conn, key, ts), (int, ps.Refused))
                self.assertIsInstance(ps.count_since_revoke(self.conn, key), int)
                self.assertIsInstance(ps.is_promoted(self.conn, key), bool)
                self.assertIsInstance(ps.should_ask(self.conn, key), bool)
                self.assertIsInstance(ps.is_typed_key(key), bool)
            self.assertIsInstance(ps.record(self.conn, KEY, value, TS), ps.Refused)
            conn = ps.connect(Path(self.tmp.name) / value[:50])
            self.assertIsInstance(conn, (sqlite3.Connection, ps.Refused))
            if isinstance(conn, sqlite3.Connection):
                conn.close()

        each(self, values, check)

    def test_closed_or_broken_connection_fails_closed(self):
        self.put("approved_ok", 5)
        self.conn.close()
        self.assertEqual(ps.record(self.conn, KEY, "approved_ok", TS), ps.Refused("database_error"))
        self.assertEqual(ps.count_since_revoke(self.conn, KEY), 0)
        self.assertIs(ps.is_promoted(self.conn, KEY), False)
        self.assertIs(ps.should_ask(self.conn, KEY), False)
        for conn in (None, "conn", object()):
            self.assertEqual(ps.count_since_revoke(conn, KEY), 0)
            self.assertIs(ps.is_promoted(conn, KEY), False)
            self.assertIs(ps.should_ask(conn, KEY), False)


class InsertOnlyTest(_DbCase):
    def test_source_has_no_mutating_sql_and_no_shell_key_path(self):
        source = (ROOT / "jarvis" / "promote_store.py").read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"\b(update|delete|replace|drop|alter|truncate|vacuum)\b", source, re.I))
        self.assertNotIn("cmd_guard", source)
        self.assertNotIn("risk_table", source)
        self.assertNotIn("%", ps.SCHEMA_SQL)
        self.assertIsNone(re.search(r"execute\(\s*f[\"']|\.format\(", source))  # parameters only

    def test_store_only_inserts_and_selects(self):
        actions = []

        def spy(action, *_):
            actions.append(action)
            return sqlite3.SQLITE_OK

        self.conn.set_authorizer(spy)
        self.put("approved_ok", 5)
        ps.should_ask(self.conn, KEY)
        ps.promote(self.conn, KEY, TS)
        self.put("revoked")
        ps.is_promoted(self.conn, KEY)
        self.conn.set_authorizer(None)
        self.assertIn(sqlite3.SQLITE_INSERT, actions)
        allowed = {sqlite3.SQLITE_INSERT, sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_TRANSACTION,
                   sqlite3.SQLITE_FUNCTION}
        self.assertEqual(set(actions) - allowed, set())

    def test_rows_are_never_changed(self):
        self.put("approved_ok", 3)
        first = self.rows()
        self.put("rejected")
        self.put("approved_ok", ps.N)
        self.assertIsInstance(ps.promote(self.conn, KEY, TS), int)
        self.put("revoked")
        self.open()  # reconnecting never rewrites rows
        self.assertEqual(self.rows()[:3], first)
        self.assertEqual([r[3] for r in self.rows()],
                         ["approved_ok"] * 3 + ["rejected"] + ["approved_ok"] * ps.N + ["promoted", "revoked"])

    def test_schema_is_one_additive_table(self):
        self.assertEqual(SCHEMA_VERSION, 10)
        self.assertNotIn("ALTER", ps.SCHEMA_SQL.upper())
        self.assertEqual(ps.SCHEMA_SQL.upper().count("CREATE TABLE IF NOT EXISTS"), 1)
        names = {r[0] for r in self.conn.execute("SELECT name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'")}
        self.assertEqual(names, {ps.TABLE_NAME, "idx_cmd_shape_events_key"})
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute("INSERT INTO cmd_shape_events (ts, shape_key, event) VALUES (?, ?, ?)",
                              (TS, KEY, "approved"))
        self.assertEqual(ps.EVENTS, {"approved_ok", "approved_failed", "rejected", "promoted", "revoked"})


# FLAKE7: 40 rows one after the other, so 180 s leaves 4.5 s for each; a store call gives up on a lock after 5 s
WRITERS_S = 180
# one wait at the meeting point; longer than WRITERS_S, so a stuck writer is always told by write_both
MEET_S = 240


class _LateWakeBarrier(threading.Barrier):
    """Holds the released waiter of the last row until the other writer has ended (FLAKE2FIX F1).

    Barrier.wait raises when the barrier is broken by the time the waiter runs again; so does this one.
    """

    def __init__(self, rows):
        super().__init__(2)
        self.rows, self.met, self.held = rows, {}, []

    def wait(self, timeout=None):
        me = threading.current_thread()
        self.met[me] = self.met.get(me, 0) + 1
        index = super().wait(timeout)
        if index == 0 and self.met[me] == self.rows:  # 0: came first, so it was the one waiting
            for other in [t for t in self.met if t is not me]:
                other.join(WRITERS_S)
                self.held.append(not other.is_alive())
            if self.broken:
                raise threading.BrokenBarrierError
        return index


class _AbortSpyBarrier(threading.Barrier):
    def __init__(self):
        super().__init__(2)
        self.aborted_by = []

    def abort(self):
        self.aborted_by.append(threading.current_thread())
        super().abort()


class ConcurrencyTest(_DbCase):
    def write_both(self, keys, turn, limit=WRITERS_S):
        """One thread per key writes 20 rows; returns what ps.record gave, only after both writers ended.

        A writer that still runs after limit seconds fails the test, and both are woken first.
        """
        results = []

        def work(key):
            conn = ps.connect(self.path)
            try:
                for _ in range(20):
                    turn.wait(MEET_S)
                    results.append(ps.record(conn, key, "approved_ok", TS))
            except BaseException:
                # only a writer that stops early wakes the other; after a normal end the other may still
                # be on its way out of turn.wait() for the last row and an abort would cost it that row
                turn.abort()
                raise
            finally:
                conn.close()

        threads = [threading.Thread(target=work, args=(k,), daemon=True) for k in keys]
        end = time.monotonic() + limit
        for t in threads:
            t.start()
        for t in threads:
            t.join(max(0, end - time.monotonic()))
        stuck = [t for t in threads if t.is_alive()]
        if stuck:
            turn.abort()
            for t in stuck:
                t.join(30)  # a woken writer only closes its connection; one in a store call ends within its busy wait
            self.fail(f"a writer is stuck: {len(stuck)} of {len(threads)} still ran after {limit} s; "
                      f"both were woken and {sum(t.is_alive() for t in stuck)} did not end")
        return results

    def test_two_writers_keep_every_row(self):
        keys = [typed_ops.shape_key(typed_ops.ListDir(), wd, TRUSTED) for wd in ("C:\\a", "C:\\b")]
        self.assertEqual(keys, ["op:list_dir|in:C:\\A", "op:list_dir|in:C:\\B"])
        # FLAKE2: the writers meet before every row, so each of the 20 rows is written against the other
        # writer and neither can run a burst that outlasts the other's 5 s busy wait (slow disk: CI)
        results = self.write_both(keys, threading.Barrier(2))
        self.assertTrue(all(type(r) is int for r in results), results)
        self.assertEqual(len(set(results)), 40)
        for key in keys:
            self.assertEqual(ps.count_since_revoke(self.conn, key), 20)

    def test_late_waiter_of_the_last_row_keeps_its_row(self):
        keys = [typed_ops.shape_key(typed_ops.ListDir(), wd, TRUSTED) for wd in ("C:\\a", "C:\\b")]
        turn = _LateWakeBarrier(20)
        errors = []
        with mock.patch.object(threading, "excepthook", lambda args: errors.append(args.exc_type)):
            results = self.write_both(keys, turn)
        self.assertEqual(turn.held, [True])  # one waiter was held, and the other writer had ended by then
        self.assertEqual(errors, [])
        self.assertEqual(len(set(results)), 40)
        for key in keys:
            self.assertEqual(ps.count_since_revoke(self.conn, key), 20)

    def test_writer_that_stops_early_wakes_the_other(self):
        keys = [typed_ops.shape_key(typed_ops.ListDir(), wd, TRUSTED) for wd in ("C:\\a", "C:\\b")]
        turn = _AbortSpyBarrier()
        real, stopped, errors = ps.record, [], []

        def record(conn, key, event, ts):
            if key == keys[0]:
                stopped.append(threading.current_thread())
                raise RuntimeError("writer stops early")
            return real(conn, key, event, ts)

        with mock.patch.object(ps, "record", record), \
                mock.patch.object(threading, "excepthook", lambda args: errors.append(args.exc_type)):
            results = self.write_both(keys, turn)
        self.assertEqual(turn.aborted_by[:1], stopped)  # woken by the abort, not by the bound of the wait
        self.assertCountEqual(errors, [RuntimeError, threading.BrokenBarrierError])
        self.assertLessEqual(len(results), 1)
        self.assertIs(turn.broken, True)

    def test_slow_commits_lose_no_row(self):
        """FLAKE7: three rows of 1.6 s; a join bound of 30 s or less runs out 60 times faster, as if all were slow."""
        keys = [typed_ops.shape_key(typed_ops.ListDir(), wd, TRUSTED) for wd in ("C:\\a", "C:\\b")]
        real_record, real_join, slow = ps.record, threading.Thread.join, [1.6] * 3

        def record(conn, key, event, ts):
            if key == keys[0] and slow:
                time.sleep(slow.pop())
            return real_record(conn, key, event, ts)

        def join(thread, timeout=None):
            real_join(thread, timeout / 60 if timeout is not None and timeout <= 30 else timeout)

        before = set(threading.enumerate())
        with mock.patch.object(ps, "record", record), mock.patch.object(threading.Thread, "join", join):
            results = self.write_both(keys, threading.Barrier(2))
            left = set(threading.enumerate()) - before
        for t in left:
            t.join(WRITERS_S)  # a red run must not leave a writer on the database file
        self.assertEqual(left, set())
        self.assertEqual(len(set(results)), 40)
        for key in keys:
            self.assertEqual(ps.count_since_revoke(self.conn, key), 20)

    def test_neg_a_stuck_writer_fails_with_its_own_sentence(self):
        keys = [typed_ops.shape_key(typed_ops.ListDir(), wd, TRUSTED) for wd in ("C:\\a", "C:\\b")]
        turn = threading.Barrier(3)  # the third never comes: both writers wait at the meeting point
        ended = []
        with mock.patch.object(threading, "excepthook", lambda args: ended.append((args.thread, args.exc_type))):
            with self.assertRaisesRegex(self.failureException,
                                        "a writer is stuck: 2 of 2 still ran after 0.2 s; both were woken and 0 did"):
                self.write_both(keys, turn, limit=0.2)
        self.assertEqual([kind for _, kind in ended], [threading.BrokenBarrierError] * 2)
        self.assertEqual([t for t, _ in ended if t.is_alive()], [])
        self.assertEqual(self.rows(), [])


class LivePathTest(unittest.TestCase):
    def test_only_the_temp_database_is_opened(self):
        seen = []
        real = sqlite3.connect

        def spy(path, *args, **kwargs):
            seen.append(Path(path).resolve())
            return real(path, *args, **kwargs)

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(ps.sqlite3, "connect", spy):
            conn = ps.connect(Path(tmp) / "promote.db")
            try:
                for i in range(ps.N):
                    ps.record(conn, KEY, "approved_ok", f"{TS}#{i}")
                self.assertIs(ps.should_ask(conn, KEY), True)
            finally:
                conn.close()
            self.assertEqual(seen, [(Path(tmp) / "promote.db").resolve()])
        forbidden = ((ROOT / "data").resolve(), (Path.home() / ".jarvis").resolve())
        for path in seen:
            self.assertNotEqual(path.name.lower(), "jarvis.db")
            self.assertFalse(path.name.lower().startswith(".env"))
            for root in forbidden:
                self.assertFalse(path.is_relative_to(root), path)


_FRESH_IMPORT = (
    "import json, sys\n"
    "sys.path.insert(0, sys.argv[1])\n"
    "import jarvis\n"
    "base = set(sys.modules)\n"
    "import jarvis.promote_store\n"
    "print(json.dumps({'all': sorted(sys.modules), 'new': sorted(set(sys.modules) - base)}))\n"
)
# network, process, Credential Manager and model client modules (NEG: no model/auth/network call)
_NET_AUTH_MODEL = ("socket", "_socket", "ssl", "_ssl", "http", "urllib.request", "subprocess", "asyncio", "ctypes",
                   "_ctypes", "keyring", "win32cred", "anthropic", "openai", "httpx", "requests", "smtplib", "ftplib",
                   "jarvis.providers", "jarvis.codex", "jarvis.antigravity", "jarvis.connectors", "jarvis.telegram",
                   "jarvis.gmail", "jarvis.github", "jarvis.browser", "jarvis.policy_proxy", "jarvis.engine_proc",
                   "jarvis.cmd_run", "jarvis.trusted_exec", "jarvis.core")


class NoExternalCallTest(unittest.TestCase):
    """NEG no model/auth/network call: by import (direct, aliased, dynamic, transitive) and by runtime call."""

    def test_source_imports_only_stdlib_storage(self):
        tree = ast.parse((ROOT / "jarvis" / "promote_store.py").read_text(encoding="utf-8"))
        imports, names, attrs, mod_attrs, texts = set(), set(), set(), set(), []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.update(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom):  # "from os import system" is os.system, not os
                imports.update(f"{'.' * node.level}{node.module or ''}.{a.name}" for a in node.names)
            elif isinstance(node, ast.Name):
                names.add(node.id)
            elif isinstance(node, ast.Attribute):
                attrs.add(node.attr)
                if isinstance(node.value, ast.Name) and node.value.id in ("os", "re", "sqlite3", "unicodedata"):
                    mod_attrs.add(f"{node.value.id}.{node.attr}")
            elif isinstance(node, ast.Constant) and type(node.value) is str:
                texts.append(node.value)
        self.assertEqual(imports, {"__future__.annotations", "os", "re", "sqlite3", "unicodedata",
                                   "dataclasses.dataclass"})
        # allowlist: any other os.* (spawn*, exec*, open, environ, sys...) needs a review of this test
        self.assertLessEqual(mod_attrs, {"os.fspath", "os.PathLike", "re.compile", "sqlite3.connect",
                                         "sqlite3.Connection", "unicodedata.category", "unicodedata.normalize"})
        self.assertEqual(names & {"__import__", "__builtins__", "importlib", "eval", "exec", "compile", "open",
                                  "getattr", "globals", "vars"}, set())
        self.assertEqual(attrs & {"import_module", "__import__", "environ", "getenv", "system", "popen", "startfile",
                                  "execv", "spawnv", "load_extension", "enable_load_extension"}, set())
        self.assertEqual([t[:80] for t in texts if "://" in t or t.startswith("\\\\") or "ATTACH" in t.upper()], [])

    def test_fresh_import_loads_no_network_auth_or_model_module(self):
        # -S: a site .pth (cert injector) importing ssl must not turn this red; promote_store is stdlib-only
        done = subprocess.run([sys.executable, "-I", "-S", "-c", _FRESH_IMPORT, str(ROOT)], cwd=ROOT,
                              capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr[-300:])
        loaded = json.loads(done.stdout)
        self.assertEqual([m for m in loaded["new"] if m.split(".")[0] == "jarvis"], ["jarvis.promote_store"])
        hit = [m for m in loaded["all"] if any(m == f or m.startswith(f + ".") or m.startswith(f + "_")
                                               for f in _NET_AUTH_MODEL)]
        self.assertEqual(hit, [])

    def test_full_flow_makes_no_network_or_process_call(self):
        targets = [(socket.socket, "connect"), (socket.socket, "connect_ex"), (socket, "create_connection"),
                   (socket, "getaddrinfo"), (urllib.request, "urlopen"), (http.client.HTTPConnection, "connect"),
                   (subprocess, "Popen"), (os, "system")]
        if hasattr(os, "startfile"):
            targets.append((os, "startfile"))
        spies = []
        with contextlib.ExitStack() as stack, tempfile.TemporaryDirectory() as tmp:
            for owner, attr in targets:
                patcher = mock.patch.object(owner, attr, side_effect=AssertionError(attr))
                spies.append((attr, stack.enter_context(patcher)))
            conn = ps.connect(Path(tmp) / "promote.db")
            self.assertIsInstance(conn, sqlite3.Connection)
            try:
                for i in range(ps.N):
                    self.assertIsInstance(ps.record(conn, KEY, "approved_ok", f"{TS}#{i}"), int)
                self.assertIs(ps.should_ask(conn, KEY), True)
                self.assertIsInstance(ps.promote(conn, KEY, TS), int)
                self.assertIs(ps.is_promoted(conn, KEY), True)
                self.assertIsInstance(ps.record(conn, KEY, "revoked", TS), int)
                self.assertEqual(ps.count_since_revoke(conn, KEY), 0)
                self.assertEqual(ps.record(conn, "git status", "approved_ok", TS), NOT_TYPED)
            finally:
                conn.close()
        # promote_store swallows exceptions, so the proof is the call record, not a raise
        self.assertEqual([attr for attr, spy in spies if spy.called], [])
