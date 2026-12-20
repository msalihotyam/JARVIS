"""N6TOKENFILL1: the one-off NULL-only token backfill (scripts/n6_token_backfill.py).

Every case runs on a TemporaryDirectory build/n6/kpi.db + build/ledger/usage.json fixture; the
real build/n6/kpi.db and the real ledger are never opened. No wall clock: fixed epoch stamps.
Spec NAMED TESTS: negatives test_neg_dry_run_default_writes_nothing, test_neg_never_overwrites_non_null,
test_neg_no_exact_source_leaves_null_and_lists_it, test_neg_unreadable_source_exits_nonzero_writes_nothing,
test_neg_db_flag_required (+ test_neg_fill_error_rolls_back_every_fill); acceptance
test_apply_fills_null_once_and_second_apply_changes_nothing, test_apply_value_equals_the_new_slice_recording_path."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import shutil
import sqlite3
import subprocess  # nosec B404
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from jarvis import n6_kpi

_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, _SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)  # pyright: ignore[reportArgumentType]
    sys.modules[name] = module
    spec.loader.exec_module(module)  # pyright: ignore[reportOptionalMemberAccess]
    return module


bk = _load("n6_token_backfill")
lr = _load("n6_limited_run")

FRESH = "1970-01-01T03:17:40+03:00"  # usage.json generated_at (IST) == epoch 1060.0
LEDGER = {"A-1": {"total_tokens": 4321}, "B-2": {"total_tokens": 0}, "C-3": {"total_tokens": 10},
          "E-5": {"total_tokens": "5"}, "F-6": {"total_tokens": 555}, "G-7": {"total_tokens": 555},
          "H-8": {"total_tokens": 8}, "I-9": {"total_tokens": -3}}
ROWS = ["C-3\tNULL\tNULL\tstays NULL: ledger stamped before the last run end",
        "D-4\tNULL\tNULL\tstays NULL: no int by_lane total_tokens",
        "E-5\tNULL\tNULL\tstays NULL: no int by_lane total_tokens",
        "F-6\t99\tNULL\tskip: tokens already set",
        "G-7\t-1\tNULL\tskip: tokens already set",
        "H-8\tNULL\tNULL\tstays NULL: last run end unreadable",
        "I-9\tNULL\tNULL\tstays NULL: total_tokens out of range"]
PLAN = ["slice_id\tcurrent\tproposed\tsource",
        "A-1\tNULL\t4321\tusage.json by_lane[A-1].total_tokens",
        "B-2\tNULL\t0\tusage.json by_lane[B-2].total_tokens", *ROWS]
FILLED = {"A-1": 4321, "B-2": 0, "C-3": None, "D-4": None, "E-5": None, "F-6": 99, "G-7": -1,
          "H-8": None, "I-9": None}


class TokenBackfill(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.n6 = self.root / "build" / "n6"
        self.n6.mkdir(parents=True)
        self.db = self.n6 / "kpi.db"
        self.ledger_path = self.root / "build" / "ledger" / "usage.json"
        self.ledger_path.parent.mkdir(parents=True)
        self.ledger_path.write_text(json.dumps({"generated_at": FRESH, "by_lane": LEDGER}), encoding="utf-8")
        for sid, start, end in (("A-1", 940.0, 1000.0), ("B-2", 940.0, 1060.0), ("C-3", 1900.0, 2000.0),
                                ("D-4", 940.0, 1000.0), ("E-5", 940.0, 1000.0), ("F-6", 940.0, 1000.0),
                                ("G-7", 940.0, 1000.0), ("H-8", 940.0, 1000.0), ("I-9", 940.0, 1000.0)):
            n6_kpi.record_limited(self.db, n6_kpi.LimitedEvent(
                sid, "1", datetime.fromtimestamp(start, timezone.utc), datetime.fromtimestamp(end, timezone.utc),
                "PASS", "abcd1234"))
        with contextlib.closing(sqlite3.connect(self.db)) as connection:
            self.assertEqual(n6_kpi.backfill_slice_ends(connection), 9)  # the pre-KPITOKENS state: all NULL
            with connection:
                connection.execute("UPDATE n6_slice_end SET tokens = 99 WHERE slice_id = 'F-6'")
                connection.execute("UPDATE n6_slice_end SET tokens = -1 WHERE slice_id = 'G-7'")  # garbage, still set
                connection.execute("UPDATE n6_limited_event SET ended_at = 'garbage' WHERE slice_id = 'H-8'")

    def cli(self, *args: str, db: Path | None = None) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = bk.main(["--db", str(db or self.db), *args])
        return code, out.getvalue(), err.getvalue()

    def tokens(self, db: Path | None = None) -> dict[str, object]:
        with contextlib.closing(sqlite3.connect(db or self.db)) as connection:
            return dict(connection.execute("SELECT slice_id, tokens FROM n6_slice_end ORDER BY slice_id"))

    def files(self) -> dict[Path, bytes]:
        return {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}

    def test_neg_dry_run_default_writes_nothing(self):
        before = self.files()
        for args in ((), ("--dry-run",)):
            with self.subTest(args):
                code, out, err = self.cli(*args)
                self.assertEqual((code, err), (0, ""))
                lines = out.splitlines()
                self.assertEqual(lines[0], "MODE: dry-run (nothing written)")
                self.assertEqual(lines[3:], [*PLAN, "WOULD FILL: 2 SKIPPED: 7"])
                self.assertEqual(self.files(), before)  # no byte changed, no journal left behind

    def test_neg_never_overwrites_non_null(self):
        code, out, _ = self.cli("--apply")
        self.assertEqual(code, 0)
        self.assertIn("F-6\t99\tNULL\tskip: tokens already set", out)
        self.assertIn("G-7\t-1\tNULL\tskip: tokens already set", out)  # slice_ends reads -1 as None
        self.assertEqual((self.tokens()["F-6"], self.tokens()["G-7"]), (99, -1))  # the ledger's 555 never lands

    def test_neg_no_exact_source_leaves_null_and_lists_it(self):
        code, out, _ = self.cli("--apply")
        self.assertEqual(code, 0)
        for line in ROWS:
            self.assertIn(line, out.splitlines())
        got = self.tokens()
        self.assertEqual({s: got[s] for s in ("C-3", "D-4", "E-5", "H-8", "I-9")}, dict.fromkeys(
            ("C-3", "D-4", "E-5", "H-8", "I-9")))  # NULL, never 0, never a share of a total

    def test_neg_unreadable_source_exits_nonzero_writes_nothing(self):
        good = self.ledger_path.read_bytes()
        cases = {"missing": None, "badjson": b"{not json", "notutf8": b'{"generated_at": "\xff"}',
                 "toplist": b"[1]", "naive": json.dumps({"generated_at": "1970-01-01T03:17:40", "by_lane": {}}).encode(),
                 "nostamp": b'{"by_lane": {}}', "lanelist": json.dumps({"generated_at": FRESH, "by_lane": [1]}).encode(),
                 "oversize": "truncate", "overcap": "cap"}
        before = self.tokens()
        for name, data in cases.items():
            with self.subTest(name):
                self.ledger_path.write_bytes(good)
                cap = len(good) - 1 if data == "cap" else bk._USAGE_MAX  # overcap: valid JSON only the cap refuses
                if data is None:
                    self.ledger_path.unlink()
                elif data == "truncate":  # CK09: sparse, never a real large file
                    os.truncate(self.ledger_path, bk._USAGE_MAX + 1)
                elif data != "cap":
                    self.ledger_path.write_bytes(data)
                for args in ((), ("--apply",)):
                    with mock.patch.object(bk, "_USAGE_MAX", cap):
                        code, out, err = self.cli(*args)
                    self.assertEqual((code, out), (1, ""))
                    self.assertIn("usage.json", err)
                    if data in ("truncate", "cap"):
                        self.assertIn(f"over {cap} bytes", err)
                    self.assertEqual(self.tokens(), before)
        self.ledger_path.write_bytes(good)
        other = self.root / "other" / "build" / "n6"
        other.mkdir(parents=True)
        shutil.copytree(self.ledger_path.parent, other.parent / "ledger")
        (other / "garbage.db").write_bytes(b"not a database" * 100)
        with contextlib.closing(sqlite3.connect(other / "empty.db")) as connection:
            connection.execute("CREATE TABLE unrelated (x)")
        for name in ("missing.db", "garbage.db", "empty.db"):
            with self.subTest(name):
                snap = {p: p.read_bytes() for p in other.iterdir()}
                for args in ((), ("--apply",)):
                    code, out, err = self.cli(*args, db=other / name)
                    self.assertEqual((code, out), (1, ""))
                    self.assertTrue(err.startswith("ERROR: "), err)
                    if name == "empty.db":
                        self.assertIn("no n6_slice_end table", err)
                    self.assertEqual({p: p.read_bytes() for p in other.iterdir()}, snap)  # nothing created
        self.assertFalse((other / "missing.db").exists())
        # the real entry point: the exit code reaches the shell (raise SystemExit(main()))
        done = subprocess.run([sys.executable, str(_SCRIPTS / "n6_token_backfill.py"), "--db", str(other / "missing.db")],
                              capture_output=True, text=True, timeout=120, check=False)
        self.assertEqual((done.returncode, done.stdout), (1, ""))
        self.assertFalse((other / "missing.db").exists())

    def test_neg_fill_error_rolls_back_every_fill(self):
        real, calls = n6_kpi.fill_slice_tokens, []

        def second_fails(connection, sid, tokens):
            calls.append(sid)
            return real(connection, sid, tokens) if len(calls) == 1 else n6_kpi.SliceEndResult("error")

        with mock.patch.object(n6_kpi, "fill_slice_tokens", second_fails):
            code, out, err = self.cli("--apply")
        self.assertEqual((code, out, calls), (1, "", ["A-1", "B-2"]))
        self.assertEqual(err.strip(), "ERROR: B-2: fill_slice_tokens error; nothing written")
        self.assertEqual((self.tokens()["A-1"], self.tokens()["B-2"]), (None, None))  # A-1's fill rolled back

    def test_neg_db_flag_required(self):
        for argv in ([], ["--apply"], ["--dry-run"], ["--db", str(self.db), "--dry-run", "--apply"]):
            with self.subTest(argv), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as stop:
                    bk.main(argv)
                self.assertEqual(stop.exception.code, 2)
        self.assertEqual(set(self.tokens().values()), {None, 99, -1})

    def test_apply_fills_null_once_and_second_apply_changes_nothing(self):
        code, out, err = self.cli("--apply")
        self.assertEqual((code, err), (0, ""))
        lines = out.splitlines()
        self.assertEqual(lines[0], "MODE: apply")
        self.assertEqual(lines[3:], [*PLAN, "FILLED: 2 SKIPPED: 7"])
        self.assertEqual(self.tokens(), FILLED)
        code, out, _ = self.cli("--apply")
        self.assertEqual(code, 0)
        self.assertIn("A-1\t4321\tNULL\tskip: tokens already set", out)
        self.assertIn("B-2\t0\tNULL\tskip: tokens already set", out)
        self.assertEqual(out.splitlines()[-1], "FILLED: 0 SKIPPED: 9")
        self.assertEqual(self.tokens(), FILLED)

    def test_apply_value_equals_the_new_slice_recording_path(self):
        twin = self.root / "twin" / "build"
        shutil.copytree(self.root / "build", twin)
        with contextlib.redirect_stderr(io.StringIO()):
            lr._fill_tokens(twin / "n6", "A-1", 1000.0)  # N6KPITOKENS1's sweep on an emit of A-1
        self.assertEqual(self.cli("--apply")[0], 0)
        self.assertEqual(self.tokens(), self.tokens(twin / "n6" / "kpi.db"))  # every row, not one number
        self.assertEqual(self.tokens(), FILLED)


if __name__ == "__main__":
    unittest.main()
