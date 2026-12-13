"""N6ACCEPT1: the read-only step-3 acceptance table (scripts/n6_accept.py), temp roots only."""

import builtins
import importlib.util
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.adversarial import HOSTILE_JSON, HOSTILE_PATH_PARTS, HOSTILE_TEXT, deep_json, each, narrow_stdout

ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location("n6_accept", ROOT / "scripts" / "n6_accept.py")
acc = importlib.util.module_from_spec(_SPEC)
sys.modules["n6_accept"] = acc  # the dataclass needs its module registered
_SPEC.loader.exec_module(acc)


def note(lane, n6, kind="agree", marks=""):
    text = f"{lane} {kind}: conveyor pass (r); n6 {n6} (why){marks} [origin=live]"
    return json.dumps({"at": "2026-12-01T00:00:00+00:00", "text": text}).encode()


# The N6RUNLOG1 runner's exact marker order (n6_shadow_run on main): sha, snap, durations, origin.
SHA = " [report_sha256=" + "a" * 64 + "] [snap=snap_x]"
RUN_A, RUN_B, RUN_C = "a" * 32, "b" * 32, "c" * 32


def pass_line(run=None, **extra):
    fields = {"at": "2026-12-01T00:00:00+00:00", "origin": "live", "judged": 1, "torn_retries": 0}
    if run is not None:
        fields["run"] = run
    return json.dumps({**fields, **extra}).encode()


def exit_line(run, code):
    return json.dumps({"at": "2026-12-01T00:00:01+00:00", "run": run, "exit": code}).encode()


class _Root(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "build" / "n6").mkdir(parents=True)
        (self.root / "build" / "reports").mkdir(parents=True)

    def notes(self, *lines):
        (self.root / "build" / "n6" / "notes.jsonl").write_bytes(b"\n".join(lines) + b"\n")

    def report(self, lane, status):
        (self.root / "build" / "reports" / f"{lane}.md").write_text(f"STATUS: {status}\nBRANCH: x\n")

    def rows(self):
        table = acc.build(self.root)
        self.assertIsInstance(table, str)
        lines = table.splitlines()
        return {r.split(" | ")[0][2:]: r.split(" | ") for r in lines[2:-1]}, lines[-1]


class N6AcceptTableTests(_Root):
    def test_agree_and_disagree_rows(self):
        self.report("AGREE1", "PASS")
        self.report("AGREE2", "BLOCKED")
        self.report("DIS1", "PASS")
        self.notes(note("AGREE1", "pass"), note("AGREE2", "block"), note("DIS1", "block", "disagree"))
        rows, total = self.rows()
        self.assertEqual(rows["AGREE1"][1:5], ["PASS", "pass", "yes", "no"])
        self.assertEqual(rows["AGREE2"][1:5], ["BLOCKED", "block", "yes", "no"])
        self.assertEqual(rows["DIS1"][1:5], ["PASS", "block", "no", "no"])
        self.assertIn("count=3 unreadable=0", total)
        self.assertIn("agreement=66.7%", total)

    def test_false_pass_only_for_n6_pass_against_conveyor_non_pass(self):
        self.report("FP1", "BLOCKED")
        self.report("OK1", "PASS")
        self.report("BLK1", "PASS")
        self.notes(note("FP1", "pass"), note("FP2", "pass"), note("OK1", "pass"), note("BLK1", "block"))
        rows, total = self.rows()
        self.assertEqual(rows["FP1"][4], "yes")
        self.assertEqual(rows["FP2"][1], "MISSING")  # no report is never PASS
        self.assertEqual(rows["FP2"][4], "yes")
        self.assertEqual(rows["OK1"][4], "no")
        self.assertEqual(rows["BLK1"][4], "no")  # N6 stricter than the conveyor is no false pass
        self.assertIn("false_pass=2", total)

    def test_missing_duration_is_dash_and_newest_note_wins(self):
        self.report("L1", "PASS")
        self.notes(note("L1", "block"), note("L1", "pass"))
        rows, total = self.rows()
        self.assertEqual(rows["L1"][2], "pass")
        self.assertEqual(rows["L1"][5], "-")
        self.assertEqual(rows["L1"][6], "build/n6/notes.jsonl:2 |")
        self.assertIn("exit0=-", total)

    def test_unreadable_report_is_not_pass(self):
        (self.root / "build" / "reports" / "BAD1.md").write_bytes(b"STATUS: PASS\xff\n")
        self.notes(note("BAD1", "pass"))
        rows, _ = self.rows()
        self.assertEqual(rows["BAD1"][1], "UNREADABLE")
        self.assertEqual(rows["BAD1"][4], "yes")

    def test_stdout_is_ascii_safe_and_exit_zero(self):
        self.report("L1", "PASS")
        self.notes(note("L1", "pass"))
        with narrow_stdout() as out:
            self.assertEqual(acc.main([], root=self.root), 0)
            out.flush()
        self.assertIn(b"| L1 | PASS | pass | yes | no | - |", out.buffer.getvalue())


class N6AcceptUnreadableTests(_Root):
    def test_hostile_lines_are_counted_unreadable_and_exit_zero(self):
        hostile = [v.encode() for v in HOSTILE_JSON] + [deep_json().encode(), b"\xff\xfe{}", b"[]"]
        hostile += [json.dumps({"at": "x", "text": t}).encode() for t in HOSTILE_TEXT]
        hostile.append(note("../x", "pass"))  # lane outside the lane alphabet
        hostile.append(note("L2", "PASS!"))  # verdict outside the verdict alphabet
        self.notes(note("L1", "pass"), *hostile)
        rows, total = self.rows()
        self.assertEqual(sorted(rows), ["(unreadable)", "L1"])
        self.assertIn(f"count=1 unreadable={len(hostile)}", total)
        with mock.patch("sys.stdout", new=io.StringIO()):
            self.assertEqual(acc.main([], root=self.root), 0)

    def test_long_hostile_note_line_never_reaches_the_regex(self):
        # N6ACCEPT1R2FIX F1: ~140 KB of lazy-group backtracking bait took 5 s, 1 MiB hours.
        text = "L9 agree: conveyor pass (x); n6 pass (" + "); n6 pass (" * 10000
        self.notes(note("L1", "pass"), json.dumps({"at": "x", "text": text}).encode())
        with mock.patch.object(acc, "_NOTE", wraps=acc._NOTE) as rx:
            rows, total = self.rows()
            with mock.patch("sys.stdout", new=io.StringIO()):
                self.assertEqual(acc.main([], root=self.root), 0)
        self.assertEqual(sorted(rows), ["(unreadable)", "L1"])
        self.assertIn("count=1 unreadable=1", total)
        self.assertTrue(rx.fullmatch.called)
        self.assertLessEqual(max(len(c.args[0]) for c in rx.fullmatch.call_args_list), acc.NOTE_LINE_MAX)

    def test_note_line_cap_boundary(self):
        line = note("L1", "pass")
        at_cap = line + b" " * (acc.NOTE_LINE_MAX - len(line))  # trailing blanks are valid JSON
        self.notes(at_cap, note("L2", "pass") + b" " * acc.NOTE_LINE_MAX, b"x" * (acc.NOTE_LINE_MAX + 1))
        rows, total = self.rows()
        self.assertEqual(sorted(rows), ["(unreadable)", "L1"])
        self.assertIn("count=1 unreadable=2", total)

    def test_over_cap_notes_are_refused_nonzero(self):
        self.notes(note("L1", "pass"))
        with mock.patch.object(acc, "NOTES_CAP", 10):
            self.assertIsInstance(acc.build(self.root), acc.Refused)
            with mock.patch("sys.stderr", new=io.StringIO()):
                self.assertNotEqual(acc.main([], root=self.root), 0)

    def test_notes_os_error_is_refused_not_raised(self):
        self.notes(note("L1", "pass"))
        with mock.patch("builtins.open", side_effect=PermissionError("locked")):
            self.assertIsInstance(acc.build(self.root), acc.Refused)


class N6AcceptOutTests(_Root):
    def test_unresolvable_out_is_refused_not_raised(self):
        with mock.patch.object(Path, "resolve", side_effect=OSError("bad")):
            self.assertIsInstance(acc.out_path(self.root, "build/n6/accept/t.md"), acc.Refused)

    def test_out_outside_accept_is_refused_and_nothing_written(self):
        self.notes(note("L1", "pass"))
        before = sorted(self.root.rglob("*"))

        def check(raw):
            with mock.patch("sys.stderr", new=io.StringIO()), mock.patch("sys.stdout", new=io.StringIO()):
                self.assertNotEqual(acc.main(["--out", raw], root=self.root), 0)
            self.assertEqual(sorted(self.root.rglob("*")), before)

        each(self, ("build/n6/x.md", "build/n6/accept", "build/n6/accept/../kpi.md",
                    str(Path(tempfile.gettempdir()) / "x.md"), *HOSTILE_PATH_PARTS), check)

    def test_out_inside_accept_writes_the_table(self):
        self.report("L1", "PASS")
        self.notes(note("L1", "pass"))
        self.assertEqual(acc.main(["--out", "build/n6/accept/t.md"], root=self.root), 0)
        text = (self.root / "build" / "n6" / "accept" / "t.md").read_text(encoding="utf-8")
        self.assertIn("| L1 | PASS | pass | yes | no | - |", text)


class N6AcceptRunLogTests(_Root):
    def passes(self, *lines, name="passes.jsonl"):
        (self.root / "build" / "n6" / name).write_bytes(b"\n".join(lines) + b"\n")

    def test_duration_markers_fill_the_cell_and_bad_values_are_dashes(self):
        for lane in ("D1", "D2", "D3", "D4"):
            self.report(lane, "PASS")
        self.notes(note("D1", "pass", marks=SHA + " [conveyor_s=12.5] [n6_s=3.25]"),
                   note("D2", "pass", marks=" [conveyor_s=1e999] [n6_s=1.0]"),  # infinite
                   note("D3", "pass", marks=" [conveyor_s=-1.0] [n6_s=1.0]"),  # negative
                   note("D4", "pass", marks=SHA))  # pre-N6RUNLOG1 note: no duration markers
        rows, total = self.rows()
        self.assertEqual(rows["D1"][5], "cv=12.5 n6=3.25")
        self.assertEqual([rows[k][5] for k in ("D2", "D3", "D4")], ["-", "-", "-"])
        self.assertIn("count=4 unreadable=0", total)
        self.assertIn("duration_not_measurable=3", total)

    def test_exit0_counts_only_runs_with_an_exit_line(self):
        self.notes(note("L1", "pass"))
        self.passes(pass_line(RUN_A), exit_line(RUN_A, 0), name="passes.1.jsonl")
        self.passes(pass_line(RUN_B), exit_line(RUN_B, 1),  # a failed run
                    pass_line(RUN_C),  # no exit line yet: not_measurable
                    pass_line())  # pre-N6RUNLOG1 pass line without run: not_measurable
        _, total = self.rows()
        self.assertIn("exit0=50.0% runs=2", total)
        self.assertIn("exit_not_measurable=2", total)
        self.assertIn("passes_unreadable=0", total)

    def test_hostile_passes_lines_are_counted_never_guessed(self):
        self.notes(note("L1", "pass"))
        hostile = [v.encode() for v in HOSTILE_JSON] + [deep_json().encode(), b"\xff\xfe{}", b"[]"]
        hostile += [exit_line(RUN_A, False), exit_line(RUN_A, "0"), exit_line(RUN_A, 0.0),
                    exit_line("A" * 32, 0), exit_line("../x", 0), pass_line(run=7),
                    json.dumps({"run": RUN_A, "exit": 0, "pad": "x" * 600}).encode()]  # over line cap
        hostile += [pass_line(run=t) for t in HOSTILE_TEXT]
        self.passes(*hostile)
        _, total = self.rows()
        self.assertIn("exit0=- runs=0", total)
        self.assertIn(f"passes_unreadable={len(hostile)}", total)
        with mock.patch("sys.stdout", new=io.StringIO()):
            self.assertEqual(acc.main([], root=self.root), 0)

    def test_over_cap_passes_are_refused_nonzero(self):
        self.notes(note("L1", "pass"))
        self.passes(pass_line(RUN_A), exit_line(RUN_A, 0))
        with mock.patch.object(acc, "PASSES_CAP", 10):
            self.assertIsInstance(acc.build(self.root), acc.Refused)
            with mock.patch("sys.stderr", new=io.StringIO()):
                self.assertNotEqual(acc.main([], root=self.root), 0)


class N6AcceptNoDatabaseTests(_Root):
    def test_kpi_db_is_never_opened(self):
        (self.root / "build" / "n6" / "kpi.db").write_bytes(b"SQLite format 3\x00")
        (self.root / "build" / "n6" / "passes.jsonl").write_bytes(exit_line(RUN_A, 0) + b"\n")
        self.report("L1", "PASS")
        self.notes(note("L1", "pass"))
        seen, real_open = [], builtins.open

        def spy(file, *a, **k):
            seen.append(str(file))
            return real_open(file, *a, **k)

        with mock.patch("builtins.open", spy), mock.patch("io.open", spy), \
                mock.patch.object(sqlite3, "connect", side_effect=AssertionError("db opened")):
            self.assertEqual(acc.main(["--out", "build/n6/accept/t.md"], root=self.root), 0)
        self.assertTrue(any(s.endswith("notes.jsonl") for s in seen))
        self.assertTrue(any(s.endswith("passes.jsonl") for s in seen))
        self.assertFalse([s for s in seen if s.endswith(".db")])


if __name__ == "__main__":
    unittest.main()
