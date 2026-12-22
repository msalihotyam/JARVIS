"""PROMOTE1B0: the pure promote_flow adapter over promote_store (isolated temp sqlite only, no clock)."""

import ast
import sqlite3
import tempfile
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from jarvis import cmd_guard, typed_ops
from jarvis import promote_flow as pf
from jarvis import promote_store as ps

ROOT = Path(__file__).resolve().parents[1]
TRUSTED = {"python": "C:\\Py\\python.exe", "git": "C:\\Git\\git.exe"}
WORKDIR = "C:\\w"
REQ = typed_ops.ListDir()
KEY = typed_ops.shape_key(REQ, WORKDIR, TRUSTED)
TS = "2026-12-11T10:00:00Z"


class _Db(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.conn = ps.connect(Path(tmp.name) / "flow.db")
        self.assertIsInstance(self.conn, sqlite3.Connection)
        self.addCleanup(self.conn.close)

    def note(self, outcome, request=REQ):
        return pf.note(self.conn, request, WORKDIR, TRUSTED, outcome, TS)

    def rows(self):
        return self.conn.execute("SELECT shape_key, event FROM cmd_shape_events ORDER BY id").fetchall()


class OutcomeEventTest(unittest.TestCase):
    def test_three_outcomes_map_and_the_rest_is_none(self):
        for name in ("approved_ok", "approved_failed", "rejected"):
            self.assertEqual(pf.outcome_event(name), name)
        for other in ("promoted", "revoked", "APPROVED_OK", "approved_ok ", "", None, 5, b"approved_ok", ["rejected"]):
            self.assertIsNone(pf.outcome_event(other))


class KeyForTest(_Db):
    def test_built_request_gets_the_typed_ops_key(self):
        self.assertEqual(KEY, "op:list_dir|in:C:\\W")
        self.assertEqual(pf.key_for(REQ, WORKDIR, TRUSTED), KEY)

    def test_not_a_built_request_has_no_key_and_writes_no_row(self):
        shell = cmd_guard.shape_key("Get-ChildItem -Recurse .", "powershell", WORKDIR)
        refused = typed_ops.ReadFile("..\\..\\x.txt")
        self.assertIsInstance(typed_ops.build(refused, WORKDIR, TRUSTED), typed_ops.Refused)
        for bad in (shell, "Get-ChildItem .", "op:list_dir|in:C:\\W", None, refused):
            self.assertIsNone(pf.key_for(bad, WORKDIR, TRUSTED), repr(bad))
            for outcome in ("approved_ok", "approved_failed", "rejected"):
                self.assertIs(self.note(outcome, bad), False)
        self.assertEqual(self.rows(), [])

    def test_untrusted_exe_table_is_a_refusal_with_no_row(self):
        self.assertIsNone(pf.key_for(REQ, WORKDIR, {}))
        self.assertIs(pf.note(self.conn, REQ, WORKDIR, {}, "approved_ok", TS), False)
        self.assertEqual(self.rows(), [])


class NoteTest(_Db):
    def test_ask_exactly_at_the_fifth_approved_ok(self):
        answers = [self.note("approved_ok") for _ in range(ps.N)]
        self.assertEqual(answers, [False] * (ps.N - 1) + [True])
        self.assertEqual(self.rows(), [(KEY, "approved_ok")] * ps.N)

    def test_four_runs_never_ask(self):
        self.assertEqual([self.note("approved_ok") for _ in range(ps.N - 1)], [False] * (ps.N - 1))

    def test_every_run_from_the_fifth_on_is_due_until_the_streak_breaks(self):
        # PROMOTE1B1: one pending question at a time is the card layer's rule, so an unanswered ask is repeated
        for _ in range(ps.N - 1):
            self.note("approved_ok")
        self.assertEqual([self.note("approved_ok") for _ in range(3)], [True] * 3)
        self.assertIs(self.note("approved_failed"), False)
        self.assertIs(self.note("approved_ok"), False)

    def test_failure_or_rejection_between_runs_resets_the_count(self):
        for reset in ("approved_failed", "rejected"):
            self.setUp()
            for _ in range(ps.N - 1):
                self.assertIs(self.note("approved_ok"), False)
            self.assertIs(self.note(reset), False)
            self.assertEqual([self.note("approved_ok") for _ in range(ps.N)], [False] * (ps.N - 1) + [True])

    def test_unknown_outcome_writes_nothing(self):
        for other in ("promoted", "revoked", "", None, 1):
            self.assertIs(self.note(other), False)
        self.assertEqual(self.rows(), [])

    def test_keys_count_separately(self):
        sub = typed_ops.ListDir("sub")
        for _ in range(ps.N - 1):
            self.note("approved_ok")
            self.note("approved_ok", sub)
        self.assertIs(self.note("approved_ok", sub), True)
        self.assertIs(ps.should_ask(self.conn, KEY), False)

    def test_note_never_promotes(self):
        for _ in range(ps.N + 2):
            self.note("approved_ok")
        self.assertIs(ps.is_promoted(self.conn, KEY), False)
        self.assertNotIn("promoted", [event for _, event in self.rows()])

    def test_a_promoted_key_is_not_asked_again(self):
        for _ in range(ps.N - 1):
            self.note("approved_ok")
        self.assertIs(self.note("approved_ok"), True)
        self.assertIsInstance(ps.promote(self.conn, KEY, TS), int)  # the later wiring slice; here only the store
        self.assertIs(ps.should_ask(self.conn, KEY), False)

    def test_bad_connection_or_ts_returns_false(self):
        self.assertIs(pf.note(None, REQ, WORKDIR, TRUSTED, "approved_ok", TS), False)
        self.assertIs(pf.note(self.conn, REQ, WORKDIR, TRUSTED, "approved_ok", ""), False)
        self.assertEqual(self.rows(), [])


class TwoWritersTest(unittest.TestCase):
    """PROMOTE1B0FIX F1: a second connection writes between note()'s insert and its decision."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.a, self.b = (ps.connect(Path(tmp.name) / "two.db") for _ in range(2))
        self.addCleanup(self.a.close)
        self.addCleanup(self.b.close)

    def ok(self, n, conn=None):
        for _ in range(n):
            self.assertIsInstance(ps.record(conn or self.b, KEY, "approved_ok", TS), int)

    def note_a(self, *b_events, outcome="approved_ok", b_key=KEY):
        """note() on A; B records b_events right after A's row lands, before A decides."""
        real = ps.record

        def record_then_b(*args):
            row_id = real(*args)
            for event in b_events:
                self.assertIsInstance(real(self.b, b_key, event, TS), int)
            return row_id

        with mock.patch.object(ps, "record", side_effect=record_then_b):
            return pf.note(self.a, REQ, WORKDIR, TRUSTED, outcome, TS)

    def note_b(self):
        return pf.note(self.b, REQ, WORKDIR, TRUSTED, "approved_ok", TS)

    def test_every_row_from_the_fifth_on_is_due_even_after_a_sixth_landed(self):
        self.ok(ps.N - 1)
        self.assertIs(self.note_a("approved_ok"), True)
        self.assertEqual(ps.count_since_revoke(self.a, KEY), ps.N + 1)
        self.assertIs(self.note_b(), True)  # the one-pending-card rule is the card layer's

    def test_double_ask_an_earlier_row_does_not_ask(self):
        self.ok(ps.N - 2)
        self.assertIs(self.note_a("approved_ok"), False)  # A wrote the 4th, B the 5th
        last = self.b.execute("SELECT MAX(id) FROM cmd_shape_events").fetchone()[0]
        self.assertIs(pf._ask_at(self.b, KEY, last), True)

    def test_a_row_factory_without_index_access_is_false_not_a_raise(self):
        self.a.row_factory = lambda cur, row: {d[0]: v for d, v in zip(cur.description, row)}
        self.assertEqual([self.note_a() for _ in range(ps.N)], [False] * ps.N)
        self.a.row_factory = None
        self.assertEqual(ps.count_since_revoke(self.a, KEY), ps.N)

    def test_a_row_factory_with_a_non_int_count_is_false_not_a_raise(self):
        self.ok(ps.N)
        last = self.b.execute("SELECT MAX(id) FROM cmd_shape_events").fetchone()[0]
        self.a.row_factory = lambda cur, row: [str(v) for v in row]
        self.assertIs(pf._ask_at(self.a, KEY, last), False)
        self.a.row_factory = None
        self.assertIs(pf._ask_at(self.a, KEY, last), True)

    def test_reset_after_our_row_cancels_the_ask(self):
        for reset in ("rejected", "approved_failed", "revoked"):
            self.ok(ps.N - 1)
            self.assertIs(self.note_a(reset), False, reset)

    def test_reset_before_our_row_by_the_other_writer_counts(self):
        self.ok(ps.N - 2)
        self.assertIsInstance(ps.record(self.b, KEY, "rejected", TS), int)
        self.ok(1)
        self.assertIs(self.note_a(), False)

    def test_promotion_by_the_other_writer_cancels_the_ask(self):
        self.ok(ps.N)
        self.assertIsInstance(ps.promote(self.b, KEY, TS), int)
        self.assertIsInstance(ps.record(self.b, KEY, "revoked", TS), int)
        self.ok(ps.N - 1)
        self.assertIs(self.note_a("promoted"), False)

    def test_other_keys_rows_do_not_count(self):
        other = typed_ops.shape_key(typed_ops.ListDir("sub"), WORKDIR, TRUSTED)
        self.ok(ps.N - 1)
        self.assertIs(self.note_a("approved_ok", "rejected", "approved_ok", b_key=other), True)
        self.assertEqual(ps.count_since_revoke(self.a, other), 1)

    def test_our_own_reset_row_never_asks(self):
        self.ok(ps.N)
        for reset in ("rejected", "approved_failed"):
            self.assertIs(self.note_a(outcome=reset), False)
            self.ok(ps.N)

    def test_read_error_after_the_write_is_false(self):
        self.ok(ps.N - 1)
        self.a.set_authorizer(lambda action, *_: sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_SELECT else sqlite3.SQLITE_OK)
        self.assertIs(self.note_a(), False)
        self.a.set_authorizer(None)
        self.assertEqual(ps.count_since_revoke(self.a, KEY), ps.N)

    def test_bad_row_ids_never_ask(self):
        self.ok(ps.N)
        for bad in (0, -1):
            self.assertIs(pf._ask_at(self.a, KEY, bad), False, repr(bad))


def _calls_promote(tree):
    """Names the tree calls or references as promote (a call, an attribute, an import alias, a string key)."""
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", None)) == "promote":
            found.append(node.lineno)
        elif isinstance(node, ast.Attribute) and node.attr == "promote":
            found.append(node.lineno)
        elif isinstance(node, ast.alias) and node.name == "promote":
            found.append(node.name)
    return found


class NoAutoPromotionPinTest(unittest.TestCase):
    def test_promote_flow_has_no_promote_call(self):
        tree = ast.parse((ROOT / "jarvis" / "promote_flow.py").read_text(encoding="utf-8"))
        self.assertEqual(_calls_promote(tree), [])
        self.assertNotIn("promote", {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)})

    def test_promote_pin_catches_a_call(self):
        self.assertTrue(_calls_promote(ast.parse("import jarvis.promote_store as s\ns.promote(c, k, t)")))
        self.assertTrue(_calls_promote(ast.parse("from jarvis.promote_store import promote\npromote(c, k, t)")))

    def test_no_caller_of_promote_store_promote_outside_tests(self):
        seen, hits, tops = 0, [], set()
        # every tracked .py of the checkout (root, Agent Core, archive/v1-skeleton, ...), not a folder list; links are never followed
        listed = subprocess.run(["git", "ls-files", "-z", "--", "*.py"], cwd=ROOT, capture_output=True, check=True).stdout
        for rel in listed.decode("utf-8").split("\0"):
            path = ROOT / rel
            if not rel or rel.startswith("tests/") or path.is_symlink() or not path.is_file():
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            uses_store = any(
                (isinstance(n, ast.ImportFrom) and (n.module or "").split(".")[-1] == "promote_store")
                or (isinstance(n, ast.ImportFrom) and any(a.name == "promote_store" for a in n.names))
                or (isinstance(n, ast.Import) and any(a.name.endswith("promote_store") for a in n.names))
                for n in ast.walk(tree))
            seen += 1
            tops.add(rel.split("/")[0])
            if rel.startswith("archive/v1-skeleton/"):  # ARCHV1: the v1 skeleton's new home, still scanned
                tops.add(rel.split("/", 2)[2].split("/")[0])
            if uses_store and rel not in ("jarvis/promote_store.py", "jarvis/promote_card.py"):
                hits += [f"{rel}:{x}" for x in _calls_promote(tree)]
        self.assertGreater(seen, 50)
        self.assertLessEqual({"jarvis", "scripts", "dev", "archive", "contracts.py", "Agent Core", "Config"}, tops)
        self.assertEqual(hits, [])
        store = ast.parse((ROOT / "jarvis" / "promote_store.py").read_text(encoding="utf-8"))
        self.assertEqual([c for c in _calls_promote(store)], [])


if __name__ == "__main__":
    unittest.main()
