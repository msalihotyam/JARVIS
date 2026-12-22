"""N6ACCEPT1: the read-only step-3 acceptance table (scripts/n6_accept.py), temp roots only."""

import builtins
import importlib.util
import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, HOSTILE_PATH_PARTS, HOSTILE_TEXT, deep_json, each, narrow_stdout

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
        more = len(hostile) - acc.LISTED_MAX  # the hostile set outgrows the listed-row cap
        self.assertGreater(more, 0)
        self.assertEqual(sorted(rows), ["(unreadable)", f"(unreadable) +{more} more", "L1"])
        self.assertIn(f"count=1 unreadable={len(hostile)}", total)
        with mock.patch("sys.stdout", new=io.StringIO()):
            self.assertEqual(acc.main([], root=self.root), 0)

    def test_long_hostile_note_line_never_reaches_the_regex(self):
        # N6ACCEPT1R2FIX F1 / CLREV-N6ACCEPT1R2 F1: lazy-group backtracking bait, 1 MiB took hours.
        text = "L9 agree: conveyor pass (x); n6 pass (" + "); n6 pass (" * 10000
        self.notes(note("L1", "pass"), json.dumps({"at": "x", "text": text}).encode())
        real, seen = acc._NOTE, []

        class Guard:  # raises at once instead of backtracking when an over-cap text arrives
            def fullmatch(self, s):
                seen.append(len(s))
                if len(s) > acc.NOTE_LINE_MAX:
                    raise AssertionError(f"regex ran on {len(s)} chars")
                return real.fullmatch(s)

        with mock.patch.object(acc, "_NOTE", Guard()):
            rows, total = self.rows()
            with mock.patch("sys.stdout", new=io.StringIO()):
                self.assertEqual(acc.main([], root=self.root), 0)
        self.assertEqual(sorted(rows), ["(unreadable)", "L1"])
        self.assertIn("count=1 unreadable=1", total)
        self.assertTrue(seen)

    def test_note_line_cap_boundary_counts_bytes_not_characters(self):
        # CDX F8: valid JSON of exactly cap and cap+1 bytes, padded with a 2-byte character.
        def padded(lane, size):
            line = json.dumps({"at": "x", "text": json.loads(note(lane, "pass"))["text"], "pad": ""},
                              ensure_ascii=False).encode()
            n = size - len(line)
            raw = line[:-2] + ("é" * (n // 2) + "x" * (n % 2)).encode() + b'"}'
            self.assertEqual(len(raw), size)
            json.loads(raw)  # valid: only the byte cap can make it unreadable
            return raw

        at_cap, over = padded("L1", acc.NOTE_LINE_MAX), padded("L2", acc.NOTE_LINE_MAX + 1)
        self.assertLessEqual(len(over.decode()), acc.NOTE_LINE_MAX)  # a character cap would accept it
        self.notes(at_cap, over)
        rows, total = self.rows()
        self.assertEqual(sorted(rows), ["(unreadable)", "L1"])
        self.assertIn("count=1 unreadable=1", total)

    def test_duplicate_keys_are_unreadable_never_last_wins(self):
        # CDX F5: a second "text" key must not replace the first one.
        dup = note("L1", "block")[:-1] + b', "text": ' + json.dumps(json.loads(note("L1", "pass"))["text"]).encode() + b"}"
        self.notes(dup)
        rows, total = self.rows()
        self.assertEqual(sorted(rows), ["(unreadable)"])
        self.assertIn("count=0 unreadable=1", total)

    def test_unreadable_rows_are_capped_with_a_more_row(self):
        # CDX F6: one garbage line per byte must not mean one listed row per line.
        self.notes(note("L1", "pass"), *[b"x"] * (acc.LISTED_MAX + 5))
        lines = acc.build(self.root).splitlines()
        listed = [r for r in lines if r.startswith("| (unreadable) |")]
        self.assertEqual(len(listed), acc.LISTED_MAX)
        self.assertEqual(listed[-1].split(" | ")[-1], f"build/n6/notes.jsonl:{acc.LISTED_MAX + 1} |")
        self.assertEqual([r for r in lines if r.startswith("| (unreadable) +")],
                         ["| (unreadable) +5 more | - | - | - | - | - | build/n6/notes.jsonl |"])
        self.assertIn(f"count=1 unreadable={acc.LISTED_MAX + 5}", lines[-1])

    def test_slice_rows_are_capped_but_counts_cover_all(self):
        self.notes(note("A1", "pass"), note("B1", "pass"), note("C1", "block"))
        with mock.patch.object(acc, "ROWS_MAX", 2):
            rows, total = self.rows()
        self.assertEqual(sorted(rows), ["(more) +1 slices", "A1", "B1"])
        # no reports: all three MISSING rows leave the agreement (N6ACCEPT3 F4)
        self.assertIn("count=3 unreadable=0 | agreement=olculemedi | false_pass=2", total)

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

    def test_hostile_numbers_never_measure(self):
        def check(value):
            self.notes(note("L1", "pass", marks=f" [conveyor_s={value}] [n6_s=1.0]"))
            self.passes(pass_line(RUN_A), exit_line(RUN_A, value))
            rows, total = self.rows()
            cell = rows["L1"][5] if "L1" in rows else "-"  # a non-numeric marker is an unreadable row
            self.assertRegex(cell, r"^(-|cv=\d+\.\d+ n6=1\.0)$")  # finite, never negative, never guessed
            self.assertIn("runs=1" if type(value) is int else "runs=0", total)  # bool/float/str/None: no
        each(self, HOSTILE_NUMBERS, check)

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

    def test_duplicate_exit_key_is_unreadable_never_last_wins(self):
        # CDX F5: {"exit":1,"exit":0} was read as exit 0.
        self.notes(note("L1", "pass"))
        self.passes(pass_line(RUN_A), b'{"at": "x", "run": "' + RUN_A.encode() + b'", "exit": 1, "exit": 0}')
        _, total = self.rows()
        self.assertIn("exit0=- runs=0", total)
        self.assertIn("exit_not_measurable=1", total)
        self.assertIn("passes_unreadable=1", total)

    def test_conflicting_exits_for_one_run_are_unreadable_never_last_wins(self):
        # CDX-N6ACCEPT2-C2 F8: exit 1 rotated + exit 0 live was read as exit0=100.0%.
        self.notes(note("L1", "pass"))
        self.passes(pass_line(RUN_A), exit_line(RUN_A, 1), name="passes.1.jsonl")
        self.passes(exit_line(RUN_A, 0),  # across files
                    pass_line(RUN_B), exit_line(RUN_B, 0), exit_line(RUN_B, 0),  # same exit twice: one run
                    pass_line(RUN_C), exit_line(RUN_C, 0), exit_line(RUN_C, 1), exit_line(RUN_C, 0))  # same file
        _, total = self.rows()
        self.assertIn("exit0=100.0% runs=1", total)
        self.assertIn("exit_not_measurable=2", total)
        self.assertIn("passes_unreadable=3", total)

    def test_non_json_constants_are_unreadable(self):
        # CDX-N6ACCEPT2-C2 F10: json.loads accepted NaN / Infinity / -Infinity.
        lines = [b'{"at": "x", "run": "' + r.encode() + b'", "exit": 0, "pad": ' + c + b'}'
                 for r, c in ((RUN_A, b"NaN"), (RUN_B, b"Infinity"), (RUN_C, b"-Infinity"))]
        self.passes(*lines)
        self.notes(note("L1", "pass"), b'{"at": "x", "text": "L2 agree: conveyor pass (r); n6 pass (w)", "n": NaN}')
        rows, total = self.rows()
        self.assertNotIn("L2", rows)
        self.assertIn("count=1 unreadable=1", total)
        self.assertIn("exit0=- runs=0", total)
        self.assertIn("passes_unreadable=3", total)

    def test_pass_line_cap_boundary_counts_bytes_not_characters(self):
        # CDX-N6ACCEPT2-C2 F12: an otherwise valid exit record isolates the PASS_LINE_MAX guard.
        def padded(run, size):
            raw = json.dumps({"at": "x", "run": run, "exit": 0, "pad": ""}).encode()
            k = size - len(raw)
            return json.dumps({"at": "x", "run": run, "exit": 0, "pad": "é" * (k // 2) + "x" * (k % 2)},
                              ensure_ascii=False).encode()

        at, over = padded(RUN_A, acc.PASS_LINE_MAX), padded(RUN_B, acc.PASS_LINE_MAX + 1)
        self.assertEqual((len(at), len(over)), (acc.PASS_LINE_MAX, acc.PASS_LINE_MAX + 1))
        self.assertLess(len(over.decode()), acc.PASS_LINE_MAX)  # under the cap in characters
        self.notes(note("L1", "pass"))
        self.passes(at, over)
        _, total = self.rows()
        self.assertIn("exit0=100.0% runs=1", total)
        self.assertIn("passes_unreadable=1", total)

    def test_over_cap_passes_are_refused_nonzero(self):
        self.notes(note("L1", "pass"))
        self.passes(pass_line(RUN_A), exit_line(RUN_A, 0))
        with mock.patch.object(acc, "PASSES_CAP", 10):
            self.assertIsInstance(acc.build(self.root), acc.Refused)
            with mock.patch("sys.stderr", new=io.StringIO()):
                self.assertNotEqual(acc.main([], root=self.root), 0)


def link_dir(target, link):
    """A directory junction on Windows (no privilege needed), a symlink elsewhere."""
    if sys.platform == "win32":
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        os.symlink(target, link, target_is_directory=True)


FAKE_DB = b"SQLite format 3\x00 fake, TEMP only"


class N6AcceptLinkTests(_Root):
    """P1/P2 (CDX F1, F2): inputs and --out never pass a link; fake TEMP data dirs only."""

    def setUp(self):
        super().setUp()
        self.data = self.root / "data"
        self.data.mkdir()
        self.db = self.data / "jarvis.db"
        self.db.write_bytes(FAKE_DB)
        self.report("L1", "PASS")
        self.notes(note("L1", "pass"))

    def refused(self, *argv):
        before = sorted(p.name for p in self.data.iterdir())
        with mock.patch("sys.stderr", new=io.StringIO()) as err, mock.patch("sys.stdout", new=io.StringIO()):
            self.assertEqual(acc.main(list(argv), root=self.root), 2)
        self.assertEqual(self.db.read_bytes(), FAKE_DB)
        self.assertEqual(sorted(p.name for p in self.data.iterdir()), before)
        return err.getvalue()

    def test_out_through_accept_junction_to_data_is_refused(self):
        link_dir(self.data, self.root / "build" / "n6" / "accept")
        for raw in ("build/n6/accept/jarvis.db", "build/n6/accept/t.md"):
            self.refused("--out", raw)

    def test_out_junction_is_refused_even_when_not_data(self):
        other = self.root / "elsewhere"
        other.mkdir()
        link_dir(other, self.root / "build" / "n6" / "accept")
        self.refused("--out", "build/n6/accept/t.md")
        self.assertEqual(list(other.iterdir()), [])

    def test_out_under_data_is_refused_without_the_link_walk(self):
        link_dir(self.data, self.root / "build" / "n6" / "accept")
        with mock.patch.object(acc, "_plain", return_value=None):
            self.assertIsInstance(acc.out_path(self.root, "build/n6/accept/t.md"), acc.Refused)

    def test_out_names_outside_the_allow_list_are_refused(self):
        (self.root / "build" / "n6" / "accept").mkdir()
        for raw in ("jarvis.db", "t.DB", "t.db.md", "t.md.", "t.md ", "x.db:t.md", "t.md:s", "t.txt",
                    "sub/t.md", ".md", "con.md:x"):
            self.refused("--out", f"build/n6/accept/{raw}")
        self.assertEqual(list((self.root / "build" / "n6" / "accept").iterdir()), [])

    def test_existing_or_linked_out_is_never_overwritten(self):
        accept = self.root / "build" / "n6" / "accept"
        accept.mkdir()
        (accept / "t.md").write_text("old")
        os.link(self.db, accept / "h.md")  # a hard link to the fake db
        link_dir(self.data, accept / "j.md")
        for name in ("t.md", "h.md", "j.md"):
            self.refused("--out", f"build/n6/accept/{name}")
        self.assertEqual((accept / "t.md").read_text(), "old")

    def test_linked_n6_dir_is_refused_and_never_followed(self):
        (self.root / "build" / "n6" / "notes.jsonl").replace(self.data / "notes.jsonl")
        (self.root / "build" / "n6").rmdir()
        link_dir(self.data, self.root / "build" / "n6")
        self.assertIsInstance(acc.build(self.root), acc.Refused)
        self.assertIn("n6: a link", self.refused())

    def test_linked_or_non_plain_inputs_are_refused(self):
        n6 = self.root / "build" / "n6"
        seen, real_open = [], builtins.open

        def spy(file, *a, **k):
            seen.append(str(file))
            return real_open(file, *a, **k)

        (n6 / "notes.jsonl").unlink()
        os.link(self.db, n6 / "notes.jsonl")  # hard link: the same file as the fake db
        with mock.patch("builtins.open", spy):
            self.assertIsInstance(acc.build(self.root), acc.Refused)
        self.assertEqual(seen, [])
        (n6 / "notes.jsonl").unlink()
        (n6 / "notes.jsonl").mkdir()  # a directory is not a plain file
        self.assertIsInstance(acc.build(self.root), acc.Refused)
        (n6 / "notes.jsonl").rmdir()
        self.notes(note("L1", "pass"))
        os.link(self.db, n6 / "passes.jsonl")
        self.assertIsInstance(acc.build(self.root), acc.Refused)
        (n6 / "passes.jsonl").unlink()
        link_dir(self.data, n6 / "passes.1.jsonl")
        self.assertIsInstance(acc.build(self.root), acc.Refused)

    def test_lstat_error_is_refused_not_absent(self):
        notes = self.root / "build" / "n6" / "notes.jsonl"
        with mock.patch.object(acc.os, "lstat", side_effect=PermissionError("denied")):
            self.assertIsInstance(acc._plain(self.root, notes), acc.Refused)
            self.assertIsInstance(acc._read_capped(self.root, notes, 1 << 20), acc.Refused)

    def test_linked_report_is_unreadable_not_pass(self):
        report = self.root / "build" / "reports" / "L1.md"
        report.unlink()
        (self.data / "r.md").write_text("STATUS: PASS\n")
        os.link(self.data / "r.md", report)
        rows, _ = self.rows()
        self.assertEqual(rows["L1"][1], "UNREADABLE")

    def test_file_replaced_while_opening_is_refused(self):
        real = os.fstat
        with mock.patch.object(acc.os, "fstat", lambda fd: os.stat_result((0,) * 10)):
            self.assertIsInstance(acc.build(self.root), acc.Refused)
        self.assertIs(os.fstat, real)

    def test_swapped_input_is_refused_before_any_read(self):
        # CDX-N6ACCEPT2-C2 F2: the swapped target was read (cap+1 bytes) before the identity check.
        reads, real_open = [], builtins.open

        class Spy:
            def __init__(self, f):
                self.f = f

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.f.close()

            def fileno(self):
                return self.f.fileno()

            def read(self, n):
                reads.append(n)
                return self.f.read(n)

        notes = self.root / "build" / "n6" / "notes.jsonl"
        with mock.patch.object(acc, "_plain", return_value=os.lstat(self.db)), \
                mock.patch.object(acc, "open", create=True, side_effect=lambda *a, **k: Spy(real_open(*a, **k))):
            self.assertIsInstance(acc._read_capped(self.root, notes, 1 << 20), acc.Refused)
            self.assertIsInstance(acc.build(self.root), acc.Refused)
        self.assertEqual(reads, [])

    def test_link_appearing_after_out_create_writes_nothing(self):
        # CDX-N6ACCEPT2-C2 F1: a swap between the pre-check and the "x" create went unnoticed.
        accept, real = self.root / "build" / "n6" / "accept", acc._plain
        for after in (acc.Refused("accept: a link"), os.lstat(self.db)):  # link appeared / other file
            def walk(root, path, after=after):
                return after if path.name == "t.md" and path.exists() else real(root, path)

            with mock.patch.object(acc, "_plain", walk), mock.patch.object(acc.os, "unlink") as unlink:
                self.assertIn("nothing written", self.refused("--out", "build/n6/accept/t.md"))
            unlink.assert_not_called()  # review H1: no path-based delete, the path may name another file
            self.assertEqual((accept / "t.md").read_bytes(), b"")  # left empty, refused again by "exists"
            (accept / "t.md").unlink()

    def test_out_create_time_path_swap_writes_nothing_and_never_overwrites(self):
        # CDX-N6ACCEPT2FIX F1: accept swapped for a real junction between the pre-check and the "x" create.
        # The junction trips the reparse refusal first; the dev/ino compare is pinned by the test above.
        n6, real_open = self.root / "build" / "n6", builtins.open
        other = self.root / "elsewhere"
        other.mkdir()

        def swap_on_create(target):
            def opener(file, mode="r", *a, **k):
                if mode == "x":
                    (n6 / "accept").rename(n6 / "accept.real")
                    link_dir(target, n6 / "accept")
                return real_open(file, mode, *a, **k)
            return opener

        # V1 empty outside dir, V2 data dir holding the name, V3 data dir without it
        for target, keep, said, left in ((other, None, "while creating", b""),
                                         (self.data, b"keep", "cannot write", b"keep"),
                                         (self.data, None, "while creating", b"")):
            with self.subTest(target=target.name, keep=keep):
                (target / "t.md").unlink(missing_ok=True)
                if keep is not None:
                    (target / "t.md").write_bytes(keep)
                (n6 / "accept").mkdir()
                try:
                    with mock.patch.object(acc, "open", create=True, side_effect=swap_on_create(target)), \
                            mock.patch("sys.stderr", new=io.StringIO()) as err, \
                            mock.patch("sys.stdout", new=io.StringIO()):
                        self.assertEqual(acc.main(["--out", "build/n6/accept/t.md"], root=self.root), 2)
                    self.assertIn(said, err.getvalue())
                    self.assertEqual(self.db.read_bytes(), FAKE_DB)
                    self.assertEqual((target / "t.md").read_bytes(), left)  # residual empty, never content
                    self.assertEqual(list((n6 / "accept.real").iterdir()), [])  # V5 the real dir got nothing
                finally:
                    if (n6 / "accept.real").exists():
                        os.rmdir(n6 / "accept")  # removes the junction only
                        (n6 / "accept.real").rename(n6 / "accept")
                    shutil.rmtree(n6 / "accept")

    def test_out_junction_in_the_mkdir_window_creates_nothing(self):
        # CDX-N6ACCEPT2FIX F1 V4: accept absent at out_path, a junction appears before the mkdir.
        other, real_mkdir = self.root / "elsewhere", Path.mkdir
        other.mkdir()

        def mkdir(path, *a, **k):
            if path.name == "accept":
                link_dir(other, path)
            return real_mkdir(path, *a, **k)

        with mock.patch.object(Path, "mkdir", mkdir):
            self.assertIn("a link appeared", self.refused("--out", "build/n6/accept/t.md"))
        self.assertEqual(list(other.iterdir()), [])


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


class N6AcceptAgreementTests(_Root):
    """N6ACCEPT3 (CDX-N6ACCEPT2FIX F2-F5): only rows valid on both sides enter the agreement."""

    def sha(self, lane):
        import hashlib
        return " [report_sha256=" + hashlib.sha256((self.root / "build" / "reports" / f"{lane}.md").read_bytes()).hexdigest() + "]"

    def blocked(self, count, missing):
        lanes = [f"B{i}" for i in range(count)]
        for lane in lanes[missing:]:
            self.report(lane, "BLOCKED")
        self.notes(*(note(lane, "block") for lane in lanes))
        return self.rows()[1]

    def test_all_blocked_notes_with_missing_reports_give_no_agreement(self):
        total = self.blocked(3, 3)
        self.assertIn("agreement=olculemedi", total)
        self.assertNotIn("100.0%", total)
        self.assertIn("valid=0 excluded=3 missing=3", total)

    def test_exactly_five_percent_excluded_still_gives_a_number(self):
        total = self.blocked(20, 1)
        self.assertIn("agreement=100.0%", total)
        self.assertIn("valid=19 excluded=1 missing=1", total)

    def test_just_over_five_percent_excluded_gives_no_number(self):
        total = self.blocked(19, 1)  # 1/19 = 5.26%
        self.assertIn("agreement=olculemedi", total)
        self.assertIn("valid=18 excluded=1 missing=1", total)

    def test_each_excluded_category_is_counted_separately(self):
        (self.root / "build" / "reports" / "U1.md").write_bytes(b"STATUS: PASS\n\xff\n")
        for lane in ("C1", "N1", "X1"):
            self.report(lane, "PASS")
        (self.root / "build" / "reports" / "T1.md").write_text("BRANCH: x\n")  # half-written: no STATUS
        self.notes(note("M1", "block"), note("U1", "pass"), note("C1", "pass", marks=SHA),
                   note("T1", "pass"), note("N1", "pass", marks=" [conveyor_s=1e999] [n6_s=1.0]"),
                   note("X1", "maybe"))
        rows, total = self.rows()
        self.assertIn("agreement=olculemedi", total)
        self.assertIn("valid=0 excluded=6 missing=1 bad_report=1 report_changed=1 torn=1 nan=1 n6_unmeasured=1", total)
        self.assertEqual([rows[k][3] for k in ("M1", "U1", "C1", "T1", "N1", "X1")],
                         ["missing", "bad_report", "report_changed", "torn", "nan", "n6_unmeasured"])

    def test_report_sha_mismatch_is_excluded_and_a_match_is_valid(self):
        for lane in ("S1", "S2"):
            self.report(lane, "PASS")
        self.notes(note("S1", "pass", marks=self.sha("S1")), note("S2", "pass", marks=SHA))
        rows, total = self.rows()
        self.assertEqual(rows["S1"][3], "yes")
        self.assertEqual(rows["S2"][3], "report_changed")
        self.assertIn("valid=1 excluded=1", total)
        self.assertIn("report_changed=1", total)
        self.assertIn("agreement=olculemedi", total)

    def test_unreadable_note_lines_count_toward_the_five_percent_gate(self):
        # F2 review H1/H2: 100 unreadable lines next to 1 valid row used to give 100.0%
        self.report("L1", "PASS")
        self.notes(*([b"{bad"] * 100), note("L1", "pass"))
        total = self.rows()[1]
        self.assertIn("agreement=olculemedi", total)
        self.assertIn("unreadable=100", total)
        # the newest L1 verdict is over the line cap: the older readable one must not give a number
        self.notes(note("L1", "pass"), note("L1", "block", marks=" " * acc.NOTE_LINE_MAX))
        self.assertIn("agreement=olculemedi", self.rows()[1])
        # 19 valid rows + 1 unreadable line = exactly 5%: still a number
        self.blocked(19, 0)
        path = self.root / "build" / "n6" / "notes.jsonl"
        path.write_bytes(path.read_bytes() + b"{bad\n")
        self.assertIn("agreement=100.0%", self.rows()[1])

    def test_total_row_keeps_the_header_cell_count(self):
        self.report("L1", "PASS")
        self.notes(note("L1", "pass"))
        table = acc.build(self.root).splitlines()
        self.assertEqual(table[-1].count(" | "), table[0].count(" | "))

    def test_valid_mixed_set_keeps_the_old_agreement(self):
        self.report("AGREE1", "PASS")
        self.report("AGREE2", "BLOCKED")
        self.report("DIS1", "PASS")
        self.notes(note("AGREE1", "pass", marks=self.sha("AGREE1")), note("AGREE2", "block"),
                   note("DIS1", "block", "disagree", marks=self.sha("DIS1")))
        _, total = self.rows()
        self.assertIn("agreement=66.7%", total)
        self.assertIn("valid=3 excluded=0", total)

    def test_rotation_between_the_two_passes_reads_is_refused(self):
        # F3: passes.jsonl rotated onto passes.1.jsonl after passes.1 was read lost B's exit 1.
        n6 = self.root / "build" / "n6"
        self.notes(note("L1", "pass"))
        (n6 / "passes.1.jsonl").write_bytes(pass_line(RUN_A) + b"\n" + exit_line(RUN_A, 0) + b"\n")
        (n6 / "passes.jsonl").write_bytes(pass_line(RUN_B) + b"\n" + exit_line(RUN_B, 1) + b"\n")
        real = acc._read_capped

        def rotate(root, path, cap):
            data = real(root, path, cap)
            if path.name == "passes.1.jsonl":
                os.replace(n6 / "passes.jsonl", n6 / "passes.1.jsonl")
                (n6 / "passes.jsonl").write_bytes(b"")
            return data

        with mock.patch.object(acc, "_read_capped", side_effect=rotate):
            self.assertIsInstance(acc.build(self.root), acc.Refused)

    def test_path_swapped_during_the_read_is_refused(self):
        # F2: the walk after the read must still reach the opened file.
        self.report("L1", "PASS")
        path = self.root / "build" / "reports" / "L1.md"
        self.assertIsInstance(acc._read_capped(self.root, path, 100), bytes)
        with mock.patch.object(acc, "_plain", side_effect=[os.lstat(path), acc.Refused("swapped")]):
            self.assertIsInstance(acc._read_capped(self.root, path, 100), acc.Refused)


if __name__ == "__main__":
    unittest.main()
