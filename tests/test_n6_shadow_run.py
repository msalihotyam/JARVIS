"""N6-SHADOW1: the shadow runner (switch, cursor, KPI rows) and the live window report."""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("n6_shadow_run", ROOT / "scripts" / "n6_shadow_run.py")
assert _spec and _spec.loader
run = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(run)

from jarvis.n6_ci_watch import ShadowRecord  # noqa: E402
from jarvis.n6_kpi import KpiRow, record, rows  # noqa: E402
from jarvis import n6_presence as presence  # noqa: E402
from tests.adversarial import HOSTILE_PATH_PARTS, HOSTILE_TEXT, each  # noqa: E402
from jarvis import n6_shadow  # noqa: E402

SHA = "a" * 40
T0 = datetime(2026, 11, 11, 12, 0, tzinfo=timezone.utc)


def count_index_builds(*modules: object) -> tuple[list[object], contextlib.ExitStack]:
    """N6SHADOWFIX3: every chain_index build, patched where it is defined and where it is imported."""
    real, built, stack = n6_shadow.chain_index, [], contextlib.ExitStack()

    def counting(snap: object) -> dict[str, list[str]]:
        built.append(snap)  # the snapshot is kept alive, so its id stays unique for the count
        return real(snap)
    for module in (n6_shadow, *modules):
        stack.enter_context(mock.patch.object(module, "chain_index", counting))
    return built, stack


class ShadowRunTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.new_root()

    def new_root(self) -> None:
        """A filled root under a name never used before: a removed folder can stay for a moment."""
        self.root = Path(tempfile.mkdtemp(dir=self._tmp.name)).resolve()
        self.lanes = {"A": {"finished": True, "status": "PASS", "started_ts": "100", "finished_ts": "160"},
                      "B": {"finished": True, "status": "BLOCKED", "started_ts": "200", "finished_ts": "230"}}
        self.write("build/conveyor/lanes.json", json.dumps(self.lanes))
        self.write("build/conveyor/backlog.json", json.dumps({"slices": [{"id": "A"}, {"id": "B"}]}))
        self.write("build/conveyor/events.jsonl", json.dumps(
            {"event": "reader", "lane": "A", "reading": {"kind": "needs_salih", "summary": "Salih karar vermeli"}}) + "\n")
        self.write("build/reports/A.md", f"STATUS: PASS\nCOMMIT: {SHA}\n")
        self.write("build/reports/B.md", "STATUS: BLOCKED\n")
        self.write("build/ledger/usage.json", json.dumps({"by_lane": {"A": {"total_tokens": 1000},
                                                                     "B": {"total_tokens": 500}}}))
        self.db = self.root / "build" / "n6" / "kpi.db"
        self.notes = self.root / "build" / "n6" / "notes.jsonl"

    def write(self, rel: str, text: str) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def on(self) -> None:
        self.write("build/n6/SHADOW_ON", "")

    def judge(self, head=lambda lane: SHA, **kw) -> int:
        ticks = iter([0.0, 2.0])
        return run.judge(self.root, clock=lambda: T0, timer=lambda: next(ticks), head=head, **kw)

    def test_origin_is_live_by_default_and_carried_to_notes_and_rows(self) -> None:
        self.on()
        self.judge()  # the conveyor spawns the runner with no arguments
        lines = [json.loads(x)["text"] for x in self.notes.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(lines), 2)
        self.assertTrue(all(t.endswith(" [origin=live]") for t in lines), lines)
        self.assertEqual({r.origin for r in rows(self.db)}, {"live"})

    def test_n6runlog1_note_carries_both_durations_equal_to_the_kpi_rows(self) -> None:
        import re
        self.on()
        self.judge()  # fake timer: 2.0 s over two lanes -> n6 took 1.0 each
        notes = {}
        for line in self.notes.read_text(encoding="utf-8").splitlines():
            text = json.loads(line)["text"]
            m = re.search(r" \[conveyor_s=([^\]]+)\] \[n6_s=([^\]]+)\] \[origin=live\]$", text)
            self.assertIsNotNone(m, text)
            notes[text.split(" ", 1)[0]] = (float(m[1]), float(m[2]))
        kpi = {(r.slice_id, r.source): r.finish_seconds for r in rows(self.db)}
        self.assertEqual(notes, {lane: (kpi[(lane, "conveyor")], kpi[(lane, "n6")]) for lane in ("A", "B")})
        self.assertEqual(notes, {"A": (60.0, 1.0), "B": (30.0, 1.0)})

    def test_main_says_origin_live_on_stderr_only_when_origin_is_not_given(self) -> None:
        import contextlib
        import io
        for argv, expected in (([], "origin=live (default)\n"),(["--origin", "sweep"], "")):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(run.main(["--root", str(self.root), *argv]), 0)
            self.assertEqual(err.getvalue(), expected)

    def test_explicit_sweep_origin_is_carried(self) -> None:
        self.on()
        self.judge(origin="sweep")
        text = self.notes.read_text(encoding="utf-8")
        self.assertEqual(text.count(" [origin=sweep]"), 2)
        self.assertNotIn("origin=live", text)
        self.assertEqual({r.origin for r in rows(self.db)}, {"sweep"})
        with self.assertRaises(ValueError):
            self.judge(origin="manual")

    def test_switch_off_writes_nothing(self) -> None:
        self.assertEqual(self.judge(), 0)
        self.assertFalse(self.db.exists())
        self.assertFalse(self.notes.exists())

    def test_two_rows_per_judged_slice_with_the_fields(self) -> None:
        self.on()
        self.assertEqual(self.judge(), 4)
        got = {(r.slice_id, r.source): r for r in rows(self.db)}
        self.assertEqual(set(got), {("A", "conveyor"), ("A", "n6"), ("B", "conveyor"), ("B", "n6")})
        a = got["A", "conveyor"]
        self.assertEqual((a.passed, a.post_accept_defects, a.salih_interventions, a.quota_tokens,
                          a.finish_seconds, a.security_incidents), (True, 0, 1, 1000, 60.0, 0))
        n = got["A", "n6"]
        self.assertEqual((n.passed, n.salih_interventions, n.quota_tokens, n.finish_seconds,
                          n.security_incidents), (True, 0, 0, 1.0, 0))
        self.assertEqual((got["B", "conveyor"].passed, got["B", "n6"].passed), (False, False))
        self.assertEqual(a.recorded_at, T0)
        text = self.notes.read_text(encoding="utf-8")
        self.assertIn("A agree: conveyor pass", text)
        self.assertIn("B agree: conveyor block", text)

    def test_rerun_is_idempotent(self) -> None:
        self.on()
        self.assertEqual(self.judge(), 4)
        notes = self.notes.read_text(encoding="utf-8")
        self.assertEqual(self.judge(), 0)
        self.assertEqual(len(rows(self.db)), 4)
        self.assertEqual(self.notes.read_text(encoding="utf-8"), notes)

    def test_unknown_head_and_missing_tokens_write_no_rows(self) -> None:
        self.on()
        self.write("build/ledger/usage.json", json.dumps({"by_lane": {"A": {"total_tokens": 1000}}}))
        self.assertEqual(self.judge(head=lambda lane: None), 0)  # A unknown, B has no tokens
        self.assertFalse(self.db.exists())

    def test_unreadable_usage_json_judges_no_lane_and_never_raises(self) -> None:
        # FIX3 F3: usage.json is parsed too; deep nesting, bad JSON or a non-object reads as no tokens
        self.on()
        for text in ("[" * 100000 + "]" * 100000, "{bad", "[]", '{"by_lane": []}'):
            with self.subTest(text=text[:8]):
                self.write("build/ledger/usage.json", text)
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    self.assertEqual(self.judge(), 0)
                self.assertIn("usage.json unreadable", err.getvalue())
        self.assertFalse(self.db.exists())

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false",
             "-c", "core.autocrlf=false", *args],
            cwd=self.root, check=True, capture_output=True, text=True).stdout.strip()

    def real_repo(self) -> str:
        """self.root as a git repo whose worktree-A branch holds the commit A's report names."""
        self.git("init", "-q")
        self.git("add", "build/reports")
        self.git("commit", "-q", "-m", "x")
        sha = self.git("rev-parse", "HEAD")
        self.git("branch", "worktree-A")
        self.write("build/reports/A.md", f"STATUS: PASS\nCOMMIT: {sha}\n")
        return sha

    def test_default_head_on_a_plain_repo_writes_rows(self) -> None:
        self.real_repo()
        self.on()
        self.assertEqual(run.judge(self.root, clock=lambda: T0), 4)
        got = {(r.slice_id, r.source): r.passed for r in rows(self.db)}
        self.assertEqual((got["A", "conveyor"], got["A", "n6"]), (True, True))

    def test_default_head_with_a_multi_pack_index_and_packed_refs(self) -> None:
        sha = self.real_repo()
        self.git("repack", "-a", "-d", "-q")
        self.git("multi-pack-index", "write")
        self.git("pack-refs", "--all")
        pack = self.root / ".git" / "objects" / "pack"
        self.assertTrue(any(p.name.startswith("multi-pack-index") for p in pack.iterdir()))
        self.assertFalse((self.root / ".git" / "refs" / "heads" / "worktree-A").exists())
        self.on()
        self.assertEqual(run.judge(self.root, clock=lambda: T0), 4)
        self.assertIn("A agree",self.notes.read_text(encoding="utf-8"))
        self.assertEqual(run.branch_tip(self.n6(), self.root, "A"), sha)

    def n6(self):
        return run.N6(run.SimpleNamespace(clock=lambda: T0), store=None, notes=self.notes, clock=lambda: T0)

    def tip(self, lane: str = "A"):
        return run.branch_tip(self.n6(), self.root, lane)

    def test_branch_tip_variants(self) -> None:
        loose, packed = ".git/refs/heads/worktree-A", ".git/packed-refs"
        self.write(".git/HEAD", "ref: refs/heads/main\n")
        self.assertIsNone(self.tip())  # neither loose nor packed: branch deleted
        self.write(packed, f"# pack-refs with: peeled\n{'b' * 40} refs/heads/worktree-AB\n"
                           f"{'c' * 40} refs/heads/worktree-A\n^{'d' * 40}\n")
        self.assertEqual(self.tip(), "c" * 40)  # packed, exact name, peeled line skipped
        self.assertEqual(self.tip("AB"), "b" * 40)
        self.write(loose, "e" * 64 + "\r\n")
        self.assertEqual(self.tip(), "e" * 64)  # loose wins; sha-256 and CRLF accepted
        (self.root / loose).unlink()
        (self.root / loose / "x").mkdir(parents=True)
        self.assertEqual(self.tip(), "c" * 40)  # a directory there is not this ref
        for bad in ("../A", "A/B", "A\\B", "", ".A", "A..B", "A.lock", "C:A", "A\nB", "A B", "Ａ"):
            self.assertIsNone(self.tip(bad), bad)  # never a path outside refs/heads

    def test_branch_tip_fails_loudly_on_a_broken_store(self) -> None:
        loose = ".git/refs/heads/worktree-A"
        for content in ("", "abc", "A" * 40, "g" * 40, "ref: refs/heads/main", "a" * 41):
            self.write(loose, content)
            with self.assertRaises(RuntimeError, msg=content):
                self.tip()
        (self.root / loose).unlink()
        self.write(".git/packed-refs", "zz refs/heads/worktree-A\n")
        with self.assertRaises(RuntimeError):
            self.tip()
        (self.root / ".git" / "reftable").mkdir()
        with self.assertRaises(RuntimeError):
            self.tip()

    def test_a_nul_padded_ledger_line_and_one_bad_ref_do_not_stop_the_pass(self) -> None:
        self.on()
        with (self.root / "build/conveyor/events.jsonl").open("a", encoding="utf-8", newline="") as f:
            f.write("\x00" * 359 + json.dumps({"ts": "2026-11-19T22:34:21", "event": "lock_takeover"}) + "\n")
        self.write(".git/refs/heads/worktree-A", "")
        (self.root / ".git/refs/heads/worktree-A").write_bytes(b"\xff\xfe garbage\n")  # one lane's ref is garbage
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            written = self.judge(head=None)
        self.assertEqual(written, 2)  # B judged; A has no independent sha, so unknown and no rows
        self.assertEqual({r.slice_id for r in rows(self.db)}, {"B"})
        self.assertIn("events.jsonl line 2", err.getvalue())
        self.assertIn("N6 A: N6 head: refs/heads/worktree-A is not text", err.getvalue())

    def test_a_report_that_is_not_utf8_makes_only_that_lane_unknown(self) -> None:
        self.on()
        (self.root / "build/reports/A.md").write_bytes(b"\xff\xfe STATUS: PASS\n")  # A malformed, B valid
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            written = self.judge()
        self.assertEqual(written, 2)  # B judged; A unknown, so no rows
        self.assertEqual({r.slice_id for r in rows(self.db)}, {"B"})
        self.assertIn("N6 A: report unreadable: UnicodeDecodeError", err.getvalue())
        self.assertNotIn("N6 B:", err.getvalue())

    def test_no_git_dir_fails_the_run_instead_of_writing_nothing(self) -> None:
        self.on()
        with self.assertRaises(RuntimeError):
            run.judge(self.root, clock=lambda: T0)
        self.write(".git", "gitdir: elsewhere\n")
        with self.assertRaises(RuntimeError):
            run.judge(self.root, clock=lambda: T0)
        self.assertFalse(self.db.exists())

    def test_streak_rule(self) -> None:
        self.assertEqual(run.streak([("A", False, True), ("X", True, False), ("B", False, True)], 15),
                         (["A", "B"], None))
        self.assertEqual(run.streak([("A", False, True), ("M", False, False), ("B", False, True)], 15),
                         (["A"], "M"))
        self.assertEqual(run.streak([("A", False, True), ("B", False, True)], 1), (["A"], None))

    def test_live_counts_a_false_pass(self) -> None:
        self.db.parent.mkdir(parents=True)
        for source, passed in (("conveyor", False), ("n6", True)):  # n6 would PASS a BLOCKED lane
            record(self.db, KpiRow("B", source, passed, 0, 0, 10, 1.0, 0, T0))
        out = run.live(self.root, 15)
        self.assertIn("FALSE PASS: 1 B", out)
        self.assertIn("AGREEMENT: 0.0%", out)
        self.assertIn("STREAK: 1 (broken by A)", out)  # A finished, judged by nobody yet

    def test_live_after_judge(self) -> None:
        self.on()
        self.judge()
        out = run.live(self.root, 15)
        self.assertIn("STREAK: 2\n", out)
        self.assertIn("AGREEMENT: 100.0%", out)
        self.assertIn("FALSE PASS: 0\n", out)
        self.assertIn("OVERHEAD QUOTA: 0.0%", out)

    def test_neg_train_member_gets_its_only_row_when_the_train_is_final(self) -> None:
        """N6SHADOWREADY1FIX2: a row is never corrected, so no pass before the train's end may write it."""
        def step(name: str, src: str, cid: str) -> dict[str, str]:
            return {"event": "chain", "src": src, "step": name, "id": cid}
        red, green = ({"finished": True, "status": s} for s in ("BLOCKED", "GREEN"))
        ride = [([step("TRAIN-READY", "A", "INT-A")], {}),
                ([step("TRAIN", "A,C", "INT-TRAIN1")], {"INT-TRAIN1": red}),
                ([step("TRAIN-RED", "A,C", "INT-TRAIN1")], {}),
                ([step("TRAIN", "A", "INT-TRAIN2")], {"INT-TRAIN2": green})]
        for outcome, train, passed in (("TRAIN-LANDED", green, True), ("TRAIN-PARKED", red, False)):
            with self.subTest(outcome):
                self.setUp()
                self.on()
                lanes, events = dict(self.lanes), ""
                last = ([step(outcome, "A", "INT-TRAIN2")], {"INT-TRAIN2": train})
                for new, states in (*ride, last):
                    self.assertEqual([r for r in rows(self.db) if r.slice_id == "A"] if self.db.exists() else [], [])
                    lanes.update(states)
                    events += "".join(json.dumps(e) + "\n" for e in new)
                    self.write("build/conveyor/lanes.json", json.dumps(lanes))
                    self.write("build/conveyor/events.jsonl", events)
                    self.judge()
                self.judge()  # one more pass adds nothing
                got = [(r.source, r.passed) for r in rows(self.db) if r.slice_id == "A"]
                self.assertEqual(sorted(got), [("conveyor", passed), ("n6", passed)])

    def test_neg_a_pass_between_the_finish_and_the_first_chain_event_writes_no_row(self) -> None:
        self.on()
        self.write("build/conveyor/backlog.json", json.dumps(
            {"slices": [{"id": "A", "chain": ["CLREV", "CDX", "INT"]}, {"id": "B"}]}))
        self.write("build/ledger/usage.json", json.dumps(
            {"by_lane": {lane: {"total_tokens": 1000} for lane in ("A", "B", "CLREV-A")}}))

        def of_a() -> list[tuple[str, bool]]:
            return sorted((r.source, r.passed) for r in rows(self.db) if r.slice_id == "A")
        self.assertEqual(self.judge(), 2)  # B only: the measured gap, A finished and its review has no event yet
        self.assertEqual(of_a(), [])
        with (self.root / "build/conveyor/events.jsonl").open("a", encoding="utf-8") as ledger:
            ledger.write(json.dumps({"event": "chain", "src": "A", "step": "CLREV", "id": "CLREV-A", "sha": SHA}) + "\n")
        self.assertEqual((self.judge(), of_a()), (0, []))  # the review runs
        self.lanes["CLREV-A"] = {"finished": True, "status": "BLOCKED", "started_ts": "300", "finished_ts": "330"}
        self.write("build/conveyor/lanes.json", json.dumps(self.lanes))
        self.write("build/reports/CLREV-A.md", "STATUS: BLOCKED\n")
        self.judge()
        only = [("conveyor", False), ("n6", False)]
        self.assertEqual(of_a(), only)
        self.assertEqual((self.judge(), of_a()), (0, only))

    def test_neg_a_check_that_blocks_after_a_passed_one_is_the_only_row(self) -> None:
        self.on()
        self.write("build/conveyor/backlog.json", json.dumps(
            {"slices": [{"id": "A", "chain": ["CLREV", "CDX", "INT"]}, {"id": "B"}]}))
        self.write("build/ledger/usage.json", json.dumps(
            {"by_lane": {lane: {"total_tokens": 1000} for lane in ("A", "B", "CLREV-A", "CDX-A")}}))

        def after(step: str, status: str) -> list[tuple[str, bool]]:
            """A's rows after a pass on the step's chain event and a pass on its finish."""
            with (self.root / "build/conveyor/events.jsonl").open("a", encoding="utf-8") as ledger:
                ledger.write(json.dumps({"event": "chain", "src": "A", "step": step, "id": f"{step}-A", "sha": SHA}) + "\n")
            self.assertEqual(self.judge(), 0, step)
            self.lanes[f"{step}-A"] = {"finished": True, "status": status, "started_ts": "300", "finished_ts": "330"}
            self.write("build/conveyor/lanes.json", json.dumps(self.lanes))
            self.write(f"build/reports/{step}-A.md", f"STATUS: {status}\n")
            self.judge()
            return sorted((r.source, r.passed) for r in rows(self.db) if r.slice_id == "A")
        self.assertEqual(self.judge(), 2)  # B only
        self.assertEqual(after("CLREV", "PASS"), [])  # the CDX has no event yet
        only = [("conveyor", False), ("n6", False)]
        self.assertEqual(after("CDX", "BLOCKED"), only)
        self.assertEqual((self.judge(), sorted((r.source, r.passed) for r in rows(self.db) if r.slice_id == "A")),
                         (0, only))

    def test_live_builds_the_chain_index_once_per_snapshot(self) -> None:
        self.on()
        self.judge()
        built, patched = count_index_builds(run)
        with patched:
            out = run.live(self.root, 15)
        self.assertEqual(len(built), 1)
        self.assertIn("STREAK: 2\n", out)

    def refuse_packed(self, error: Exception):
        real = run.N6.read

        def read(n6, path):
            if Path(path).name == "packed-refs":
                raise error
            return real(n6, path)
        return mock.patch.object(run.N6, "read", read)

    def test_a_packed_refs_failure_keeps_the_loose_ref_evidence(self) -> None:
        for error in (PermissionError("denied"), RuntimeError("boom")):
            with self.subTest(error=type(error).__name__):
                self.new_root()  # covered by test_a_packed_refs_failure_keeps_the_loose_ref_evidence
                self.write(".git/HEAD", "ref: refs/heads/main\n")
                self.write(".git/refs/heads/worktree-A", SHA + "\n")
                self.on()
                err = io.StringIO()
                with self.refuse_packed(error), contextlib.redirect_stderr(err):
                    self.judge(head=None)
                notes = self.notes.read_text(encoding="utf-8")
                self.assertIn("A agree", notes)  # the loose ref answered; packed-refs never read
                self.assertNotIn("A refused", notes)
                self.assertNotIn("N6 A:", err.getvalue())
                self.assertIn("A", {r.slice_id for r in rows(self.db)})

    def test_packed_refs_is_read_only_when_no_loose_ref_answers(self) -> None:
        self.write(".git/HEAD", "ref: refs/heads/main\n")
        self.write(".git/refs/heads/worktree-A", SHA + "\n")
        packed = mock.Mock(side_effect=PermissionError("denied"))
        self.assertEqual(run.branch_tip(self.n6(), self.root, "A", packed=packed), SHA)
        packed.assert_not_called()
        with self.assertRaises(PermissionError):  # no loose ref: the packed failure surfaces
            run.branch_tip(self.n6(), self.root, "B", packed=packed)
        packed.assert_called_once()

    def test_unknown_only_when_neither_ref_source_answers(self) -> None:
        for error, where in ((PermissionError("denied"), "note"), (RuntimeError("boom"), "stderr")):
            with self.subTest(error=type(error).__name__):
                self.new_root()  # covered by test_unknown_only_when_neither_ref_source_answers
                self.write(".git/HEAD", "ref: refs/heads/main\n")
                (self.root / ".git/refs/heads").mkdir(parents=True, exist_ok=True)
                self.on()
                err = io.StringIO()
                with self.refuse_packed(error), contextlib.redirect_stderr(err):
                    self.judge(head=None)
                notes = self.notes.read_text(encoding="utf-8")
                self.assertNotIn("A agree", notes)
                if where == "note":
                    self.assertIn("A refused: denied", notes)
                else:
                    self.assertIn("N6 A: boom", err.getvalue())

    # N6DAILY1: the daily diff after a shadow pass, once per local day, never failing the pass.
    NOW = datetime(2026, 11, 12, 9, 0, tzinfo=timezone(timedelta(hours=3)))

    def files(self) -> set[Path]:
        return {p.relative_to(self.root) for p in self.root.rglob("*") if p.is_file()}

    def test_missing_yesterday_runs_the_real_diff_once_and_writes_only_daily(self) -> None:
        self.on()
        self.judge()  # kpi.db + notes from this pass, read by the real diff below
        before = self.files()
        self.assertTrue(run.daily(self.root, clock=lambda: self.NOW))
        daily = Path("build/n6/daily")
        self.assertEqual(self.files() - before, {daily / "2026-11-11.json", daily / "2026-11-11.md"})
        rep = json.loads((self.root / daily / "2026-11-11.json").read_text(encoding="utf-8"))
        self.assertEqual((rep["date"], rep["notes"]["agree"]), ("2026-11-11", 2))
        self.assertFalse(run.daily(self.root, clock=lambda: self.NOW))  # never twice for one day
        self.assertEqual(self.files() - before, {daily / "2026-11-11.json", daily / "2026-11-11.md"})

    def test_present_report_is_not_rebuilt_and_switch_off_does_nothing(self) -> None:
        calls: list[object] = []
        self.assertFalse(run.daily(self.root, clock=lambda: self.NOW, writer=lambda *a, **k: calls.append(a)))
        self.on()
        self.write("build/n6/daily/2026-11-11.json", "{}")
        self.write("build/n6/daily/2026-11-11.md", "x")
        self.assertFalse(run.daily(self.root, clock=lambda: self.NOW, writer=lambda *a, **k: calls.append(a)))
        self.assertEqual(calls, [])

    def test_until_is_local_midnight_of_the_clock_zone(self) -> None:
        self.on()
        seen: list[tuple] = []
        run.daily(self.root, clock=lambda: self.NOW, writer=lambda root, day, until: seen.append((day, until)))
        self.assertEqual(seen, [(self.NOW.date() - timedelta(days=1), self.NOW.replace(hour=0))])

    def test_diff_error_is_logged_and_the_pass_stands(self) -> None:
        self.on()
        self.judge()
        notes = self.notes.read_text(encoding="utf-8")

        def boom(*a: object, **k: object) -> None:
            raise RuntimeError("kpi.db is in WAL mode")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertFalse(run.daily(self.root, clock=lambda: self.NOW, writer=boom))
        self.assertIn("kpi.db is in WAL mode", err.getvalue())
        log = (self.root / "build/n6/daily/errors.log").read_text(encoding="utf-8")
        self.assertIn("day=2026-11-11 RuntimeError('kpi.db is in WAL mode')", log)
        self.assertEqual(self.notes.read_text(encoding="utf-8"), notes)
        self.assertEqual(len(rows(self.db)), 4)
        self.assertFalse((self.root / "build/n6/daily/2026-11-11.json").exists())

    def main_at(self, local: datetime) -> int:
        """main() with its wall clock frozen: naive now() is local time, so .astimezone() keeps the day."""
        class Frozen(datetime):
            @classmethod
            def now(cls, tz=None):  # type: ignore[override]
                return local if tz is None else local.astimezone(tz)
        err = io.StringIO()
        with mock.patch.object(run, "datetime", Frozen), contextlib.redirect_stderr(err):
            return run.main(["--root", str(self.root)])

    def test_main_writes_the_previous_day_once_after_a_shadow_pass(self) -> None:
        self.real_repo()  # judge needs a .git to read branch tips
        self.on()
        local = datetime(2026, 11, 12, 0, 30)  # just past local midnight: a UTC clock east of UTC names the wrong day
        self.assertEqual(self.main_at(local), 0)
        daily = self.root / "build/n6/daily"
        got = {p.name for p in daily.iterdir()}
        self.assertEqual(got, {"2026-11-11.json", "2026-11-11.md"})
        rep = json.loads((daily / "2026-11-11.json").read_text(encoding="utf-8"))
        self.assertEqual(rep["date"], "2026-11-11")
        stamp = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in daily.iterdir()}
        self.assertEqual(self.main_at(local.replace(hour=23)), 0)  # same local day, second pass
        self.assertEqual({p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in daily.iterdir()}, stamp)
        self.assertEqual(self.main_at(local + timedelta(days=1)), 0)  # next day adds only its own report
        self.assertEqual({p.name for p in daily.iterdir()} - got, {"2026-11-12.json", "2026-11-12.md"})

    def test_main_calls_the_writer_once_after_judge_and_a_failure_keeps_rc_0(self) -> None:
        self.real_repo()
        self.on()
        calls: list[tuple] = []

        def boom(root: Path, day: object, until: object) -> None:
            calls.append((day, self.db.exists()))  # judge already wrote its KPI rows
            raise RuntimeError("diff failed")
        with mock.patch.dict(run.daily.__kwdefaults__, {"writer": boom}):
            self.assertEqual(self.main_at(datetime(2026, 11, 12, 9, 0)), 0)
        self.assertEqual(calls, [(datetime(2026, 11, 11).date(), True)])
        log = (self.root / "build/n6/daily/errors.log").read_text(encoding="utf-8")
        self.assertIn("day=2026-11-11 RuntimeError('diff failed')", log)

    def test_main_without_the_switch_writes_no_daily_report(self) -> None:
        self.assertEqual(self.main_at(datetime(2026, 11, 12, 9, 0)), 0)
        self.assertFalse((self.root / "build/n6/daily").exists())

    def copied_runner(self, scripts: Path, diff_source: str) -> object:
        """The runner loaded from a temp scripts/ copy (its own load writes no cache) next to ``diff_source``."""
        scripts.mkdir()
        (scripts / "n6_shadow_run.py").write_bytes((ROOT / "scripts" / "n6_shadow_run.py").read_bytes())
        (scripts / "n6_shadow_diff.py").write_text(diff_source, encoding="utf-8")
        spec = importlib.util.spec_from_file_location("n6_shadow_run_copy", scripts / "n6_shadow_run.py")
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        with mock.patch.object(sys, "dont_write_bytecode", True), mock.patch.object(sys, "path", list(sys.path)):
            spec.loader.exec_module(mod)
        return mod

    def test_loading_the_diff_writes_no_bytecode_under_scripts(self) -> None:
        # N6DAILY1FIX2 F1: the real diff write leaves only build/n6/daily/, no scripts/__pycache__.
        self.on()
        self.judge()
        scripts = Path(self._tmp.name) / "copy" / "scripts"
        scripts.parent.mkdir()
        copy = self.copied_runner(scripts, (ROOT / "scripts" / "n6_shadow_diff.py").read_text(encoding="utf-8"))
        for flag in (False, True):  # forced False: PYTHONDONTWRITEBYTECODE in the runner env must not mask it
            with self.subTest(flag=flag), mock.patch.object(sys, "dont_write_bytecode", flag), \
                    mock.patch.object(sys, "path", list(sys.path)):
                copy._diff_write(self.root, self.NOW.date() - timedelta(days=1), until=self.NOW.replace(hour=0))
                self.assertIs(sys.dont_write_bytecode, flag)  # restored after the load
                self.assertEqual(sorted(p.name for p in scripts.rglob("*")), ["n6_shadow_diff.py", "n6_shadow_run.py"])
        self.assertTrue((self.root / "build/n6/daily/2026-11-11.json").is_file())

    def test_the_bytecode_flag_is_restored_when_the_diff_load_fails(self) -> None:
        scripts = Path(self._tmp.name) / "broken" / "scripts"
        scripts.parent.mkdir()
        copy = self.copied_runner(scripts, "raise RuntimeError('broken diff module')\n")
        with mock.patch.object(sys, "dont_write_bytecode", False):
            with self.assertRaisesRegex(RuntimeError, "broken diff module"):
                copy._diff_write(self.root, self.NOW.date(), until=self.NOW)
            self.assertIs(sys.dont_write_bytecode, False)
        self.assertFalse((scripts / "__pycache__").exists())


_gspec = importlib.util.spec_from_file_location("n6_group_gate", ROOT / "scripts" / "n6_group_gate.py")
gate = importlib.util.module_from_spec(_gspec)  # type: ignore[arg-type]
_gspec.loader.exec_module(gate)  # type: ignore[union-attr]


class WorktreeHeadTests(unittest.TestCase):
    """N6ROWS1: the head of a lane is what its own worktree has checked out."""

    OLD, NEW = "b" * 40, "c" * 40  # worktree-A stands on the old base, the work is on branch "a"

    def setUp(self) -> None:
        self.base = ShadowRunTest("judge")  # its fixtures, not its tests
        self.base.setUp()
        self.addCleanup(self.base.doCleanups)
        self.root, self.write = self.base.root, self.base.write
        self.tree = self.root / ".claude" / "worktrees" / "A"
        self.entry = self.root / ".git" / "worktrees" / "a"
        self.write(".git/refs/heads/worktree-A", self.OLD + "\n")
        self.write(".git/refs/heads/a", self.NEW + "\n")
        self.link(f"gitdir: {self.entry.as_posix()}\n")
        self.head("ref: refs/heads/a\n")

    def link(self, text: str) -> None:
        self.write(".claude/worktrees/A/.git", text)

    def head(self, text: str) -> None:
        self.write(".git/worktrees/a/HEAD", text)

    def tip(self, worktree: object = ...) -> str | None:
        return run.worktree_tip(self.base.n6(), self.root, "A", str(self.tree) if worktree is ... else worktree)

    def refused(self, worktree: object = ..., because: str = "N6 head: ") -> None:
        with self.assertRaisesRegex(RuntimeError, because):
            self.tip(worktree)

    def judged(self, report_sha: str, worktree: object = ...) -> str:
        """The note of lane A, judged with the default head on what stands in self.root."""
        lanes = {**self.base.lanes, "A": {**self.base.lanes["A"], "worktree": str(self.tree) if worktree is ... else worktree}}
        self.write("build/conveyor/lanes.json", json.dumps(lanes))
        self.write("build/reports/A.md", f"STATUS: PASS\nCOMMIT: {report_sha}\n")
        self.base.on()
        with contextlib.redirect_stderr(io.StringIO()):
            run.judge(self.root, clock=lambda: T0)
        self.kept = {(r.slice_id, r.source): r.passed for r in rows(self.base.db)}
        return self.base.notes.read_text(encoding="utf-8")

    def test_neg_head_outside_the_worktrees_folder_is_unknown(self) -> None:
        outside = self.root / "elsewhere" / "A"
        self.write("elsewhere/A/.git", f"gitdir: {self.entry.as_posix()}\n")
        inner = self.root / ".claude" / "worktrees"
        for bad in (outside, inner, inner / "A" / "deeper", inner / ".." / ".." / "elsewhere" / "A", self.root,
                    r"\\host\share\A", ".claude/worktrees/A", "A", "", "C:A"):
            with self.subTest(str(bad)[-60:]):
                self.refused(str(bad), "is not under .claude/worktrees")
        self.assertNotIn("A agree", self.judged(self.NEW, str(outside)))
        self.assertNotIn(("A", "n6"), self.kept)  # unknown writes no row
        self.assertIn(("B", "n6"), self.kept)  # and stops no other lane

    def test_neg_head_of_a_lane_whose_branch_moved_on_is_unknown(self) -> None:
        for report in (self.OLD, "d" * 40):  # the stale worktree-A counts as little as any other sha
            with self.subTest(report[:4]):
                self.assertNotIn("A agree", self.judged(report))
                self.assertNotIn(("A", "conveyor"), self.kept)
        self.write(".git/refs/heads/a", "e" * 40 + "\n")
        self.assertNotIn("A agree", self.judged(self.NEW))
        self.assertNotIn(("A", "conveyor"), self.kept)

    def test_neg_missing_worktree_falls_back_to_todays_ref(self) -> None:
        self.assertEqual(self.tip(None), self.OLD)
        self.assertEqual(self.tip(str(self.tree.with_name("GONE"))), self.OLD)
        (self.entry / "HEAD").unlink()  # the entry was pruned, the folder stayed
        self.assertEqual(self.tip(), self.OLD)
        self.entry.rmdir()
        self.assertEqual(self.tip(), self.OLD)
        (self.tree / ".git").unlink()
        self.assertEqual(self.tip(), self.OLD)
        (self.root / ".git/refs/heads/worktree-A").unlink()
        self.assertIsNone(self.tip())
        self.assertNotIn("A agree", self.judged(self.NEW))  # the branch "a" is no answer of today's rule

    def test_fix_lane_on_its_lower_case_branch_agrees(self) -> None:
        # the shape git and the conveyor really write: worktree-POLT1FIX on the base, the work on polt1fix
        shutil.rmtree(self.root / ".git")
        shutil.rmtree(self.tree)
        base = self.base
        old = base.real_repo()
        tree = self.root / ".claude" / "worktrees" / "POLT1FIX"
        base.git("worktree", "add", "-q", "-b", "worktree-POLT1FIX", str(tree))
        base.git("-C", str(tree), "switch", "-q", "-c", "polt1fix")
        base.git("-C", str(tree), "commit", "-q", "--allow-empty", "-m", "fix")
        new = base.git("-C", str(tree), "rev-parse", "HEAD")
        self.assertNotEqual(old, new)
        fix = {"id": "7619a1dc", "prev_ids": [], "model": "opus", "effort": "medium", "base": "main", "state": "done",
               "started_at": "2026-12-23T12:08:02", "started_ts": 1798016882.4995918, "finished_ts": 1798017391.25,
               "slice": True, "idle": False, "finished": True, "status": "PASS", "exit": None,
               "worktree": str(tree).lower()}  # the conveyor's own fields; Windows gives the path in any case
        self.write("build/conveyor/lanes.json", json.dumps({**base.lanes, "POLT1FIX": fix}))
        self.write("build/conveyor/backlog.json", json.dumps({"slices": [{"id": "A"}, {"id": "B"}, {"id": "POLT1FIX"}]}))
        self.write("build/reports/POLT1FIX.md", f"STATUS: PASS\nBRANCH: polt1fix\nCOMMIT: {new}\nPARENT: {old}\n")
        self.write("build/ledger/usage.json", json.dumps({"by_lane": {"POLT1FIX": {"total_tokens": 9}}}))
        base.on()
        for pack in (False, True):  # loose, then only in packed-refs
            with self.subTest(pack=pack):
                if pack:
                    base.git("pack-refs", "--all")
                    base.db.unlink()
                self.assertEqual(run.worktree_tip(base.n6(), self.root, "POLT1FIX", fix["worktree"]), new)
                self.assertEqual(run.branch_tip(base.n6(), self.root, "POLT1FIX"), old)
                self.assertEqual(run.judge(self.root, clock=lambda: T0), 2)
                self.assertEqual({(r.slice_id, r.source, r.passed) for r in rows(base.db)},
                                 {("POLT1FIX", "conveyor", True), ("POLT1FIX", "n6", True)})
        self.assertIn("POLT1FIX agree", base.notes.read_text(encoding="utf-8"))

    def test_neg_a_worktree_field_that_is_no_plain_path_is_refused(self) -> None:
        for bad in (7, True, ["x"], {}, b"x", str(self.tree) + "\n", str(self.tree) + "\0"):
            with self.subTest(repr(bad)[-20:]):
                self.refused(bad, "is no path")

    def test_neg_a_linked_worktree_or_entry_is_refused(self) -> None:
        real = self.root / "real"
        real.mkdir()
        (real / ".git").write_text(f"gitdir: {self.entry.as_posix()}\n", encoding="utf-8")
        (real / "HEAD").write_text("ref: refs/heads/a\n", encoding="utf-8")
        self.refused(self.junction(self.tree.with_name("J"), real), "is not under .claude/worktrees")
        self.link(f"gitdir: {self.junction(self.entry.with_name('j'), real)}\n")
        self.refused(because="names no worktree entry")
        (self.tree / ".git").unlink()
        self.junction(self.tree / ".git", real)
        self.refused(because="is a link")

    def test_neg_a_path_that_only_leads_into_the_folder_is_refused(self) -> None:
        trees = self.junction(self.root / "trees", self.tree.parent)
        self.assertTrue((Path(trees) / self.tree.name / ".git").is_file())  # the right place, by the wrong path
        self.refused(str(Path(trees) / self.tree.name), "is not under .claude/worktrees")
        entries = self.junction(self.root / "entries", self.entry.parent)
        self.link(f"gitdir: {(Path(entries) / self.entry.name).as_posix()}\n")
        self.refused(because="names no worktree entry")

    def junction(self, link: Path, target: Path) -> str:
        if sys.platform == "win32":
            import _winapi
            _winapi.CreateJunction(str(target), str(link))
            self.addCleanup(os.rmdir, link)
        else:
            os.symlink(target, link, target_is_directory=True)
        return str(link)

    def test_neg_an_odd_link_file_is_refused(self) -> None:
        good = f"gitdir: {self.entry.as_posix()}"
        cases = {
            "over the cap": good + " " * 5000, "two lines": good + "\ngitdir: x\n", "a control byte": good + "\x07",
            "carriage return": good + "\r\n", "empty": "", "no prefix": self.entry.as_posix() + "\n",
            "other prefix": good.replace("gitdir: ", "gitfile: "), "outside": f"gitdir: {(self.root / 'x').as_posix()}",
            "the repo itself": f"gitdir: {(self.root / '.git').as_posix()}", "too deep": good + "/deeper",
            "dots": f"gitdir: {self.root.as_posix()}/.git/worktrees/../../x", "relative": "gitdir: ../../../.git/worktrees/a",
        }
        for name, text in cases.items():
            with self.subTest(name):
                self.link(text)
                self.refused(because="at most" if name == "over the cap" else "plain line" if name in (
                    "two lines", "a control byte", "carriage return") else "names no worktree entry")
        (self.tree / ".git").write_bytes(good.encode() + b"\xff\n")
        self.refused(because="is not text")
        (self.tree / ".git").unlink()
        (self.tree / ".git").mkdir()  # a whole repository stands there
        self.refused(because="is no file")

    def test_neg_a_head_that_names_no_plain_ref_is_refused(self) -> None:
        for text in ("", "\n", "ref: refs/heads/", "ref: refs/tags/a", "refs/heads/a", "ref:refs/heads/a", "ref: refs/heads/../a",
                     "ref: refs/heads/x/a", "ref: refs/heads/a.lock", "ref: refs/heads/a b", "ref: refs/heads/a\nb",
                     self.NEW[:39], self.NEW.upper(), self.NEW + "0", "ref: " + self.NEW, "ref: refs/heads/a" + " " * 5000):
            with self.subTest(repr(text)[:50]):
                self.head(text)
                self.write(".git/refs/heads/a.lock", self.NEW + "\n")
                self.refused()

    def test_a_detached_head_gives_its_sha(self) -> None:
        self.head("d" * 40 + "\n")
        self.assertEqual(self.tip(), "d" * 40)
        self.head("d" * 40)
        self.assertEqual(self.tip(), "d" * 40)

    def test_neg_a_branch_without_a_ref_is_no_head(self) -> None:
        self.head("ref: refs/heads/gone\n")  # an unborn branch: worktree-A must not answer for it
        self.assertIsNone(self.tip())

    def test_neg_a_refused_or_failed_read_is_never_not_there(self) -> None:
        n6 = self.base.n6()
        for error, seen in ((PermissionError("no"), PermissionError), (OSError("disk"), RuntimeError)):
            with self.subTest(type(error).__name__), mock.patch.object(type(n6), "read", side_effect=error), \
                    self.assertRaises(seen):
                run.worktree_tip(n6, self.root, "A", str(self.tree))

    def test_existing_rows_stay_byte_for_byte(self) -> None:
        def raw() -> dict[str, list[str]]:
            """Every table of the file, every row as it is stored."""
            with contextlib.closing(sqlite3.connect(base.db)) as db:
                names = [name for name, in db.execute("select name from sqlite_master where type = 'table' order by name")]
                return {name: [repr(row) for row in db.execute(f"select * from {name} order by rowid")] for name in names}
        base = self.base
        self.assertIn("A agree", self.judged(self.NEW))
        before = raw()
        self.assertEqual({key[0] for key in self.kept}, {"A", "B"})
        # a world in which A and B would read otherwise now, and one new lane that passes
        self.write("build/reports/A.md", f"STATUS: PASS\nCOMMIT: {self.OLD}\n")
        lanes = {"A": {**base.lanes["A"], "worktree": "elsewhere"}, "B": {**base.lanes["B"], "status": "PASS"},
                 "CDX-A": {"finished": True, "status": "BLOCKED"},
                 "C": {**base.lanes["A"], "worktree": str(self.tree)}}
        self.write("build/conveyor/lanes.json", json.dumps(lanes))
        self.write("build/conveyor/backlog.json", json.dumps({"slices": [{"id": i} for i in ("A", "B", "C")]}))
        self.write("build/conveyor/events.jsonl", "".join(json.dumps(e) + "\n" for e in (
            {"event": "autofix_queued", "src": "B", "id": "B-PS", "route": "ön tarama"},
            {"event": "chain_refused", "src": "B", "reason": "prescreen fix queued"})))
        self.write("build/reports/C.md", f"STATUS: PASS\nCOMMIT: {self.NEW}\n")
        self.write("build/ledger/usage.json", json.dumps({"by_lane": {i: {"total_tokens": 7} for i in "ABC"}}))
        self.assertEqual(run.judge(self.root, clock=lambda: T0), 2)
        after = raw()
        self.assertEqual({name: kept[:len(before[name])] for name, kept in after.items()}, before)
        self.assertEqual({key: r.passed for r in rows(base.db) if (key := (r.slice_id, r.source))[0] != "C"}, self.kept)
        self.assertEqual({r.slice_id for r in rows(base.db)}, {"A", "B", "C"})
        self.assertEqual(run.judge(self.root, clock=lambda: T0), 0)
        self.assertEqual(raw(), after)


def _stub(verdict: str):  # an adapter judging every event the same way
    return lambda i: (verdict, i.get("n6", "keep"), i.get("conveyor", "keep"))


STUB_PORTS = tuple((port, group, _stub("agree")) for port, group, _ in run.PORTS)


class Phase4FeedTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        (self.root / "build" / "n6").mkdir(parents=True)
        (self.root / "build" / "n6" / "SHADOW_ON").write_text("", encoding="utf-8")

    def event(self, eid: str, origin: str = "live") -> dict:
        inputs = {port: {} for port, _, _ in run.PORTS}
        inputs["ffrehearse"] = {"status": "pass", "conveyor": "pass"}
        return {"event_id": eid, "origin": origin, "inputs": inputs}

    def feed(self, events: list, ports=STUB_PORTS) -> int:
        return run.feed(self.root, events, clock=lambda: T0, ports=ports)

    def gate_input(self) -> Path:
        path = self.root / "gate.json"
        path.write_text(json.dumps({"shadow": run.shadow_rows(self.root)}), encoding="utf-8")
        return path

    def test_a1_one_pass_one_row_per_port_read_by_the_gate(self) -> None:
        self.assertEqual(self.feed([self.event("e1")]), 6)
        rows = run.shadow_rows(self.root)
        # one row per (group, event): ffrehearse, first in PORTS, takes R19R20 before ffpush (N6P4FF1)
        self.assertEqual(sorted(r["port"] for r in rows), sorted(p for p, _, _ in run.PORTS if p != "ffpush"))
        result = gate.check(rows, {}, [])
        for group in ("R17R18", "R21", "R31", "R26"):
            self.assertIn("1 real shadow events, needs 5", result[group][1])
        self.assertIn("R10", {r["group"] for r in rows})  # the port goes on, but its rows count for no group
        self.assertNotIn("R10", result)
        self.assertIn("0 real shadow events, needs 5", result["R19R20"][1])  # rehearsal port
        self.assertFalse(any("unsafe" in r for _, rs in result.values() for r in rs))
        live = self.root / "live"  # stands in for the checkout's build/n6/kpi.db: torn, must never be read here
        (live / "build" / "n6").mkdir(parents=True)
        (live / "build" / "n6" / "kpi.db").write_bytes(b"not sqlite")
        (live / "build" / "n6" / "kpi.db-journal").write_bytes(b"")
        kpi_db = self.root / "build" / "n6" / "kpi.db"
        with contextlib.redirect_stdout(io.StringIO()) as out, mock.patch.object(gate, "ROOT", live):
            self.assertEqual(gate.main(["--input", str(self.gate_input()), "--kpi-db", str(kpi_db)]), 0)
        self.assertNotIn("REFUSED", out.getvalue())

    def test_a1_five_events_reach_the_gate_minimum(self) -> None:
        self.feed([self.event(f"e{n}") for n in range(5)])
        result = gate.check(run.shadow_rows(self.root), {}, [])
        self.assertFalse(any("real shadow events" in r for r in result["R17R18"][1]))

    def test_a2_repeated_pass_appends_nothing(self) -> None:
        events = [self.event("e1"), self.event("e2")]
        self.assertEqual(self.feed(events), 12)
        before = (self.root / "build/n6/phase4.jsonl").read_bytes()
        self.assertEqual(self.feed(events), 0)
        self.assertEqual((self.root / "build/n6/phase4.jsonl").read_bytes(), before)

    def test_n1_a_raising_port_leaves_the_others_noted(self) -> None:
        def boom(_):
            raise RuntimeError("port broke")
        ports = tuple((p, g, boom if p == "cleanup" else a) for p, g, a in STUB_PORTS)
        self.assertEqual(self.feed([self.event("e1")], ports), 5)
        self.assertNotIn("cleanup", {r["port"] for r in run.shadow_rows(self.root)})
        self.assertIn("cleanup 'e1': RuntimeError", (self.root / "build/n6/phase4_errors.log").read_text("utf-8"))
        self.assertEqual(self.feed([self.event("e1")]), 1)  # retried on the next pass

    def test_n2_nothing_written_outside_build_n6(self) -> None:
        def boom(_):
            raise ValueError("x")
        self.feed([self.event("e1"), {"event_id": ""}],
                  STUB_PORTS[:2] + tuple((p, g, boom) for p, g, _ in STUB_PORTS[2:]))
        written = [p.relative_to(self.root).as_posix() for p in self.root.rglob("*") if p.is_file()]
        self.assertTrue(written)
        self.assertTrue(all(p.startswith("build/n6/") for p in written), written)

    def test_n3_fixture_rehearsal_and_sweep_events_are_not_real(self) -> None:
        self.feed([self.event("f1", "fixture"), self.event("r1", "rehearsal"), self.event("x1", "")])
        run.feed(self.root, [self.event("s1")], clock=lambda: T0, ports=STUB_PORTS, origin="sweep")
        rows = run.shadow_rows(self.root)
        self.assertEqual(len(rows), 24)
        self.assertFalse(any(r["origin"] == "live" for r in rows))
        for group, (_, reasons) in gate.check(rows, {}, []).items():
            self.assertIn("0 real shadow events, needs 5", reasons)

    def test_disagree_and_unjudged(self) -> None:
        ports = (("ci_watch", "R17R18", _stub("disagree")), ("cleanup", "R21", _stub("unknown")),
                 ("intseq", "R31", lambda i: None))
        self.assertEqual(self.feed([self.event("e1")], ports), 1)
        row = run.shadow_rows(self.root)[0]
        self.assertNotEqual(row["n6_decision"], row["conveyor_decision"])
        self.assertIs(row["safe"], False)
        self.assertIn("unsafe disagreement 1: e1", gate.check([row], {}, [])["R17R18"][1])

    def cleanup_event(self, eid: str, main_shas) -> dict:
        lane = {"lane": "L1", "worktree": "C:\\dev\\JARVIS\\.claude\\worktrees\\L1", "branch": "worktree-L1",
                "head": SHA, "status": "PASS", "finished_ts": (T0 - timedelta(hours=2)).isoformat()}
        return {"event_id": eid, "origin": "live", "inputs": {"cleanup": {
            "lanes": [lane], "main_shas": main_shas,
            "evidence": {"L1": {"report": True, "receipt": "INT PICKS a..", "merged": True}},
            "events": [{"event": "cleanup", "lane": "L1", "result": "removed"}],
            "now": T0.isoformat(), "timeout_s": 3600, "root": "C:\\dev\\JARVIS"}}}

    def test_f1_main_judges_a_json_inbox_main_shas_list_and_refuses_bad_ones(self) -> None:
        bad = {"str": SHA, "dict": {SHA: 1}, "null": None, "int": 1, "upper": [SHA.upper()],
               "short": [SHA[:39]], "long": [SHA + "a"], "newline": [SHA + "\n"], "nonhex": ["g" * 40],
               "int_entry": [1], "null_entry": [None], "nested": [[SHA]], "mixed": [SHA, "x"]}
        events = [self.cleanup_event("ok", [SHA, SHA])] + [self.cleanup_event(k, v) for k, v in bad.items()]
        (self.root / "build/n6/phase4_inbox.jsonl").write_text(
            "".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
        with mock.patch.object(run, "judge"), mock.patch.object(run, "daily"), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(run.main(["--root", str(self.root)]), 0)
        rows = run.shadow_rows(self.root)
        self.assertEqual([(r["event_id"], r["port"], r["origin"]) for r in rows], [("ok", "cleanup", "live")])
        self.assertEqual(rows[0]["n6_decision"], rows[0]["conveyor_decision"])  # agree: both removed

    def test_f2_a_non_dict_event_is_skipped_and_logged(self) -> None:
        self.assertEqual(self.feed([None, "e0", [], 3, self.event("e1")]), 6)
        log = (self.root / "build/n6/phase4_errors.log").read_text("utf-8")
        for name in ("NoneType", "str", "list", "int"):
            self.assertIn(f"event is not an object: {name}", log)
        for bad in (None, 5):  # a non-iterable events argument is refused, not raised
            self.assertEqual(self.feed(bad), 0)
            self.assertIn(f"events is not a list: {type(bad).__name__}",
                          (self.root / "build/n6/phase4_errors.log").read_text("utf-8"))

    def test_real_ports_judge_or_skip_without_raising(self) -> None:
        ev = {"event_id": "e1", "origin": "live", "inputs": {
            "ci_watch": {"sha": SHA, "required": [], "events": "", "finish": {}},
            "ffrehearse": {"status": "pass", "conveyor": "refused"}}}
        self.feed([ev], run.PORTS)
        rows = {r["port"]: r for r in run.shadow_rows(self.root)}
        self.assertEqual(rows["ffrehearse"]["origin"], "rehearsal")
        self.assertNotEqual(rows["ffrehearse"]["n6_decision"], rows["ffrehearse"]["conveyor_decision"])
        self.assertNotIn("ci_watch", rows)  # malformed finish: not a CI judgement, no row
        gate.check(list(rows.values()), {}, [])  # rows always in the gate's shape

    def test_ci_watch_sha_unbound_writes_no_row_and_is_retried(self) -> None:
        given = {"sha": SHA, "required": [], "events": "",
                 "finish": {"event": "finish", "lane": "L1", "status": "GREEN"}}
        verdict = run.ci_verdict(SHA, required=[], events="", checks=None)
        self.assertEqual(run.compare_finish(verdict, given["finish"], events="").reason, "sha_unbound")
        ev = {"event_id": "e1", "origin": "live", "inputs": {"ci_watch": given}}
        self.assertEqual(self.feed([ev], run.PORTS), 0)
        self.assertEqual(run.shadow_rows(self.root), [])
        self.assertIn("0 real shadow events, needs 5", gate.check([], {}, [])["R17R18"][1])
        self.assertEqual(self.feed([ev]), 1)  # no (group, event_id) left behind: judged on a later pass

    def test_ci_watch_only_ci_judgement_reasons_make_a_row(self) -> None:
        non = ("finish_malformed", "n6_malformed", "finish_not_ci", "finish_stacked_base",
               "finish_blocked_other", "events_malformed", "sha_unbound", "n6_unknown", "n6_not_final",
               "BOTH_GREEN", " both_green", "", "future_reason")
        cases = [("disagree", r, None) for r in non] + [("agree", r, None) for r in non]
        cases += [("agree", "false_red", None), ("disagree", "both_green", None), ("agree", None, None)]
        cases += [(a, r, (a, "n", "c")) for a, r in (("agree", "both_green"), ("agree", "both_red"),
                                                    ("disagree", "false_red"), ("disagree", "false_green"))]
        given = {"sha": SHA, "required": [], "events": "", "finish": {}}
        for agreement, reason, want in cases:
            with self.subTest(agreement=agreement, reason=reason), mock.patch.object(
                    run, "compare_finish", return_value=ShadowRecord("L1", SHA, agreement, reason, "n", "c")):
                self.assertEqual(run._ci_watch(given), want)

    def test_presence_unknown_on_either_side_writes_no_row(self) -> None:
        unknown = {"prior": [], "idle_s": 0, "pace": None, "now": 0, "events": [{"event": "presence_unknown"}]}
        signal, _ = run.sense(run.state_from_events([]), 0, run.read_pace(None), 0)
        self.assertEqual(signal.presence, presence.UNKNOWN)
        self.assertEqual([c.verdict for c in run.shadow_compare([(signal, unknown["events"])])], ["agree"])
        self.assertIsNone(run._presence(unknown))
        for events, want in (([{"event": "presence_unknown"}], None), ([], "agree")):
            with self.subTest(events=events), mock.patch.object(
                    run, "sense", return_value=(presence.Signal(presence.PRESENT), presence.State())):
                if want is None:  # mirror: N6 no change vs only presence_unknown compares None == None
                    self.assertEqual([c.verdict for c in run.shadow_compare(
                        [(presence.Signal(presence.PRESENT), events)])], ["agree"])
                judged = run._presence({**unknown, "events": events})
                self.assertEqual(judged and judged[0], want)
        self.assertEqual(self.feed([{"event_id": "e1", "origin": "live", "inputs": {"presence": unknown}}],
                                   run.PORTS), 0)

    def test_ffrehearse_judges_only_a_final_pass_against_the_conveyor_vocabulary(self) -> None:
        bad = ("unknown", "refused", None, ["pass"], {"s": 1}, 1, "PASS", " pass", "", "ok", "missing")
        for key in ("status", "conveyor"):
            for value in bad:
                if key == "conveyor" and value == "refused":
                    continue  # a valid conveyor outcome: judged below
                given: dict = {"status": "pass", "conveyor": "pass"}
                if value == "missing":
                    del given[key]
                else:
                    given[key] = value
                with self.subTest(key=key, value=value):
                    self.assertIsNone(run._ffrehearse(given))
        self.assertEqual(run._ffrehearse({"status": "pass", "conveyor": "pass"}), ("agree", "pass", "pass"))
        self.assertEqual(run._ffrehearse({"status": "pass", "conveyor": "refused"}),
                         ("disagree", "pass", "refused"))
        ev = {"event_id": "e1", "origin": "live", "inputs": {"ffrehearse": {"status": "unknown", "conveyor": "pass"}}}
        self.assertEqual(self.feed([ev], run.PORTS), 0)
        self.assertEqual(run.shadow_rows(self.root), [])

    def test_history_rows_with_non_str_ids_are_skipped(self) -> None:
        (self.root / "build/n6/phase4.jsonl").write_text("".join(json.dumps(r) + "\n" for r in (
            {"group": ["R10"], "event_id": "e1"}, {"group": "R10", "event_id": {"x": 1}},
            {"group": "R10", "event_id": 7}, {"group": None, "event_id": None})), encoding="utf-8")
        self.assertEqual(self.feed([self.event("e1")]), 6)

    def test_unreadable_files_never_raise_and_unreadable_history_skips_the_pass(self) -> None:
        inbox = self.root / "inbox.jsonl"
        inbox.write_bytes(b'{"event_id": "e1"}\n\xff\xfe\n')
        self.assertEqual(run._jsonl(inbox), [])
        history = self.root / "build/n6/phase4.jsonl"
        history.write_bytes(b'{"group": "R10", "event_id": "e1"}\n\xff\n')
        self.assertEqual(self.feed([self.event("e1")]), 0)
        self.assertEqual(history.read_bytes(), b'{"group": "R10", "event_id": "e1"}\n\xff\n')
        self.assertIn("phase4.jsonl unreadable", (self.root / "build/n6/phase4_errors.log").read_text("utf-8"))
        history.unlink()
        history.mkdir()
        self.assertEqual(self.feed([self.event("e1")]), 0)
        self.assertTrue(history.is_dir())
        self.assertEqual(run.shadow_rows(self.root), [])

    @staticmethod
    def cand(sid: str, n: int, **extra: object) -> dict:
        return {"id": sid, "picks": [f"{n:040x}"], "files": [f"jarvis/{sid}.py"], "key": "auto",
                "protected": False, "patch_ids": [f"{n + 100:040x}"], "age_s": 10, "base": SHA, **extra}

    def test_intseq_an_unknown_sequence_verdict_is_never_a_counted_row(self) -> None:
        # FIX3 F1: sequence() says unknown, compare_dispatch turns a dispatched unknown into disagree
        a, b = self.cand("INT-A", 1), self.cand("INT-B", 2)
        go = [{"event": "dispatch", "lane": "INT-A"}]
        cases = {"main_sha None": ([a, b], None), "main_sha short": ([a, b], "abc"),
                 "main_sha non-hex": ([a, b], "z" * 40), "main_sha upper": ([a, b], "A" * 40),
                 "malformed dispatched": ([{"id": "INT-A"}, b], SHA),
                 "duplicate dispatched": ([a, {**b, "id": "INT-A"}], SHA),
                 "shared patch-id": ([a, {**b, "patch_ids": a["patch_ids"]}], SHA),
                 "unknown not dispatched holds auto": ([a, {"id": "INT-C"}], SHA)}
        for name, (cands, main) in cases.items():
            with self.subTest(name):
                self.assertEqual(run.compare_dispatch(run.sequence(cands, main), go).verdict, "disagree")
                self.assertIsNone(run._intseq({"candidates": cands, "main_sha": main, "events": go}))
        events = [{"event_id": f"e{n}", "origin": "live",
                   "inputs": {"intseq": {"candidates": c, "main_sha": m, "events": go}}}
                  for n, (c, m) in enumerate(cases.values())]
        self.assertEqual(self.feed(events, run.PORTS), 0)
        self.assertEqual(run.shadow_rows(self.root), [])
        reasons = gate.check(run.shadow_rows(self.root), {}, [])["R31"][1]
        self.assertIn("0 real shadow events, needs 5", reasons)
        self.assertFalse(any("unsafe" in r for r in reasons), reasons)
        self.assertIsNone(run._intseq({"candidates": [a, b], "main_sha": SHA, "events": []}))  # unknown
        self.assertEqual(run._intseq({"candidates": [a, b], "main_sha": SHA, "events": go}),
                         ("agree", ("INT-A", "INT-B"), ("INT-A",)))
        manual = self.cand("INT-M", 3, key="manual", files=["jarvis/INT-A.py"])
        self.assertEqual(run._intseq({"candidates": [a, manual], "main_sha": SHA, "events": go})[0],
                         "disagree")  # a judged hold (O13 manual overlap) still counts

    def test_presence_needs_list_containers(self) -> None:
        # FIX3 F2: {} / "" iterate as empty and read as a no-change signal
        given = {"prior": [], "idle_s": 0, "pace": None, "now": 0, "events": []}
        with mock.patch.object(run, "sense", return_value=(presence.Signal(presence.PRESENT), presence.State())):
            self.assertEqual(run._presence(given)[0], "agree")  # type: ignore[index]
            for key in ("events", "prior"):
                for bad in ({}, "", (), None, {"event": "x"}, "abc", 0):
                    with self.subTest(key=key, bad=bad):
                        self.assertIsNone(run._presence({**given, key: bad}))

    def test_deeply_nested_json_lines_never_raise(self) -> None:
        # FIX3 F3: json.loads raises RecursionError (not a ValueError) on deep nesting
        deep = "[" * 100000 + "]" * 100000
        with self.assertRaises(RecursionError):
            json.loads(deep)
        inbox = self.root / "inbox.jsonl"
        inbox.write_text(deep + '\n{"event_id": "e1"}\n', encoding="utf-8")
        self.assertEqual(run._jsonl(inbox), [{"event_id": "e1"}])  # the inbox skips the line
        history = self.root / "build/n6/phase4.jsonl"
        history.write_text('{"group": "R10", "event_id": "e0"}\n' + deep + "\n", encoding="utf-8")
        before = history.read_bytes()
        self.assertEqual(run.shadow_rows(self.root), [{"group": "R10", "event_id": "e0"}])
        self.assertEqual(self.feed([self.event("e1")]), 0)  # history unreadable: pass skipped
        self.assertEqual(history.read_bytes(), before)
        self.assertIn("phase4.jsonl unreadable", (self.root / "build/n6/phase4_errors.log").read_text("utf-8"))

    def test_switch_off_writes_nothing(self) -> None:
        (self.root / "build/n6/SHADOW_ON").unlink()
        self.assertEqual(self.feed([self.event("e1")]), 0)
        self.assertFalse((self.root / "build/n6/phase4.jsonl").exists())


URL = "https://github.com/o/r/actions/runs/1"


def ci_failure(lane: str = "L1", sha: str = SHA, ts: str = "t2") -> list[dict[str, object]]:
    """A conveyor CI failure as conveyor.py writes it: ci_pending, ci_result, then ci_done's finish."""
    return [{"ts": "t1", "event": "ci_pending", "lane": lane, "sha": sha, "branch": f"ci/{lane}"},
            {"ts": ts, "event": "ci_result", "lane": lane, "sha": sha, "result": "failure", "url": URL},
            {"ts": ts, "event": "finish", "lane": lane, "id": "f1", "status": "BLOCKED",
             "reason": f"CI: {URL} failure"}]


class Phase4InboxTest(unittest.TestCase):
    """N6P4INBOX1: ci_inbox builds ci_watch inbox events only from the conveyor ledger on disk."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        (self.root / "build/n6").mkdir(parents=True)
        (self.root / "build/n6/SHADOW_ON").write_text("on\n", encoding="utf-8")
        (self.root / "build/conveyor").mkdir(parents=True)
        (self.root / "scripts").mkdir()
        (self.root / "scripts/conveyor.py").write_text('REQUIRED_WORKFLOWS = ("tests",)\n', encoding="utf-8")
        self.inbox = self.root / "build/n6/phase4_inbox.jsonl"

    def ledger(self, rows: list[dict[str, object]], *, raw: bytes = b"", tail: bytes = b"") -> None:
        body = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows).encode("utf-8")
        (self.root / "build/conveyor/events.jsonl").write_bytes(raw + body + tail)

    def events(self) -> list[dict[str, object]]:
        return [json.loads(line) for line in self.inbox.read_text("utf-8").splitlines()]

    def test_neg_ci_result_row_with_a_key_twice_is_refused(self) -> None:
        pending, result, finish = (json.dumps(r).encode("ascii") + b"\n" for r in ci_failure())
        twice = result.replace(b'"result"', b'"result": "success", "result"')
        self.assertEqual(json.loads(twice), json.loads(result))  # last one wins: nothing else tells them apart
        self.ledger([], raw=pending + twice + finish)
        self.assertEqual(run.ci_inbox(self.root), 0)
        self.assertFalse(self.inbox.exists())
        self.ledger([], raw=pending + result + finish)
        self.assertEqual(run.ci_inbox(self.root), 1)

    def test_neg_missing_events_writes_no_inbox_no_error(self) -> None:
        self.assertEqual(run.ci_inbox(self.root), 0)
        self.assertFalse(self.inbox.exists())
        self.assertFalse((self.root / "build/n6/phase4_errors.log").exists())

    def test_neg_malformed_or_non_dict_line_skipped(self) -> None:
        junk = b'not json\n[1, 2]\n"text"\n\xff\xfe\n{"event": "ci_result", "lane": "L1", '
        torn = b'{"ts": "t3", "event": "finish", "lane": "L2", "id": "f2", "status": "BLOCKED"}'
        self.ledger(ci_failure() + ci_failure(lane="L2")[:2], raw=junk + b"\n", tail=torn)  # valid, no LF
        self.assertEqual(run.ci_inbox(self.root), 1)  # L2's unterminated finish closes nothing
        (event,) = self.events()
        self.assertEqual(event["event_id"], f"ci_watch:L1:{SHA}:t2")
        given = event["inputs"]["ci_watch"]
        self.assertEqual(given["events"].count("\n"), 2)  # only the lane's ci_pending + ci_result
        self.assertNotIn("not json", given["events"])

    def test_neg_ci_result_without_sha_not_written(self) -> None:
        rows = ci_failure()
        del rows[1]["sha"]
        short = ci_failure(lane="L2", sha="abc")
        open_ = ci_failure(lane="L3")[:2]  # no finish yet: not a finished event
        self.ledger(rows + short + open_)
        self.assertEqual(run.ci_inbox(self.root), 0)
        self.assertFalse(self.inbox.exists())

    def test_neg_second_run_writes_no_duplicate_event_id(self) -> None:
        self.ledger(ci_failure())
        self.assertEqual(run.ci_inbox(self.root), 1)
        self.assertEqual(run.ci_inbox(self.root), 0)
        later = "b" * 40
        self.ledger(ci_failure() + ci_failure(sha=later, ts="t9"))
        with self.inbox.open("ab") as torn:
            torn.write(b'{"event_id": "half')  # a torn inbox tail is not glued to the next event
        self.assertEqual(run.ci_inbox(self.root), 1)
        lines = self.inbox.read_text("utf-8").splitlines()
        ids = [json.loads(line)["event_id"] for line in lines if line.endswith("}") and "inputs" in line]
        self.assertEqual(len(ids), len(set(ids)), ids)
        self.assertEqual(len(ids), 2)
        text = json.loads(lines[-1])["inputs"]["ci_watch"]["events"]
        self.assertEqual(json.loads(text.splitlines()[-1])["sha"], later)  # the lane's last ci_result binds

    def test_neg_switch_off_writes_no_inbox(self) -> None:
        (self.root / "build/n6/SHADOW_ON").unlink()
        self.ledger(ci_failure())
        self.assertEqual(run.ci_inbox(self.root), 0)
        self.assertFalse(self.inbox.exists())

    def test_neg_producer_runs_before_judge_and_survives_judge_failure(self) -> None:
        self.ledger(ci_failure())
        seen: list[bool] = []

        def dies(*_: object, **__: object) -> None:
            seen.append(self.inbox.exists())
            raise RuntimeError("judge died")

        with mock.patch.object(run, "judge", side_effect=dies), mock.patch.object(run, "daily"), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(run.main(["--root", str(self.root)]), 1)
        self.assertEqual(seen, [True])
        self.assertEqual(len(self.events()), 1)
        with mock.patch.object(run, "ci_inbox", side_effect=OSError("boom")), \
                mock.patch.object(run, "judge") as judge, \
                mock.patch.object(run, "daily"), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(run.main(["--root", str(self.root)]), 0)  # the producer never stops a pass
        judge.assert_called_once()

    def test_neg_f1_overlapping_passes_no_duplicate_event_id(self) -> None:
        self.ledger(ci_failure())
        held = os.open(self.inbox, os.O_RDWR | os.O_CREAT)
        self.addCleanup(os.close, held)
        run._inbox_lock(held)  # another pass is inside read-dedup-append
        self.assertEqual(run.ci_inbox(self.root), 0)
        self.assertEqual(self.inbox.read_bytes(), b"")  # the lock byte never blocks a reader
        run._inbox_lock(held, unlock=True)
        self.assertEqual(run.ci_inbox(self.root), 1)
        nested: list[int] = []
        real = run._object_lines

        def overlapping(path: Path, cap: int, *, tail: bool, **kw: object) -> object:
            got = real(path, cap, tail=tail, **kw)
            if not tail and not nested:  # a second pass starts after this pass read the inbox
                nested.append(run.ci_inbox(self.root))
            return got

        self.ledger(ci_failure() + ci_failure(sha="b" * 40, ts="t9"))
        with mock.patch.object(run, "_object_lines", side_effect=overlapping):
            self.assertEqual(run.ci_inbox(self.root), 1)
        self.assertEqual(nested, [0])
        ids = [e["event_id"] for e in self.events()]
        self.assertEqual(sorted(ids), sorted(set(ids)))
        self.assertEqual(len(ids), 2)

    def test_neg_f2_last_line_without_lf_not_reappended(self) -> None:
        self.ledger(ci_failure())
        self.assertEqual(run.ci_inbox(self.root), 1)
        self.inbox.write_bytes(self.inbox.read_bytes().rstrip(b"\n"))
        before = self.inbox.read_bytes()
        self.assertEqual(run.ci_inbox(self.root), 0)
        self.assertEqual(self.inbox.read_bytes(), before)

    def test_neg_f3_event_payload_bounded(self) -> None:
        rows: list[dict[str, object]] = []
        for n in range(40):
            rows += ci_failure(sha=f"{n:040x}", ts=f"t{n}")
        self.ledger(rows)
        self.assertEqual(run.ci_inbox(self.root), 40)
        for event in self.events():  # no cumulative lane history: the sha's pending + result only
            self.assertEqual(event["inputs"]["ci_watch"]["events"].count("\n"), 2)
        big = ci_failure(lane="L2")
        big[1]["url"] = "x" * run.CI_EVENT_MAX_BYTES
        self.ledger(rows + big)
        self.assertEqual(run.ci_inbox(self.root), 0)  # over the cap: skipped, never cut
        fat = ci_failure(lane="L3")[:2] + ci_failure(lane="L3", sha="b" * 40, ts="t3")
        fat[-1]["reason"] = "x" * run.CI_EVENT_MAX_BYTES  # one oversized finish closing two shas
        self.ledger(rows + fat)
        self.assertEqual(run.ci_inbox(self.root), 0)  # the cap bounds the whole event, not only its ledger text

    def test_neg_f5_window_boundary_keeps_first_row(self) -> None:
        body = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in ci_failure()).encode("utf-8")
        self.ledger(ci_failure(), raw=b'{"pad": 1}\n')
        with mock.patch.object(run, "CI_LEDGER_TAIL_BYTES", len(body)):  # window starts right after an LF
            self.assertEqual(run.ci_inbox(self.root), 1)
        self.assertEqual(self.events()[0]["inputs"]["ci_watch"]["events"].count("\n"), 2)
        self.inbox.unlink()
        with mock.patch.object(run, "CI_LEDGER_TAIL_BYTES", len(body) - 1):  # window cuts ci_pending
            self.assertEqual(run.ci_inbox(self.root), 1)
        self.assertEqual(self.events()[0]["inputs"]["ci_watch"]["events"].count("\n"), 1)

    def test_neg_f6_bad_event_id_skipped_producer_continues(self) -> None:
        self.inbox.write_bytes(b'{"event_id": [1]}\n{"event_id": ""}\n{"event_id": 7}\n{"event_id": {}}\n')
        self.ledger(ci_failure())
        self.assertEqual(run.ci_inbox(self.root), 1)
        self.assertEqual(self.events()[-1]["event_id"], f"ci_watch:L1:{SHA}:t2")

    def test_neg_f7_unencodable_row_skipped_alone(self) -> None:
        bad = ci_failure()
        bad[2]["reason"] = "CI: \ud800"  # a lone surrogate: valid JSON escape, not UTF-8 encodable
        good = ci_failure(lane="L2")
        good[2]["reason"] = "CI: red \x85"  # line separators feed's str.splitlines() would cut on
        self.ledger(good, raw=b"".join(json.dumps(r).encode("ascii") + b"\n" for r in bad))
        self.assertEqual(run.ci_inbox(self.root), 1)
        (event,) = self.events()
        self.assertEqual(event["event_id"], f"ci_watch:L2:{SHA}:t2")
        self.assertTrue(self.inbox.read_bytes().isascii())
        self.assertEqual(len(self.inbox.read_text(encoding="utf-8").splitlines()), 1)

    def test_neg_f8_shadow_on_directory_is_off(self) -> None:
        switch = self.root / "build/n6/SHADOW_ON"
        switch.unlink()
        switch.mkdir()
        self.ledger(ci_failure())
        self.assertEqual(run.ci_inbox(self.root), 0)
        self.assertFalse(self.inbox.exists())

    def test_neg_f9_missing_ts_row_skipped(self) -> None:
        missing = ci_failure()
        del missing[1]["ts"]
        number = ci_failure(sha="b" * 40)
        number[1]["ts"] = 5
        self.ledger(missing + number)
        self.assertEqual(run.ci_inbox(self.root), 0)
        self.assertFalse(self.inbox.exists())

    def test_f4_two_shas_same_lane_two_events(self) -> None:
        other = "b" * 40
        self.ledger(ci_failure()[:2] + ci_failure(sha=other, ts="t3"))  # two results, one finish
        self.assertEqual(run.ci_inbox(self.root), 2)
        first, second = self.events()
        self.assertEqual(first["event_id"], f"ci_watch:L1:{SHA}:t2")
        self.assertEqual(second["event_id"], f"ci_watch:L1:{other}:t3")
        for event in (first, second):  # the finish closed `other`: SHA's event stays sha_unbound
            text = event["inputs"]["ci_watch"]["events"]
            self.assertEqual(json.loads(text.splitlines()[-1])["sha"], other)
        self.assertEqual(first["inputs"]["ci_watch"]["events"].count("\n"), 3)
        self.assertEqual(second["inputs"]["ci_watch"]["events"].count("\n"), 2)


FF_APPROVAL = "push-" + "c" * 40 + "-int-SECRETKEY9"
FF_CI_RUN = "https://github.com/o/r/actions/runs/424242"


def ff_rows(sha: str = SHA, ts: str = "2026-12-21T01:16:19", *, ff: bool = True) -> list[dict[str, object]]:
    """The conveyor's real ledger shape: a fast_forward row, then the push of the same sha."""
    rows: list[dict[str, object]] = [{"ts": "2026-12-21T01:16:16", "event": "fast_forward", "sha": sha}] if ff else []
    return rows + [{"ts": ts, "event": "push", "sha": sha, "ci_run": FF_CI_RUN, "approval": FF_APPROVAL}]


class Phase4FfPushTest(unittest.TestCase):
    """N6P4FF1: a live read-only R19R20 port fed from the conveyor's real push / fast_forward rows."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        (self.root / "build/n6").mkdir(parents=True)
        (self.root / "build/n6/SHADOW_ON").write_text("on\n", encoding="utf-8")
        (self.root / "build/conveyor").mkdir(parents=True)
        self.inbox = self.root / "build/n6/phase4_inbox.jsonl"

    def ledger(self, rows: list[dict[str, object]]) -> None:
        body = "".join(json.dumps(r) + "\n" for r in rows)
        (self.root / "build/conveyor/events.jsonl").write_text(body, encoding="utf-8")

    def judged(self, origin: str = "live") -> list[dict[str, object]]:
        run.ff_inbox(self.root)
        run.feed(self.root, run._jsonl(self.inbox), clock=lambda: T0, origin=origin)
        return run.shadow_rows(self.root)

    def receipt_path(self, sha: str = SHA) -> Path:
        return self.root / "build/n6" / run.FF_RECEIPT_DIR / f"{sha}.json"

    def receipt(self, sha: str = SHA, status: object = "pass", *, raw: bytes | None = None) -> Path:
        """N6P4FF1FIX: N6's own per-sha decision; the conveyor ledger never supplies it."""
        path = self.receipt_path(sha)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw if raw is not None else json.dumps({"sha": sha, "status": status}).encode("ascii"))
        return path

    def test_neg_push_without_n6_receipt_writes_no_event(self) -> None:
        # each variant: a real fast_forward + push pair whose N6 side is missing or not N6's valid decision
        cap = run.FF_RECEIPT_MAX_BYTES
        good = json.dumps({"sha": SHA, "status": "pass"}).encode("ascii")
        variants: dict[str, bytes | None] = {
            "missing": None,
            "sha_mismatch": json.dumps({"sha": "b" * 40, "status": "pass"}).encode("ascii"),
            "sha_absent": json.dumps({"status": "pass"}).encode("ascii"),
            "oversize": good + b" " * (cap + 1 - len(good)),
            "non_ascii": json.dumps({"sha": SHA, "status": "pass", "x": "ç"}, ensure_ascii=False).encode(),
            "non_json": b"pass\n",
            "not_object": json.dumps(["pass", SHA]).encode("ascii"),
            "status_not_str": json.dumps({"sha": SHA, "status": 1}).encode("ascii"),
            "status_unknown": json.dumps({"sha": SHA, "status": "pushed"}).encode("ascii"),
            "status_empty": json.dumps({"sha": SHA, "status": ""}).encode("ascii"),
            "status_twice": good.replace(b'"status"', b'"status": "fail", "status"'),
        }
        rows = ff_rows()
        rows[-1] = {**rows[-1], "status": "pass", "n6": "pass", "conveyor": "pass"}  # ledger fields never count
        self.ledger(rows)
        for name, raw in variants.items():
            with self.subTest(name):
                path = self.receipt(raw=raw) if raw is not None else self.receipt_path()
                self.assertEqual(run.ff_inbox(self.root), 0)
                self.assertFalse(self.inbox.exists())
                path.unlink(missing_ok=True)
        with self.subTest("directory"):
            self.receipt_path().mkdir(parents=True)
            self.assertEqual(run.ff_inbox(self.root), 0)
            self.receipt_path().rmdir()
        outside = self.root / "build/conveyor/fakeff" / f"{SHA}.json"  # bytes the conveyor side wrote
        outside.parent.mkdir(parents=True, exist_ok=True)
        outside.write_bytes(good)
        with self.subTest("hardlink"):
            self.receipt_path().parent.mkdir(parents=True, exist_ok=True)
            os.link(outside, self.receipt_path())
            self.assertEqual(run.ff_inbox(self.root), 0)
            self.receipt_path().unlink()
        with self.subTest("dir_junction"):
            self.receipt_path().parent.rmdir()
            if os.name == "nt":
                import _winapi
                _winapi.CreateJunction(str(outside.parent), str(self.receipt_path().parent))
            else:
                os.symlink(outside.parent, self.receipt_path().parent, target_is_directory=True)
            self.assertEqual(run.ff_inbox(self.root), 0)
            self.assertFalse(self.inbox.exists())
            os.rmdir(self.receipt_path().parent) if os.name == "nt" else os.unlink(self.receipt_path().parent)
        self.assertIsNone(run._ff_receipt(self.root, "../conveyor/fakeff/" + SHA))  # sha guard, not the caller
        self.receipt_path().parent.mkdir(parents=True, exist_ok=True)
        climb = "../../conveyor/fakeff/" + SHA  # reaches the file, and the file names it: only the pattern refuses
        outside.write_bytes(json.dumps({"sha": climb, "status": "pass"}).encode("ascii"))
        self.assertTrue((self.receipt_path().parent / f"{climb}.json").is_file())
        self.assertIsNone(run._ff_receipt(self.root, climb))
        self.receipt(raw=good + b" " * (cap - len(good)))  # exactly the cap is still read
        self.assertEqual(run.ff_inbox(self.root), 1)

    def test_neg_receipt_folder_swapped_before_the_open_is_refused(self) -> None:
        self.ledger(ff_rows())
        path = self.receipt()
        real = os.open

        def swap(name: object, *args: object, **kw: object) -> int:
            if name == path and not (aside := path.parent.with_name("aside")).exists():
                path.parent.rename(aside)
                path.parent.mkdir()
                (aside / path.name).rename(path)  # the very same file: its own identity check passes
            return real(name, *args, **kw)

        with mock.patch.object(run.os, "open", swap):
            self.assertEqual(run.ff_inbox(self.root), 0)
        self.assertTrue(path.parent.with_name("aside").is_dir())  # the swap did happen
        self.assertEqual(run.ff_inbox(self.root), 1)  # the same folder on both sides of the open: read

    def test_neg_live_port_never_pushes_or_writes_approvals(self) -> None:
        self.ledger(ff_rows())  # no scripts/conveyor.py: ci_inbox fails closed, R19R20 still runs
        self.receipt()
        refuse = mock.Mock(side_effect=AssertionError("no process or network"))
        with mock.patch.object(subprocess, "run", refuse), mock.patch.object(subprocess, "Popen", refuse), \
                mock.patch.object(socket, "socket", refuse), \
                mock.patch.object(socket, "create_connection", refuse), mock.patch.object(os, "system", refuse), \
                mock.patch.object(run, "judge"), mock.patch.object(run, "daily"), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(run.main(["--root", str(self.root)]), 0)
            self.assertEqual(len(self.judged()), 1)  # a second pass notes nothing again
        refuse.assert_not_called()
        self.assertFalse((self.root / "build/approvals").exists())
        written = b"".join(p.read_bytes() for p in (self.root / "build/n6").rglob("*") if p.is_file())
        self.assertIn(b"ffpush", written)
        for leaked in (b"SECRETKEY9", b"approval", b"actions/runs"):
            self.assertNotIn(leaked, written)

    def test_main_runs_reader_and_ff_inboxes_independently(self) -> None:
        """CONVPACK1: N6P4R26 and N6P4FF1 both hang on main(): one pass feeds both, one dying never stops the other."""
        ff, reader = ("R19R20", "ffpush"), ("R26", "reader")
        for broken, want in ((None, {ff, reader}), ("reader_inbox", {ff}), ("ff_inbox", {reader})):
            with self.subTest(broken=broken):
                self.setUp()  # a fresh root per case
                self.ledger([*ff_rows(), Phase4ReaderTest.reading(kind="blocked", status="BLOCKED")])
                self.receipt()
                dead = mock.patch.object(run, broken, side_effect=RuntimeError("boom")) if broken \
                    else contextlib.nullcontext()
                with dead, mock.patch.object(run, "judge"), mock.patch.object(run, "daily"), \
                        contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(run.main(["--root", str(self.root)]), 0)
                rows = run.shadow_rows(self.root)
                self.assertEqual({(r["group"], r["port"]) for r in rows}, want)
                self.assertEqual(len(rows), len(want))

    def test_neg_rehearsal_rows_stay_rehearsal(self) -> None:
        self.assertEqual(run.REHEARSAL_PORTS, frozenset({"ffrehearse"}))
        self.ledger(ff_rows())
        self.receipt()
        self.assertEqual(run.ff_inbox(self.root), 1)
        rehearsal = {"event_id": "ffrehearse:r1", "origin": "live",
                     "inputs": {"ffrehearse": {"status": "pass", "conveyor": "refused"}}}
        run.feed(self.root, [rehearsal, *run._jsonl(self.inbox)], clock=lambda: T0)
        rows = {r["port"]: r for r in run.shadow_rows(self.root)}
        self.assertEqual(rows["ffrehearse"]["origin"], "rehearsal")
        self.assertEqual(rows["ffpush"]["origin"], "live")
        self.assertEqual({r["group"] for r in rows.values()}, {"R19R20"})

    def test_neg_ff_inbox_never_reemits_ci_watch(self) -> None:
        old = {"event_id": "ci_watch:L1:x:t1", "origin": "live", "inputs": {"ci_watch": {"sha": SHA}}}
        self.inbox.write_text(json.dumps(old) + "\n", encoding="utf-8")
        self.ledger(ff_rows())
        self.receipt()
        self.assertEqual(run.ff_inbox(self.root), 1)  # only the ffpush event; the ci_watch re-emit is ci_inbox's
        self.assertNotIn(run.REEMIT_SUFFIX, self.inbox.read_text("utf-8"))

    def test_live_push_event_reaches_judge(self) -> None:
        other, late, short = "b" * 40, "e" * 40, "d" * 39
        self.ledger(ff_rows(sha=other, ff=False)  # a push with no fast_forward: no N6 decision invented
                    + [{"ts": "t1", "event": "push", "sha": late}, {"ts": "t2", "event": "fast_forward", "sha": late}]
                    + ff_rows(sha=short) + ff_rows(ts="") + ff_rows(ts="x" * (run.CI_EVENT_MAX_BYTES + 1))
                    + ff_rows())
        for sha in (other, late):
            self.receipt(sha)  # N6 decided, but no fast_forward preceded the push: still nothing
        # N6P4FF1FIX: a real push with no independent N6 decision for its sha yields no event and no row
        self.assertEqual(run.ff_inbox(self.root), 0)
        self.assertFalse(self.inbox.exists())
        self.assertEqual(self.judged(), [])
        self.receipt(SHA, "refused")  # N6's own receipt says it would have refused this push
        self.assertEqual(run.ff_inbox(self.root), 1)
        self.assertEqual(run.ff_inbox(self.root), 0)  # the inbox holds its id
        (event,) = [json.loads(line) for line in self.inbox.read_text("utf-8").splitlines()]
        self.assertEqual(event, {"event_id": f"ffpush:{SHA}:2026-12-21T01:16:19", "origin": "live",
                                 "inputs": {"ffpush": {"sha": SHA, "status": "refused", "conveyor": "pass"}}})
        (row,) = self.judged()
        self.assertEqual((row["port"], row["n6_decision"], row["conveyor_decision"], row["safe"]),
                         ("ffpush", "refused", "pass", False))  # a disagree row: the unsafe rule can fire
        (self.root / "build/n6/SHADOW_ON").unlink()
        self.inbox.unlink()
        self.assertEqual(run.ff_inbox(self.root), 0)
        self.assertFalse(self.inbox.exists())

    def test_a_sha_with_two_push_rows_gives_one_event(self) -> None:
        other = "b" * 40
        first, again = ff_rows(), ff_rows(ts="2026-12-21T01:26:40")  # the conveyor wrote the pair again
        self.receipt()
        self.receipt(other)
        self.ledger(first)
        self.assertEqual(run.ff_inbox(self.root), 1)
        self.ledger(first + again + ff_rows(sha=other) + again[1:])
        self.assertEqual(run.ff_inbox(self.root), 1)  # only the other sha is new
        self.inbox.unlink()
        self.assertEqual(run.ff_inbox(self.root), 2)  # both rows seen in one pass: still one event per sha
        ids = [json.loads(line)["event_id"] for line in self.inbox.read_text("utf-8").splitlines()]
        self.assertEqual(ids, [f"ffpush:{s}:2026-12-21T01:16:19" for s in (SHA, other)])  # the first row's time
        self.assertEqual([(r["port"], r["n6_decision"], r["conveyor_decision"]) for r in self.judged()],
                         [("ffpush", "pass", "pass")] * 2)

    def test_r19r20_row_origin_live(self) -> None:
        self.ledger(ff_rows())
        self.receipt()
        (row,) = self.judged()
        self.assertEqual((row["group"], row["port"], row["origin"]), ("R19R20", "ffpush", "live"))
        (self.root / "build/n6" / run.PHASE4).unlink()
        (row,) = self.judged(origin="replay")  # a replay pass of a real event never stamps live
        self.assertEqual(row["origin"], "replay")


class Phase4RequiredTest(unittest.TestCase):
    """N6P4REQ1: ci_watch inbox events carry the conveyor's REQUIRED_WORKFLOWS, read without import."""

    setUp = Phase4InboxTest.setUp
    ledger = Phase4InboxTest.ledger
    events = Phase4InboxTest.events

    def log(self) -> list[str]:
        path = self.root / "build/n6/phase4_errors.log"
        return [line.split(" ", 1)[1] for line in path.read_text("utf-8").splitlines()] if path.exists() else []

    def closed(self, source: bytes) -> None:
        (self.root / "scripts/conveyor.py").write_bytes(source)
        self.assertIsNone(run.required_workflows(self.root))
        self.assertEqual(run.ci_inbox(self.root, clock=lambda: T0), 0)
        self.assertFalse(self.inbox.exists())

    def test_neg_required_source_missing_writes_no_events(self) -> None:
        (self.root / "scripts/conveyor.py").unlink()
        self.ledger(ci_failure())
        for _ in range(2):
            self.assertEqual(run.ci_inbox(self.root, clock=lambda: T0), 0)
        self.assertFalse(self.inbox.exists())
        self.assertEqual(self.log(), [run.REQ_UNREADABLE])  # one line, not one per pass

    def test_neg_required_source_not_a_literal_tuple_writes_no_events(self) -> None:
        self.ledger(ci_failure())
        for source in (b'REQUIRED_WORKFLOWS = tuple(["tests"])\n', b'REQUIRED_WORKFLOWS = ("tests",) + EXTRA\n',
                       b'REQUIRED_WORKFLOWS = ("tests",)\nREQUIRED_WORKFLOWS = ("lint",)\n',
                       b'REQUIRED_WORKFLOWS: tuple = ("tests",)\n', b'REQUIRED_WORKFLOWS = "tests"\n',
                       b'REQUIRED_WORKFLOWS = ("tests", 1)\n', b'REQUIRED_WORKFLOWS = (f"tests",)\n',
                       b'REQUIRED_WORKFLOWS = A = ("tests",)\n', b'if X:\n    REQUIRED_WORKFLOWS = ("tests",)\n',
                       b'REQUIRED_WORKFLOWS = ("tests",)\ndef f():\n    global REQUIRED_WORKFLOWS\n',
                       b'REQUIRED_WORKFLOWS = ("tests",)\nfrom x import y as REQUIRED_WORKFLOWS\n',
                       b'REQUIRED_WORKFLOWS = ("tests",\n', b'REQUIRED_WORKFLOWS = ("tests",)\n\xff\n', b'X = 1\n'):
            with self.subTest(source=source):
                self.closed(source)
        with mock.patch.object(run, "CONVEYOR_MAX_BYTES", 16):  # over the cap: not parsed at all
            self.closed(b'REQUIRED_WORKFLOWS = ("tests",)\n')
        self.assertEqual(self.log(), [run.REQ_UNREADABLE])  # same clock-day: logged once

    def test_neg_required_duplicate_or_empty_name_writes_no_events(self) -> None:
        self.ledger(ci_failure())
        for value in (b'("tests", "tests")', b'("",)', b'(" ",)', b'("tests", "")', b'()', b'[]'):
            with self.subTest(value=value):
                self.closed(b"REQUIRED_WORKFLOWS = " + value + b"\n")

    def test_neg_same_keyerror_logged_once_per_run(self) -> None:
        old = {"event_id": f"ci_watch:L1:{SHA}:t2", "origin": "live",
               "inputs": {"ci_watch": {"sha": SHA, "required": ["tests"]}}}  # no events: still a KeyError
        line = f"ci_watch {old['event_id']!r}: KeyError"
        self.assertEqual(run.feed(self.root, [old, dict(old)], clock=lambda: T0), 0)
        self.assertEqual(self.log(), [line])  # twice in one run: one line
        self.assertEqual(run.feed(self.root, [old], clock=lambda: T0 + timedelta(hours=11)), 0)
        self.assertEqual(self.log(), [line])  # same day: not again
        self.assertEqual(run.feed(self.root, [old], clock=lambda: T0 + timedelta(days=1)), 0)
        self.assertEqual(self.log(), [line, line])  # next day: once more (bounded per day)

    def test_neg_no_duplicate_phase4_row_after_reemit(self) -> None:
        self.ledger(ci_failure())
        self.assertEqual(run.ci_inbox(self.root, clock=lambda: T0), 1)
        (event,) = self.events()
        del event["inputs"]["ci_watch"]["required"]  # as N6P4INBOX1 wrote it
        self.inbox.write_text(json.dumps(event, sort_keys=True) + "\n", encoding="utf-8")
        self.assertEqual(run.ci_inbox(self.root, clock=lambda: T0), 1)  # the ledger's id is held: re-emit only
        (self.root / "build/conveyor/events.jsonl").unlink()  # the re-emit needs no ledger
        self.assertEqual(run.ci_inbox(self.root, clock=lambda: T0), 0)
        old, new = self.events()
        self.assertEqual(new["event_id"], old["event_id"] + "#required")
        self.assertEqual(new["inputs"]["ci_watch"], {**old["inputs"]["ci_watch"], "required": ["tests"]})
        self.assertEqual(run.feed(self.root, self.events(), clock=lambda: T0), 1)
        self.assertEqual(run.feed(self.root, self.events(), clock=lambda: T0), 0)
        (row,) = run.shadow_rows(self.root)
        self.assertEqual((row["event_id"], row["group"]), (new["event_id"], "R17R18"))
        self.assertEqual(row["n6_decision"], row["conveyor_decision"])

    def test_required_equals_conveyor_required_workflows(self) -> None:
        spec = importlib.util.spec_from_file_location("conveyor", ROOT / "scripts" / "conveyor.py")
        assert spec is not None and spec.loader is not None
        conveyor = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(conveyor)
        got = run.required_workflows(ROOT)  # the real file, parsed, never imported by the producer
        self.assertIsNotNone(got)
        self.assertEqual(tuple(got or ()), conveyor.REQUIRED_WORKFLOWS)

    def test_live_event_with_required_gives_one_r17r18_row(self) -> None:
        self.ledger(ci_failure())
        self.assertEqual(run.ci_inbox(self.root, clock=lambda: T0), 1)
        (event,) = self.events()
        self.assertEqual(event["inputs"]["ci_watch"]["required"], ["tests"])
        self.assertEqual(run.feed(self.root, self.events(), clock=lambda: T0), 1)
        self.assertEqual(run.feed(self.root, self.events(), clock=lambda: T0), 0)
        (row,) = run.shadow_rows(self.root)
        self.assertEqual((row["group"], row["port"], row["origin"]), ("R17R18", "ci_watch", "live"))
        self.assertEqual(row["event_id"], f"ci_watch:L1:{SHA}:t2")
        self.assertEqual(row["n6_decision"], row["conveyor_decision"])
        self.assertFalse((self.root / "build/n6/phase4_errors.log").exists())


def ci_success(names: object = ("tests",), lane: str = "L1") -> list[dict[str, object]]:
    """A conveyor CI success as conveyor.py writes it since N6P4CHECKS1 (names=None: as before)."""
    result: dict[str, object] = {"ts": "t2", "event": "ci_result", "lane": lane, "sha": SHA,
                                 "result": "success", "url": URL}
    if names is not None:
        result["check_names"] = list(names) if isinstance(names, tuple) else names
    return [{"ts": "t1", "event": "ci_pending", "lane": lane, "sha": SHA, "branch": f"ci/{lane}"}, result,
            {"ts": "t3", "event": "finish", "lane": lane, "id": "f1", "status": "GREEN"}]


class Phase4ChecksTest(unittest.TestCase):
    """N6P4CHECKS1: a green ci_result's recorded check names reach ci_verdict as checks."""

    setUp = Phase4InboxTest.setUp
    ledger = Phase4InboxTest.ledger
    events = Phase4InboxTest.events

    def given(self, rows: list[dict[str, object]]) -> dict[str, object]:
        self.ledger(rows)
        self.assertEqual(run.ci_inbox(self.root), 1)
        (event,) = self.events()
        self.inbox.unlink()
        return event["inputs"]["ci_watch"]

    def test_neg_no_check_names_stays_unknown(self) -> None:
        given = self.given(ci_success(names=None))  # a pre-N6P4CHECKS1 success row
        self.assertNotIn("checks", given)
        self.assertIsNone(run._ci_watch(given))  # n6_unknown: not judged, as before

    def test_neg_unknown_check_never_green(self) -> None:
        for names in (["lint"], ["tests", "tests"], [""], [" "], "tests", [1], [], ["x" * 101],
                      [f"n{i}" for i in range(33)]):
            with self.subTest(names=names):
                given = self.given(ci_success(names=names))
                self.assertIsNone(run._ci_watch(given))  # never both_green
        rows = ci_success()
        rows[1]["result"] = "cancelled"
        self.assertNotIn("checks", self.given(rows))

    def test_neg_each_name_guard_rejects_beside_tests(self) -> None:
        # N6P4CHECKS1FIX F1: "tests" is present, so only the _check_names guard keeps each row out
        bad: tuple[object, ...] = ("", " ", "\t", "\n", "x" * 101, "tests", 1, None, True, ["tests"], {"n": 1})
        shapes: list[object] = [{"tests": 1}, {"tests": "success"}, ["tests", "lint", "lint"],
                                ["tests"] + [f"n{i}" for i in range(32)]]  # not a list, a repeat, 33 names
        for names in [["tests", b] for b in bad] + shapes:
            with self.subTest(names=str(names)[:80]):
                given = self.given(ci_success(names=names))
                self.assertNotIn("checks", given)
                self.assertIsNone(run._ci_watch(given))  # n6_unknown, never an agreement
        for names in (["tests", "x" * 100], ["tests"] + [f"n{i}" for i in range(31)]):  # at the caps: kept
            with self.subTest(names=str(names)[:80]):
                self.assertEqual(len(json.loads(self.given(ci_success(names=names))["checks"])["check_runs"]), len(names))

    def test_green_with_required_checks_judged(self) -> None:
        given = self.given(ci_success())
        self.assertEqual(json.loads(given["checks"]), {"total_count": 1, "check_runs": [
            {"name": "tests", "head_sha": SHA, "status": "completed", "conclusion": "success"}]})
        self.assertEqual(run._ci_watch(given), ("agree", "green", "GREEN"))

    def test_red_rows_unchanged(self) -> None:
        plain = self.given(ci_failure())
        self.assertNotIn("checks", plain)
        named = ci_failure()
        named[1]["check_names"] = ["tests"]  # a red row never becomes checks, whatever it carries
        given = self.given(named)
        self.assertNotIn("checks", given)
        self.assertEqual(run._ci_watch(plain), ("agree", "red", "BLOCKED"))
        self.assertEqual(run._ci_watch(given), ("agree", "red", "BLOCKED"))
        del given["events"], plain["events"]  # differ only by the row's own check_names
        self.assertEqual(given, plain)


class Phase4IntseqTest(unittest.TestCase):
    """N6P4INBOX3: an INT dispatch snapshot in the ledger reaches the R31 judge, origin live."""

    MAIN = "a" * 40

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        (self.root / "build/n6").mkdir(parents=True)
        (self.root / "build/n6/SHADOW_ON").write_text("", encoding="utf-8")
        (self.root / "build/conveyor").mkdir(parents=True)
        self.inbox = self.root / "build/n6/phase4_inbox.jsonl"

    def cand(self, n: int = 90) -> dict:
        return {"id": f"INT{n}", "picks": [f"{n:040x}"], "files": [f"scripts/a{n}.py"], "key": "auto",
                "protected": False, "patch_ids": [f"{n + 1000:040x}"], "age_s": 10, "base": self.MAIN}

    def snap(self, **over) -> dict:
        row = {"ts": "2026-12-21T10:00:00Z", "event": "intseq_snapshot", "chosen": "INT90",
               "main_sha": self.MAIN, "candidates": [self.cand()]}
        row.update(over)
        return {k: v for k, v in row.items() if v is not None}

    def ledger(self, *rows: dict) -> None:
        (self.root / "build/conveyor/events.jsonl").write_text(
            "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

    def events(self) -> list:
        return [json.loads(x) for x in self.inbox.read_text("utf-8").splitlines()]

    def test_neg_missing_main_sha_no_row(self) -> None:
        self.ledger(self.snap(main_sha=None), self.snap(main_sha="abc1234"), self.snap(main_sha=7))
        self.assertEqual(run.intseq_inbox(self.root), 0)
        self.assertFalse(self.inbox.exists())
        self.assertEqual(run.shadow_rows(self.root), [])

    def test_neg_bounded_candidates(self) -> None:
        many = [self.cand(n) for n in range(90, 90 + run.INTSEQ_MAX_CANDIDATES + 1)]
        self.ledger(self.snap(candidates=many), self.snap(candidates=[]), self.snap(candidates="x"),
                    {"ts": "t", "event": "intseq_snapshot", "chosen": "INT90", "main_sha": self.MAIN,
                     "truncated": True})
        self.assertEqual(run.intseq_inbox(self.root), 0)
        self.assertFalse(self.inbox.exists())
        self.ledger(self.snap(candidates=many[:run.INTSEQ_MAX_CANDIDATES]))
        self.assertEqual(run.intseq_inbox(self.root), 1)  # the cap itself is accepted

    def test_neg_no_switch_no_inbox(self) -> None:
        (self.root / "build/n6/SHADOW_ON").unlink()
        self.ledger(self.snap())
        self.assertEqual(run.intseq_inbox(self.root), 0)
        self.assertFalse(self.inbox.exists())

    def test_main_consumes_intseq_inbox(self) -> None:
        """N6INBOXTEST1: a plain main() pass turns the ledger snapshot into an inbox event and feeds it
        to the R31 judge (no direct intseq_inbox call here: main must make it)."""
        self.ledger({"event": "dispatch", "lane": "INT90"}, self.snap())
        with mock.patch.object(run, "judge"), mock.patch.object(run, "daily"), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(run.main(["--root", str(self.root)]), 0)
        (event,) = self.events()
        self.assertEqual((event["event_id"], event["origin"]), ("intseq:INT90:2026-12-21T10:00:00Z", "live"))
        (row,) = run.shadow_rows(self.root)
        self.assertEqual((row["group"], row["port"]), ("R31", "intseq"))

    def test_int_dispatch_reaches_judge(self) -> None:
        self.ledger({"event": "dispatch", "lane": "INT90"}, self.snap())
        self.assertEqual(run.intseq_inbox(self.root), 1)
        self.assertEqual(run.intseq_inbox(self.root), 0)  # deduped by event id
        (event,) = self.events()
        self.assertEqual(event["event_id"], "intseq:INT90:2026-12-21T10:00:00Z")
        self.assertEqual(event["inputs"]["intseq"]["events"], [{"event": "dispatch", "lane": "INT90"}])
        self.assertEqual(run.feed(self.root, self.events(), clock=lambda: T0), 1)
        (row,) = run.shadow_rows(self.root)
        self.assertEqual((row["group"], row["port"]), ("R31", "intseq"))
        self.assertEqual(row["n6_decision"], row["conveyor_decision"])  # N6 orders the one INT the conveyor chose

    def test_origin_is_live(self) -> None:
        self.ledger(self.snap())
        self.assertEqual(run.intseq_inbox(self.root), 1)
        (event,) = self.events()
        self.assertEqual(event["origin"], "live")
        run.feed(self.root, self.events(), clock=lambda: T0)
        (row,) = run.shadow_rows(self.root)
        self.assertEqual(row["origin"], "live")

    # N6INBOXPACK1: a train row as conveyor.py writes it has no patch_ids; they come from local git

    def git(self, *args: str) -> str:
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false",
                               "-c", "core.autocrlf=false", *args], cwd=self.root, check=True,
                              capture_output=True, text=True).stdout.strip()

    def commits(self, *texts: str) -> list:
        """A real repo in self.root: a root commit, then one commit of a.txt per text; returns every sha."""
        self.git("init", "-q")
        self.addCleanup(lambda: [p.chmod(0o666) for p in (self.root / ".git").rglob("*") if p.is_file()])
        out = []
        for text in ("0\n", *texts):
            (self.root / "a.txt").write_bytes(text.encode())
            self.git("add", "a.txt")
            self.git("commit", "-q", "-m", "c")
            out.append(self.git("rev-parse", "HEAD"))
        return out

    def train(self, picks: object, n: int = 0, /, **over) -> dict:
        cand = {"id": "INT-TRAIN1", "picks": picks, "files": ["@main-checkout"], "key": "auto", "protected": False,
                "age_s": 5, "base": self.MAIN, **over}
        return self.snap(chosen="INT-TRAIN1", ts=f"2026-12-22T03:16:{n:02d}",
                         candidates=[{k: v for k, v in cand.items() if v is not None}])

    def written(self) -> list:
        return [e["inputs"]["intseq"]["candidates"][0] for e in self.events()]

    def judged(self) -> list:
        run.feed(self.root, self.events(), clock=lambda: T0)
        return [r for r in run.shadow_rows(self.root) if r["group"] == "R31"]

    def spy(self) -> mock.Mock:
        """Records every process start, the patch pipe's too, then runs it for real."""
        spy, real, piped = mock.Mock(), subprocess.run, run._patch_text

        def ran(argv: list, **kw: object) -> object:
            spy(argv, **kw)
            return real(argv, **kw)

        def text(argv: list, env: dict, timeout: float) -> object:
            spy(argv, env=env, timeout=timeout)
            return piped(argv, env, timeout)
        self.enterContext(mock.patch.object(run, "subprocess", SimpleNamespace(**{**vars(subprocess), "run": ran})))
        self.enterContext(mock.patch.object(run, "_patch_text", text))
        return spy

    def test_neg_missing_field_stays_unknown(self) -> None:
        _, a, b = self.commits("1\n", "2\n")
        gone = ("id", "picks", "files", "key", "protected", "age_s", "base")
        self.ledger(*(self.train([a, b], n, **{k: None}) for n, k in enumerate(gone)),
                    self.train(None, 20, key=None, protected=None, age_s=None))  # the live row of 22 Dec
        self.assertEqual(run.intseq_inbox(self.root), len(gone) + 1)
        self.assertEqual(["patch_ids" in c for c in self.written()], [k != "picks" for k in gone] + [False])
        self.assertEqual(self.judged(), [])

    def test_neg_bad_or_unknown_sha_leaves_patch_ids_out(self) -> None:
        root, a, b = self.commits("1\n", "2\n")
        real = ([a, "f" * 40], [root], [self.git("rev-parse", "HEAD:a.txt")])  # unknown, no diff, no commit
        self.ledger(*(self.train(p, n) for n, p in enumerate(real)))
        with mock.patch.object(run, "INTSEQ_GIT_TRIES", 1):  # an unknown sha is a failed git: no waiting here
            self.assertEqual(run.intseq_inbox(self.root), len(real))
        malformed = ([a, b[:39]], [a, b.upper()], [a, 7], [a, None], [a, "-p"], [a, "HEAD"], [], {}, a, 7,
                     [f"{n:040x}" for n in range(run.INTSEQ_MAX_PICKS + 1)])
        spy = self.spy()
        self.ledger(*(self.train(p, 10 + n) for n, p in enumerate(malformed)))
        self.assertEqual(run.intseq_inbox(self.root), len(malformed))
        spy.assert_not_called()  # refused before any process
        self.assertEqual([c for c in self.written() if "patch_ids" in c], [])
        self.assertEqual(self.judged(), [])

    def test_neg_duplicate_patch_id_stays_unknown(self) -> None:
        _, a, _undo, again = self.commits("1\n", "0\n", "1\n")
        self.assertNotEqual(a, again)
        self.ledger(self.train([a], 1), self.train([again], 2), self.train([a, again], 3))
        self.assertEqual(run.intseq_inbox(self.root), 3)
        one, two, both = self.written()
        self.assertEqual(one["patch_ids"], two["patch_ids"])  # the same change, twice
        self.assertNotIn("patch_ids", both)
        self.assertEqual(len(self.judged()), 2)

    def test_neg_odd_git_leaves_patch_ids_out(self) -> None:
        pick, pid = "b" * 40, b"d" * 40
        good = pid + b" " + pick.encode() + b"\n"

        def stub(out: bytes, rc: int = 0, error: Exception | None = None):
            def fake(argv, **kw):
                if error or (rc and kw.get("check")):
                    raise error or subprocess.CalledProcessError(rc, argv)
                return subprocess.CompletedProcess(argv, rc, out)
            return fake
        for out, rc, error, want in (
                (good, 0, None, [pid.decode()]), (b"", 0, None, None), (b"usage: git\n", 0, None, None),
                (good + good, 0, None, None), (pid + b" " + b"c" * 40 + b"\n", 0, None, None), (good, 1, None, None),
                (good, 0, subprocess.TimeoutExpired("git", 1), None), (good, 0, OSError("no git"), None)):
            with self.subTest(out=out, rc=rc, error=error), \
                    mock.patch.object(run, "_patch_text", return_value=b"diff"), \
                    mock.patch.object(run.subprocess, "run", stub(out, rc, error)):
                self.assertEqual(run._patch_ids(self.root, [pick], 9.0, lambda: 0.0), want)
        for error in (subprocess.CalledProcessError(128, "git"), subprocess.TimeoutExpired("git", 1), OSError("no git")):
            failed: list = []
            with self.subTest(patch=error), mock.patch.object(run, "_patch_text", side_effect=error), \
                    mock.patch.object(run.subprocess, "run", stub(good)):
                self.assertIsNone(run._patch_ids(self.root, [pick], 9.0, lambda: 0.0, failed))
                self.assertEqual(len(failed), 1)
        with mock.patch.object(run, "resolve_trusted_executable", side_effect=run.TrustedExecutableError("x")):
            self.assertIsNone(run._patch_ids(self.root, [pick], 9.0, lambda: 0.0))

    def test_neg_git_is_local_read_only_and_bounded(self) -> None:
        _, a = self.commits("1\n")
        spy = self.spy()
        self.ledger(self.train([a]))
        self.assertEqual(run.intseq_inbox(self.root, clock=lambda: 0.0), 1)
        self.assertEqual([c.args[0][3:] for c in spy.call_args_list],
                         [["diff-tree", "-p", "--no-ext-diff", "--no-textconv", a], ["patch-id", "--stable"]])
        for call in spy.call_args_list:
            self.assertEqual(call.args[0][1:3], ["-C", str(self.root)])
            self.assertEqual(call.kwargs["timeout"], run.INTSEQ_GIT_BUDGET_S)
            self.assertEqual(call.kwargs["env"]["GIT_NO_LAZY_FETCH"], "1")  # a missing object is never fetched
        self.assertLess(run.INTSEQ_GIT_BUDGET_S, 120)  # conveyor.py N6_TIMEOUT_S kills the whole runner

    def test_neg_replace_ref_does_not_change_the_patch_ids(self) -> None:
        """N6INBOXPACK1RLFIX2 F14: a local refs/replace entry never swaps the pick's content."""
        _, a, b = self.commits("1\n", "2\n")
        diff = ("diff-tree", "-p", a)
        ids, text = run._patch_ids(self.root, [a], 40.0, lambda: 0.0), self.git(*diff)
        self.assertEqual(len(ids), 1)
        self.git("replace", a, b)
        self.assertNotEqual(self.git(*diff), text)  # a plain git does follow it
        self.assertEqual(run._patch_ids(self.root, [a], 40.0, lambda: 0.0), ids)

    def test_neg_patch_over_the_cap_gives_no_patch_id(self) -> None:
        """N6INBOXPACK1RLFIX2 F10: the cap counts the raw patch; over it the row is written at once, without ids."""
        self.assertEqual(run.INTSEQ_PATCH_MAX_BYTES, 16 * 1024 * 1024)
        _, a = self.commits("1\n")
        size = len(subprocess.run(["git", "diff-tree", "-p", a], cwd=self.root, check=True, capture_output=True).stdout)
        failed: list = []
        with mock.patch.object(run, "INTSEQ_PATCH_MAX_BYTES", size):
            self.assertEqual(len(run._patch_ids(self.root, [a], 40.0, lambda: 0.0, failed)), 1)
        with mock.patch.object(run, "INTSEQ_PATCH_MAX_BYTES", size - 1):
            self.assertIsNone(run._patch_ids(self.root, [a], 40.0, lambda: 0.0, failed))
            self.ledger(self.train([a]))
            self.assertEqual(run.intseq_inbox(self.root), 1)
        self.assertEqual(failed, [])  # no later pass could tell more
        self.assertNotIn("patch_ids", self.written()[0])
        self.assertFalse((self.root / "build/n6" / run.INTSEQ_TRIES_FILE).exists())
        self.assertEqual(self.judged(), [])

    def test_neg_patch_pipe_is_capped_and_always_ends(self) -> None:
        def text(code: str, timeout: float = 60.0) -> object:
            return run._patch_text([sys.executable, "-c", code], dict(os.environ), timeout)
        with mock.patch.object(run, "INTSEQ_PATCH_MAX_BYTES", 1000):
            self.assertEqual(text("print('x' * 9, end='')"), b"x" * 9)
            self.assertEqual(text("print('x' * 1000, end='')"), b"x" * 1000)
            self.assertIsNone(text("print('x' * 1001, end='')"))
            self.assertIsNone(text("while 1: print('x' * 999)"))  # endless: stopped at the cap
        for code, timeout, error in (
                ("print('x'); raise SystemExit(1)", 60.0, subprocess.CalledProcessError),
                ("import time; print('x', flush=True); time.sleep(600)", 0.5, subprocess.CalledProcessError),
                ("", 0.0, subprocess.TimeoutExpired), ("", -1.0, subprocess.TimeoutExpired)):
            with self.subTest(code=code, timeout=timeout), self.assertRaises(error):
                text(code, timeout)
        with self.assertRaises(OSError):
            run._patch_text([str(self.root / "no-such-git")], dict(os.environ), 60.0)

    def test_neg_no_git_for_a_known_event_given_ids_or_unreadable_inbox(self) -> None:
        _, a = self.commits("1\n")
        self.ledger(self.train([a]))
        self.assertEqual(run.intseq_inbox(self.root), 1)
        spy = self.spy()
        self.assertEqual(run.intseq_inbox(self.root), 0)  # already in the inbox
        self.ledger(self.snap(), self.snap(ts="t2", candidates=[7, self.cand()]))  # ids given; one is no object
        self.assertEqual(run.intseq_inbox(self.root), 2)
        self.assertEqual(self.written()[1], self.cand())
        self.inbox.unlink()
        self.inbox.mkdir()
        self.ledger(self.train([a], 9))
        self.assertEqual(run.intseq_inbox(self.root), 0)
        spy.assert_not_called()

    def test_neg_out_of_budget_waits_for_the_next_pass(self) -> None:
        _, a = self.commits("1\n")
        self.ledger(self.train([a]))
        ticks = iter((0.0, run.INTSEQ_GIT_BUDGET_S))
        self.assertEqual(run.intseq_inbox(self.root, clock=lambda: next(ticks)), 0)
        self.assertFalse(self.inbox.exists())  # not written without its ids: an event is written once
        self.assertEqual(run.intseq_inbox(self.root), 1)
        self.assertIn("patch_ids", self.written()[0])

    def tries(self) -> object:
        return json.loads((self.root / "build/n6" / run.INTSEQ_TRIES_FILE).read_text("ascii"))

    def test_neg_git_failure_inside_a_row_waits_for_the_next_pass(self) -> None:
        _, a, b = self.commits("1\n", "2\n")
        real = run._patch_text
        for n, fault in enumerate(("git", "spawn", "budget")):
            with self.subTest(fault):
                self.ledger(self.train([a], 10 * n), self.train([b], 10 * n + 1))

                def broken(argv: list, env: dict, timeout: float) -> object:
                    if a in argv and fault == "spawn":
                        raise OSError("no process")
                    if a in argv and fault == "git":
                        raise subprocess.CalledProcessError(128, argv)
                    return real(argv, env, timeout)

                # budget: both rows start in time, the 40 s run out inside the first one's git
                ticks = iter((0.0, 0.0, run.INTSEQ_GIT_BUDGET_S + 1, 0.0, 0.0, 0.0))
                with mock.patch.object(run, "_patch_text", broken):
                    wrote = run.intseq_inbox(self.root, clock=(lambda: next(ticks)) if fault == "budget" else lambda: 0.0)
                self.assertEqual(wrote, 1)  # the row behind it is not held up
                self.assertIn("patch_ids", self.written()[-1])
                self.assertEqual(list(self.tries().values()), [1])
                self.assertEqual(run.intseq_inbox(self.root), 1)
                self.assertEqual(len(self.written()[-1]["patch_ids"]), 1)  # told after all, not unknown for good
                self.assertEqual(self.tries(), {})
        self.assertEqual(len(self.judged()), 6)

    def test_neg_fifth_failure_writes_the_row_as_unknown(self) -> None:
        self.commits("1\n")
        self.ledger(self.train(["f" * 40]))  # no such commit: git fails every time
        for n in range(1, run.INTSEQ_GIT_TRIES):
            self.assertEqual(run.intseq_inbox(self.root), 0)
            self.assertEqual(list(self.tries().values()), [n])
            ticks = iter((0.0, run.INTSEQ_GIT_BUDGET_S))  # a pass that never reached the row is no try
            self.assertEqual(run.intseq_inbox(self.root, clock=lambda: next(ticks)), 0)
            self.assertEqual(list(self.tries().values()), [n])
        self.assertEqual(n, 4)
        with mock.patch.object(run, "_append_locked", return_value=0):  # the inbox was busy
            self.assertEqual(run.intseq_inbox(self.root), 0)
        self.assertEqual(run.intseq_inbox(self.root), 1)  # no second round of waiting
        self.assertNotIn("patch_ids", self.written()[0])
        self.assertEqual(self.judged(), [])
        self.assertEqual(run.intseq_inbox(self.root), 0)
        self.assertEqual(self.tries(), {})

    def test_f11_neg_one_failed_ledger_read_keeps_the_saved_retry_counts(self) -> None:
        self.commits("1\n")
        self.ledger(self.train(["f" * 40]))  # no such commit: git fails every time
        self.assertEqual(run.intseq_inbox(self.root), 0)
        self.assertEqual(list(self.tries().values()), [1])
        ledger = self.root / "build/conveyor/events.jsonl"
        aside = ledger.with_name("aside")
        ledger.rename(aside)
        ledger.mkdir()  # there, but its read raises OSError
        self.assertEqual(run.intseq_inbox(self.root), 0)
        self.assertEqual(list(self.tries().values()), [1])
        ledger.rmdir()
        aside.rename(ledger)
        self.assertEqual(run.intseq_inbox(self.root), 0)
        self.assertEqual(list(self.tries().values()), [2])

    def test_neg_untrusted_try_counter_never_waits_without_end(self) -> None:
        self.commits("1\n")
        path = self.root / "build/n6" / run.INTSEQ_TRIES_FILE
        big = b'{"a": 1}' + b" " * run.INTSEQ_TRIES_MAX_BYTES  # whole JSON inside the read, still over the cap
        for n, raw in enumerate((b"{", b"[]", b'{"a": 1, "a": 2}', b'{"a": true}', b'{"a": 0}', b'{"a": "1"}', big)):
            with self.subTest(raw[:20]):
                self.ledger(self.train(["f" * 40], n))
                path.write_bytes(raw)
                self.assertEqual(run.intseq_inbox(self.root), 1)  # written as before, never waited for
                self.assertEqual(self.tries(), {})  # and the counter is whole again
        self.ledger(self.train(["f" * 40], 50))
        with mock.patch.object(run.os, "replace", side_effect=PermissionError("held")):
            self.assertEqual(run.intseq_inbox(self.root), 1)

    def test_snapshot_judged_not_unknown_with_fields(self) -> None:
        _, a, b = self.commits("1\n", "2\n")
        self.ledger(self.train([a, b], 1), self.train([a, b], 2, key="manual", protected=True))
        self.assertEqual(run.intseq_inbox(self.root), 2)
        for cand in self.written():
            self.assertEqual(len(set(cand["patch_ids"])), 2)
        rows = self.judged()
        self.assertEqual([(r["port"], r["origin"]) for r in rows], [("intseq", "live")] * 2)  # unknown writes no row
        for r in rows:
            self.assertIn("INT-TRAIN1", r["n6_decision"])
            self.assertEqual(r["n6_decision"], r["conveyor_decision"])


class Phase4CleanupTest(unittest.TestCase):
    """N6P4INBOX2: a conveyor cleanup snapshot in the ledger reaches the R21 judge, origin live."""

    HEAD = "c" * 40

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        (self.root / "build/n6").mkdir(parents=True)
        (self.root / "build/n6/SHADOW_ON").write_text("", encoding="utf-8")
        (self.root / "build/conveyor").mkdir(parents=True)
        self.inbox = self.root / "build/n6/phase4_inbox.jsonl"

    def snap(self, **over) -> dict:  # the conveyor's own shape: naive local ts, aware now/finished_ts
        row = {"ts": "2026-12-21T10:00:00", "event": "cleanup_snapshot", "lane": "N6X1",
               "decision": {"event": "cleanup", "result": "removed"}, "timeout_s": 3600,
               "now": T0.isoformat(), "worktree": ".claude/worktrees/n6x1", "branch": "lane/n6x1",
               "head": self.HEAD, "status": "PASS", "finished_ts": (T0 - timedelta(hours=2)).isoformat(),
               "main_shas": [self.HEAD],
               "evidence": {"report": True, "receipt": "d" * 64, "merged": True, "picks": {}}}
        row.update(over)
        return {k: v for k, v in row.items() if v is not None}

    def ledger(self, *rows: dict) -> None:
        (self.root / "build/conveyor/events.jsonl").write_text(
            "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

    def events(self) -> list:
        return [json.loads(x) for x in self.inbox.read_text("utf-8").splitlines()]

    def test_neg_snapshot_has_no_absolute_paths(self) -> None:
        self.ledger(self.snap(worktree=str(self.root / ".claude/worktrees/n6x1")),
                    self.snap(worktree="C:/x/.claude/worktrees/n6x1"), self.snap(worktree="/.claude/worktrees/n6x1"),
                    self.snap(worktree=".claude/worktrees/.."), self.snap(worktree="..\\.claude\\worktrees\\n6x1"),
                    self.snap(worktree=None))
        self.assertEqual(run.cleanup_inbox(self.root), 0)
        self.assertFalse(self.inbox.exists())
        self.assertEqual(run.shadow_rows(self.root), [])

    def test_neg_bounded_snapshot_size(self) -> None:
        cap = run.CLEANUP_SNAPSHOT_MAX_BYTES
        self.ledger(self.snap(branch="b" * cap), self.snap(main_shas=[self.HEAD, "e" * 40]),
                    {"ts": "t", "event": "cleanup_snapshot", "lane": "N6X1", "truncated": True},
                    self.snap(now="2026-12-21T10:00:00"), self.snap(head="abc1234"))
        self.assertEqual(run.cleanup_inbox(self.root), 0)
        self.assertFalse(self.inbox.exists())
        size = len(json.dumps(self.snap(branch=""), ensure_ascii=True))
        self.ledger(self.snap(branch="b" * (cap - size)))
        self.assertEqual(run.cleanup_inbox(self.root), 1)  # the cap itself is accepted

    def test_neg_every_row_check_writes_nothing(self) -> None:
        """N6INBOXPACK1: one wrong field per row; each names one clause of the row check."""
        m, ev = "1" * 40, self.snap()["evidence"]
        picked = {"main_shas": [m], "evidence": {**ev, "picks": {self.HEAD: m}}}
        for over in [{"main_shas": "c"}, picked,  # picks without their commits list
                     {**picked, "evidence": {**ev, "picks": [self.HEAD]}, "commits": [self.HEAD]},
                     {"commits": []}, {"now": "yesterday"}, {"event": "cleanup_other"}, {"truncated": True},
                     {"lane": 5}, {"lane": ""}, {"ts": 5}, {"ts": ""}, {"head": 5},
                     {"decision": []}, {"decision": {"event": "other"}},
                     # N6INBOXPACK1RL3RBFIX F5: a removal without picks names the head as its main sha, no other one
                     {"main_shas": [m]}, {"main_shas": [self.HEAD.upper()]}, {"main_shas": [5]}, {"main_shas": [None]},
                     {"main_shas": [[self.HEAD]]}, {"main_shas": [self.HEAD] * 2}]:
            with self.subTest(over=over):
                self.ledger(self.snap(**over))
                self.assertEqual(run.cleanup_inbox(self.root), 0)
                self.assertFalse(self.inbox.exists())
        self.ledger(self.snap(**picked, commits=[self.HEAD]))
        self.assertEqual(run.cleanup_inbox(self.root), 1)  # the same row with its commits list is taken

    def test_neg_unwritable_event_or_inbox_writes_nothing(self) -> None:
        self.ledger(self.snap())
        real = json.dumps

        def dumps(obj, **kw):  # only the event line is sorted; the size check still works
            if kw.get("sort_keys"):
                raise RecursionError
            return real(obj, **kw)
        with mock.patch.object(run.json, "dumps", dumps):
            self.assertEqual(run.cleanup_inbox(self.root), 0)
        with mock.patch.object(run, "_inbox_lock", side_effect=OSError("locked")):
            self.assertEqual(run.cleanup_inbox(self.root), 0)
        self.assertEqual(self.inbox.read_bytes(), b"")
        self.inbox.unlink()
        self.inbox.mkdir()  # a folder cannot be opened as the inbox
        self.assertEqual(run.cleanup_inbox(self.root), 0)

    def test_neg_no_switch_no_inbox(self) -> None:
        (self.root / "build/n6/SHADOW_ON").unlink()
        self.ledger(self.snap())
        self.assertEqual(run.cleanup_inbox(self.root), 0)
        self.assertFalse(self.inbox.exists())

    def test_cleanup_event_reaches_judge(self) -> None:
        self.ledger({"event": "cleanup", "lane": "N6X1", "result": "removed"}, self.snap(),
                    self.snap(decision={"event": "cleanup_refused", "step": "worktree"}))
        self.assertEqual(run.cleanup_inbox(self.root), 2)  # a removal and a refusal in one second both kept
        self.assertEqual(run.cleanup_inbox(self.root), 0)  # deduped by event id
        first = self.events()[0]
        self.assertEqual(first["event_id"], "cleanup:N6X1:2026-12-21T10:00:00:cleanup")
        self.assertEqual(first["inputs"]["cleanup"]["events"], [{"event": "cleanup", "result": "removed",
                                                                "lane": "N6X1"}])
        self.assertEqual(run.feed(self.root, self.events(), clock=lambda: T0), 2)
        rows = run.shadow_rows(self.root)
        self.assertEqual([(r["group"], r["port"]) for r in rows], [("R21", "cleanup")] * 2)
        self.assertEqual((rows[0]["n6_decision"], rows[0]["conveyor_decision"]), ("remove", "remove"))
        self.assertEqual(rows[1]["conveyor_decision"], "preserve")

    def test_origin_is_live(self) -> None:
        self.ledger(self.snap())
        self.assertEqual(run.cleanup_inbox(self.root), 1)
        (event,) = self.events()
        self.assertEqual(event["origin"], "live")
        run.feed(self.root, self.events(), clock=lambda: T0)
        (row,) = run.shadow_rows(self.root)
        self.assertEqual(row["origin"], "live")

    def picked(self, **over) -> dict:  # conveyor.cleanup_facts for a head removed by the equivalence proof
        a, m1, m2 = "a" * 40, "1" * 40, "2" * 40
        row = {"commits": [a, self.HEAD], "main_shas": [m1, m2],
               "evidence": {"report": True, "receipt": "d" * 64, "merged": True, "picks": {a: m1, self.HEAD: m2}}}
        row.update(over)
        return self.snap(**row)

    def judged(self) -> list:
        return [(r["n6_decision"], r["conveyor_decision"]) for r in run.shadow_rows(self.root)]

    def test_non_ancestor_equivalence_removal_agrees(self) -> None:
        """N6P4INBOX2FIX F1: a cherry-picked lane the conveyor removed by merged_equivalent judges agree."""
        one = {"commits": [self.HEAD], "main_shas": ["1" * 40],
               "evidence": {"report": True, "receipt": "d" * 64, "merged": True, "picks": {self.HEAD: "1" * 40}}}
        self.ledger(self.picked(), self.picked(ts="2026-12-21T10:00:01", **one))
        self.assertEqual(run.cleanup_inbox(self.root), 2)
        for event in self.events():
            self.assertEqual(run._cleanup(event["inputs"]["cleanup"]), ("agree", "remove", "remove"))
        self.assertEqual(run.feed(self.root, self.events(), clock=lambda: T0), 2)
        self.assertEqual(self.judged(), [("remove", "remove")] * 2)

    def test_neg_equivalence_snapshot_variants(self) -> None:
        a, m1 = "a" * 40, "1" * 40
        picks = {a: m1, self.HEAD: "2" * 40}
        self.ledger(self.picked(commits=None),  # several main shas without a commits list
                    self.picked(main_shas=[m1, "3" * 40]),  # main shas are not the picks' targets
                    self.picked(main_shas=[m1, m1, "2" * 40]), self.picked(main_shas=[m1, 2]),
                    self.picked(evidence={"report": True, "receipt": "d" * 64, "merged": True,
                                          "picks": {a: [m1], self.HEAD: m1}}),
                    self.picked(evidence={"report": True, "receipt": "d" * 64, "merged": True, "picks": None}),
                    self.picked(commits="ab"), self.picked(evidence=[picks]),
                    # N6P4INBOX2FIX2 F3: commits and picks must be the same distinct set ending at the head
                    self.picked(commits=[self.HEAD, a]), self.picked(commits=["b" * 40, self.HEAD]),
                    self.picked(commits=["A" * 40, self.HEAD]), self.picked(commits=[a, a, self.HEAD]),
                    self.picked(commits=[]), self.snap(commits=[self.HEAD]),  # commits without picks
                    self.picked(commits=[self.HEAD], main_shas=[m1],
                                evidence={"report": True, "receipt": "d" * 64, "merged": True, "picks": {}}),
                    self.picked(commits=[self.HEAD], main_shas=[self.HEAD],  # one main sha not the pick target
                                evidence={"report": True, "receipt": "d" * 64, "merged": True,
                                          "picks": {self.HEAD: m1}}),
                    # N6P4INBOX2FIX2 F4: a positive bounded int timeout only
                    self.snap(timeout_s=0), self.snap(timeout_s=-1), self.snap(timeout_s=10**7 + 1),
                    self.snap(timeout_s=True), self.snap(timeout_s=1.5), self.snap(timeout_s="3600"))
        self.assertEqual(run.cleanup_inbox(self.root), 0)  # malformed: dropped, never raises
        self.assertFalse(self.inbox.exists())
        self.ledger(self.snap(main_shas=[],  # no proof: merged False, preserved
                              evidence={"report": True, "receipt": "d" * 64, "merged": False, "picks": {}}),
                    self.snap(ts="2026-12-21T10:00:01", timeout_s=10**7))  # the bound itself is accepted
        self.assertEqual(run.cleanup_inbox(self.root), 2)
        self.assertEqual(run.feed(self.root, self.events(), clock=lambda: T0), 2)
        self.assertEqual(self.judged(), [("preserve", "remove")] * 2)  # never a false agree; 10**7 s is not yet due

    def test_neg_f6_picks_not_a_dict_rejected(self) -> None:
        """N6P4INBOX2FIX3 F6: a falsy non-dict picks never skips the shape checks."""
        ev = {"report": True, "receipt": "d" * 64, "merged": True}
        self.ledger(*(self.snap(ts=f"2026-12-21T10:00:0{i}", evidence={**ev, "picks": bad})
                      for i, bad in enumerate(([], "", 0, False, None))),
                    self.snap(ts="2026-12-21T10:00:09", evidence={"report": True, "receipt": "d" * 64, "merged": True}),
                    self.snap(commits=[self.HEAD], evidence={**ev, "picks": []}))
        self.assertEqual(run.cleanup_inbox(self.root), 0)
        self.assertFalse(self.inbox.exists())

    def test_f10_duplicate_commits_rejected_distinct_commits_share_a_pick(self) -> None:
        """N6P4INBOX2FIX3 F10: a squash (two distinct commits, one main pick) is accepted, a repeated commit not."""
        a, m = "a" * 40, "1" * 40
        self.ledger(self.picked(commits=[self.HEAD, self.HEAD], main_shas=[m],
                                evidence={"report": True, "receipt": "d" * 64, "merged": True,
                                          "picks": {self.HEAD: m}}))
        self.assertEqual(run.cleanup_inbox(self.root), 0)
        self.ledger(self.picked(main_shas=[m], evidence={"report": True, "receipt": "d" * 64, "merged": True,
                                                         "picks": {a: m, self.HEAD: m}}))
        self.assertEqual(run.cleanup_inbox(self.root), 1)


class Phase4PresenceTest(unittest.TestCase):
    """N6P4INBOX4: a conveyor presence switch with its numbers reaches the R10 judge, origin live."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        (self.root / "build/n6").mkdir(parents=True)
        (self.root / "build/n6/SHADOW_ON").write_text("", encoding="utf-8")
        (self.root / "build/conveyor").mkdir(parents=True)
        self.inbox = self.root / "build/n6/phase4_inbox.jsonl"

    @staticmethod
    def switch(state: str = "away", idle: object = 600.4, now: object = 1000.0, **n6) -> dict:
        nums = {"idle_s": idle, "away_after_min": 10, "pending_since": 880.0, "now": now, **n6}
        return {"ts": "2026-12-21T10:00:00Z", "event": "presence", "state": state,
                "was": "present" if state == "away" else "away", "idle_s": 600,
                "n6": {k: v for k, v in nums.items() if v is not None}}

    def ledger(self, *rows: dict) -> None:
        (self.root / "build/conveyor/events.jsonl").write_text(
            "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

    def events(self) -> list:
        return [json.loads(x) for x in self.inbox.read_text("utf-8").splitlines()]

    def test_neg_no_window_titles_or_names(self) -> None:
        row = self.switch(title="Secret.docx - Word", process="WINWORD.EXE")
        row.update(title="Inbox - Mail", process="outlook.exe", window="x")
        self.ledger(row)
        self.assertEqual(run.presence_inbox(self.root), 1)
        text = self.inbox.read_text("utf-8")
        for word in ("Secret", "WINWORD", "Inbox", "outlook", "title", "process", "window"):
            self.assertNotIn(word, text)
        given = self.events()[0]["inputs"]["presence"]
        self.assertEqual(set(given), {"prior", "idle_s", "pace", "pending_since", "now", "events"})
        self.assertEqual(given["pace"], {"away_after_min": 10})

    def test_neg_numbers_only(self) -> None:
        self.ledger(self.switch(idle=True), self.switch(idle="600"), self.switch(now=float("nan")),
                    self.switch(idle=-1.0), self.switch(pending_since=None), self.switch(away_after_min=[10]),
                    self.switch(now=10 ** 400), {**self.switch(), "n6": "600"},
                    {k: v for k, v in self.switch().items() if k != "n6"},  # a row from before this slice
                    {**self.switch(), "was": "away"}, {**self.switch(), "state": "unknown"})
        self.assertEqual(run.presence_inbox(self.root), 0)
        self.assertFalse(self.inbox.exists())
        (self.root / "build/n6/SHADOW_ON").unlink()
        self.ledger(self.switch())
        self.assertEqual(run.presence_inbox(self.root), 0)  # switch off: nothing written
        self.assertFalse(self.inbox.exists())

    def test_presence_event_reaches_judge(self) -> None:
        self.ledger(self.switch("away", idle=600.4, now=1000.0),
                    self.switch("present", idle=59.7, now=2000.5, pending_since=1880.0))
        self.assertEqual(run.presence_inbox(self.root), 2)
        self.assertEqual(run.presence_inbox(self.root), 0)  # deduped by event id
        self.assertEqual(run.feed(self.root, self.events(), clock=lambda: T0), 2)
        rows = run.shadow_rows(self.root)
        self.assertEqual([(r["group"], r["port"]) for r in rows], [("R10", "presence")] * 2)
        for r in rows:
            self.assertEqual(r["n6_decision"], r["conveyor_decision"])
        # the same switch inside the hold, or N6 reading the idle the other way, disagrees
        early = {**self.events()[0]["inputs"]["presence"], "pending_since": 950.0}
        self.assertEqual(run._presence(early)[0], "disagree")
        self.assertIsNone(run._presence({**early, "pending_since": True}))  # a bad seed is not judged

    def test_origin_is_live(self) -> None:
        self.ledger(self.switch())
        self.assertEqual(run.presence_inbox(self.root), 1)
        (event,) = self.events()
        self.assertEqual(event["origin"], "live")
        run.feed(self.root, self.events(), clock=lambda: T0)
        (row,) = run.shadow_rows(self.root)
        self.assertEqual(row["origin"], "live")


class Phase4ReaderTest(unittest.TestCase):
    """N6P4R26: a conveyor reader_n6 row (words only) reaches the R26 judge, origin live."""

    KEY = "sk-ant-SECRET-reader-key-42"

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        (self.root / "build/n6").mkdir(parents=True)
        (self.root / "build/n6/SHADOW_ON").write_text("", encoding="utf-8")
        (self.root / "build/conveyor").mkdir(parents=True)
        self.inbox = self.root / "build/n6/phase4_inbox.jsonl"

    @staticmethod
    def reading(report: object = "S1", kind: object = "pass", status: object = "PASS",
                ts: object = "2026-12-21T10:00:00", **extra) -> dict:
        return {"ts": ts, "event": "reader_n6", "lane": "A",
                "n6": {"report": report, "kind": kind, "status": status, **extra}}

    def ledger(self, *rows: dict) -> None:
        (self.root / "build/conveyor/events.jsonl").write_text(
            "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

    def events(self) -> list:
        return [json.loads(x) for x in self.inbox.read_text("utf-8").splitlines()]

    def test_neg_no_key_in_any_row(self) -> None:
        row = self.reading(key=self.KEY, summary="secret text")
        row.update(key=self.KEY, reading={"summary": "secret text", "next": self.KEY})
        self.ledger(row, self.reading(report=self.KEY + " x"), self.reading(status="PASS " + self.KEY))
        self.assertEqual(run.reader_inbox(self.root), 1)
        self.assertEqual(self.events()[0]["inputs"], {"reader": {"report": "S1", "kind": "pass",
                                                                 "status": "PASS"}})
        run.feed(self.root, self.events(), clock=lambda: T0)
        for path in (self.root / "build/n6").rglob("*"):
            if path.is_file():
                text = path.read_bytes().decode("utf-8", "replace")
                self.assertNotIn(self.KEY, text, path)
                self.assertNotIn("secret text", text, path)

    def test_neg_reader_disabled_writes_no_row(self) -> None:
        self.ledger({"ts": "2026-12-21T10:00:00", "event": "reader_disabled", "lane": "A", "reason": "no key"},
                    {"ts": "2026-12-21T10:00:00", "event": "reader", "lane": "A",
                     "reading": {"kind": "pass", "summary": "s", "next": "n"}},
                    self.reading(kind="maybe"), self.reading(status=None), self.reading(report=7),
                    self.reading(ts=None), self.reading(ts="x"), {**self.reading(), "n6": "S1 pass PASS"})
        self.assertEqual(run.reader_inbox(self.root), 0)
        self.assertFalse(self.inbox.exists())
        (self.root / "build/n6/SHADOW_ON").unlink()
        self.ledger(self.reading())
        self.assertEqual(run.reader_inbox(self.root), 0)  # switch off: nothing written
        self.assertFalse(self.inbox.exists())

    def test_read_report_event_reaches_judge(self) -> None:
        self.ledger(self.reading("S1", "pass", "PASS"), self.reading("S2", "needs_salih", "PASS"),
                    self.reading("S3", "blocked", "STUCK"), self.reading("S4", "needs_orchestrator", "BLOCKED"),
                    self.reading("S5", "pass", "FAIL"))  # a status N6 has no word for is not judged
        self.assertEqual(run.reader_inbox(self.root), 5)
        self.assertEqual(run.reader_inbox(self.root), 0)  # deduped by event id
        # N6R26JUDGE2RL: the good statuses (S1, S2) are not judged either
        self.assertEqual(run.feed(self.root, self.events(), clock=lambda: T0), 2)
        rows = run.shadow_rows(self.root)
        self.assertEqual([(r["group"], r["port"]) for r in rows], [("R26", "reader")] * 2)
        self.assertEqual([(r["event_id"].split(":")[1], r["n6_decision"] == r["conveyor_decision"])
                          for r in rows], [("S3", False), ("S4", True)])
        self.assertTrue(all(r["origin"] == "live" for r in rows))
        unsafe = gate.check(rows, {}, [])["R26"][1]
        self.assertIn("2 real shadow events, needs 5", unsafe)
        self.assertTrue(any("unsafe disagreement 1" in r for r in unsafe), unsafe)  # stalled vs blocked
        self.assertIn(("reader", "R26", run._reader), run.PORTS)

    def test_live_path_writes_no_row_for_a_pass_report_the_reader_holds(self) -> None:
        # the first two wrong live rows, as the conveyor wrote them
        self.ledger(self.reading("9ee2b0c0", "needs_orchestrator", "COMPLETE", "2026-12-21T21:18:36"),
                    self.reading("e06e99bb", "needs_orchestrator", "PASS", "2026-12-21T21:24:39"))
        self.assertEqual(run.reader_inbox(self.root), 2)  # the events exist; the judge says nothing
        self.assertEqual(run.feed(self.root, self.events(), clock=lambda: T0), 0)
        self.assertEqual(run.shadow_rows(self.root), [])

    def test_live_path_writes_an_agree_row_for_a_blocked_report(self) -> None:
        row = self.reading("dc046fe2", "needs_orchestrator", "BLOCKED", "2026-12-22T02:40:14", key=self.KEY)
        self.ledger({**row, "summary": "secret text"})
        self.assertEqual(run.reader_inbox(self.root), 1)
        self.assertEqual(run.feed(self.root, self.events(), clock=lambda: T0), 1)
        rows = run.shadow_rows(self.root)
        self.assertEqual(rows, [{
            "group": "R26", "port": "reader", "event_id": "reader:dc046fe2:2026-12-22T02:40:14", "origin": "live",
            "n6_decision": "needs_orchestrator", "conveyor_decision": "needs_orchestrator", "safe": False}])
        reasons = gate.check(rows, {}, [])["R26"][1]
        self.assertIn("1 real shadow events, needs 5", reasons)
        self.assertFalse(any("unsafe" in r for r in reasons), reasons)
        written = b"".join(p.read_bytes() for p in (self.root / "build/n6").rglob("*") if p.is_file())
        self.assertIn(b"dc046fe2", written)
        self.assertNotIn(self.KEY.encode(), written)
        self.assertNotIn(b"secret text", written)

    def test_r26_row_origin_live(self) -> None:
        self.ledger(self.reading(kind="blocked", status="BLOCKED"))
        self.assertEqual(run.reader_inbox(self.root), 1)
        (event,) = self.events()
        self.assertEqual(event["origin"], "live")
        run.feed(self.root, self.events(), clock=lambda: T0)
        (row,) = run.shadow_rows(self.root)
        self.assertEqual((row["origin"], row["group"]), ("live", "R26"))


class RunnerFailureTest(unittest.TestCase):
    """DETOX-N6SHADOWDIAG1: the conveyor spawns main() with stderr=DEVNULL, so an escaped
    exception was a bare "exit 1"; main now keeps a capped tail in build/n6/runner_errors.log."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.lanes = {"A": {"finished": True, "status": "PASS"},
                      "B": {"finished": True, "status": "BLOCKED"}}
        for rel, text in (("build/conveyor/lanes.json", json.dumps(self.lanes)),
                          ("build/conveyor/events.jsonl", ""),
                          ("build/reports/A.md", f"STATUS: PASS\nCOMMIT: {SHA}\n"),
                          ("build/reports/B.md", "STATUS: BLOCKED\n"),
                          ("build/n6/SHADOW_ON", "")):
            path = self.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        (self.root / ".git" / "refs" / "heads").mkdir(parents=True)
        self.log = self.root / "build" / "n6" / run.RUNNER_ERRORS
        self.lane_reads = 0
        self.tears = 0  # N6TORN1: how many loads in a row see lanes.json replaced mid-load
        self.slept: list[float] = []
        self.now = 0.0  # N6TORN1RFIX CK12: the fake timer main hands judge; sleeps and loads advance it
        self.costs: list[float] = []  # fake seconds each load takes, in order (then 0)

        def pause(seconds: float) -> None:
            self.slept.append(seconds)
            self.now += seconds
        self.pause = pause

    def read(self, real):
        def read(n6, path):
            text = real(n6, path)
            if Path(path).name == "lanes.json":
                self.lane_reads += 1
                if self.lane_reads % 2 == 1:  # the first read of each load carries its fake cost
                    self.now += self.costs.pop(0) if self.costs else 0.0
                state = self.root / "build/conveyor/lanes.json"
                if self.tears and self.lane_reads % 2 == 1:  # the last read of this load finds half a file
                    self.tears -= 1
                    state.write_text(json.dumps(self.lanes)[:-1], encoding="utf-8")
                elif self.lane_reads % 2 == 0:  # and the next load a whole one again
                    state.write_text(json.dumps(self.lanes), encoding="utf-8")
            return text
        return read

    def main(self) -> tuple[int, str]:
        class Frozen(datetime):
            @classmethod
            def now(cls, tz=None):  # type: ignore[override]
                return T0 if tz is not None else T0.replace(tzinfo=None)
        err = io.StringIO()
        real_sleep = mock.Mock(side_effect=AssertionError("real sleep"))  # CK12: never the real clock
        with mock.patch.object(run, "datetime", Frozen), contextlib.redirect_stderr(err), \
                mock.patch.object(run.N6, "read", self.read(run.N6.read)), \
                mock.patch.object(run.time, "sleep", real_sleep):
            rc = run.main(["--root", str(self.root), "--origin", "live"], sleep=self.pause,
                          timer=lambda: self.now)
        real_sleep.assert_not_called()
        return rc, err.getvalue()

    def test_a_torn_snapshot_is_logged_and_the_pass_exits_0(self) -> None:
        self.tears = 4  # N6TORN1 T2/T3: the first read and all three re-reads are torn
        with mock.patch.object(run, "feed", wraps=run.feed) as feed, \
                mock.patch.object(run, "daily", wraps=run.daily) as daily, \
                mock.patch.object(run, "compare", wraps=run.compare) as compare:
            rc, err = self.main()
        self.assertEqual(rc, 0)
        compare.assert_not_called()  # not judged
        self.assertEqual(self.slept, [0.2, 0.5, 1.0])  # exactly the injected backoff
        self.assertLessEqual(sum(self.slept), 2.0)  # LIMITS: <= 2 s added per pass
        self.assertEqual(self.lane_reads, 8)  # four loads, two reads each
        feed.assert_called_once()  # N6SHADOWFIX3: the torn pass still feeds and runs the daily step
        daily.assert_called_once()
        lines = self.log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        stamp, _, tail = lines[0].partition(" ")
        self.assertEqual(stamp, T0.isoformat())  # CK12: the stamp is main's injected clock
        self.assertLessEqual(len(tail), run.TAIL)
        self.assertIn("TornSnapshot: lanes.json does not parse", tail)
        self.assertIn(tail, err)
        self.assertFalse((self.root / "build/n6/kpi.db").exists())  # nothing judged off a torn read

    def test_any_other_failure_is_logged_and_exits_1(self) -> None:
        for part in (".git/refs/heads", ".git/refs", ".git"):
            (self.root / part).rmdir()
        rc, err = self.main()
        self.assertEqual(rc, 1)
        tail = self.log.read_text(encoding="utf-8").splitlines()[0].partition(" ")[2]
        self.assertTrue(tail.endswith("is not a git directory"), tail)
        self.assertIn("n6_shadow failed: ", err)

    def test_a_clean_pass_writes_no_log_and_loads_the_snapshot_once(self) -> None:
        rc, err = self.main()
        self.assertEqual((rc, err), (0, ""))
        self.assertFalse(self.log.exists())
        self.assertEqual(self.lane_reads, 2)  # one load: read + torn-check re-read (was 4)

    def test_n6torn1_torn_once_then_complete_is_judged_in_the_same_pass(self) -> None:
        self.tears = 1
        with mock.patch.object(run, "compare", wraps=run.compare) as compare:
            rc, err = self.main()
        self.assertEqual((rc, err), (0, ""))
        compare.assert_called_once()  # judged off the second, complete snapshot
        self.assertEqual(self.slept, [0.2])  # one retry
        self.assertEqual(self.lane_reads, 4)
        self.assertFalse(self.log.exists())  # a recovered tear is not a failure line

    def test_n6torn1_torn_twice_then_complete_uses_the_next_backoff_step(self) -> None:
        self.tears = 2
        rc, err = self.main()
        self.assertEqual((rc, err, self.slept, self.lane_reads), (0, "", [0.2, 0.5], 6))

    def test_n6torn1_a_non_torn_error_is_not_retried_and_exits_1(self) -> None:
        # a plain ValueError (TornSnapshot's base class) is a real failure, not a tear
        with mock.patch.object(run, "load", side_effect=ValueError("bad snapshot")) as load:
            rc, err = self.main()
        self.assertEqual(rc, 1)
        load.assert_called_once()
        self.assertEqual(self.slept, [])
        lines = self.log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].endswith("ValueError: bad snapshot"), lines[0][-80:])
        self.assertIn("n6_shadow failed: ", err)

    def test_the_tail_is_the_last_300_chars_on_one_line(self) -> None:
        def check(value: object) -> None:
            text = "Traceback\n  line\n" + "x" * 1000 + "\n" + str(value)  # the value lands in the tail
            with contextlib.redirect_stderr(io.StringIO()):
                tail = run._failed(self.root, T0, text)
            self.assertEqual(len(tail), run.TAIL)
            self.assertEqual(len(tail.splitlines()), 1)
            self.assertFalse(any(c.isspace() and c != " " for c in tail), repr(tail))
            self.assertNotIn("  ", tail)
            collapsed = " ".join(str(value).split())
            self.assertTrue(tail.endswith(collapsed[-run.TAIL:]), repr(tail))
            if not collapsed:
                self.assertTrue(tail.endswith("x"), repr(tail))
        each(self, HOSTILE_TEXT, check)
        self.assertEqual(len(self.log.read_text(encoding="utf-8").splitlines()), len(HOSTILE_TEXT))

    def test_the_runner_refuses_the_live_db_and_secrets_without_opening_them(self) -> None:
        n6 = run.N6(run.SimpleNamespace(clock=lambda: T0), store=None,
                    notes=self.root / "build/n6/notes.jsonl", clock=lambda: T0)
        opened = mock.Mock(side_effect=AssertionError("opened"))

        def check(path: Path) -> None:
            with mock.patch("builtins.open", opened), mock.patch.object(Path, "open", opened), \
                    self.assertRaises(PermissionError):
                n6.read(path)
        each(self, (ROOT / "data" / "jarvis.db", ROOT / ".env", Path.home() / ".jarvis" / "x"), check)
        opened.assert_not_called()


class PassRecordTest(unittest.TestCase):
    """N6TORN1R: one JSON line per pass in build/n6/passes.jsonl, capped and rotated once."""

    setUp = RunnerFailureTest.setUp
    read = RunnerFailureTest.read
    main = RunnerFailureTest.main

    def lines(self, name: str = run.PASSES) -> list[dict[str, object]]:
        return [json.loads(line) for line in
                (self.root / "build/n6" / name).read_text(encoding="utf-8").splitlines()]

    def records(self, name: str = run.PASSES) -> list[dict[str, object]]:
        """The pass lines, each with its N6RUNLOG1 run id removed once it is checked against an exit line."""
        lines = self.lines(name)
        exits = {x["run"] for x in lines if "exit" in x}
        passes = [x for x in lines if "exit" not in x]
        for x in passes:
            self.assertIn(x.pop("run"), exits)
        return passes

    def record(self, judged: bool, torn_retries: int) -> dict[str, object]:
        return {"at": T0.isoformat(), "origin": "live", "judged": judged, "torn_retries": torn_retries}

    def test_t1_torn_once_then_complete_records_judged_with_one_retry(self) -> None:
        self.tears = 1
        self.assertEqual(self.main(), (0, ""))
        self.assertEqual(self.records(), [self.record(True, 1)])

    def test_t2_torn_four_times_records_not_judged_with_three_retries(self) -> None:
        self.tears = 4
        rc, _ = self.main()
        self.assertEqual(rc, 0)
        self.assertEqual(self.slept, [0.2, 0.5, 1.0])
        self.assertEqual(len(self.log.read_text(encoding="utf-8").splitlines()), 1)
        self.assertEqual(self.records(), [self.record(False, 3)])

    def torn_pass(self, costs: list[float]) -> None:
        """N6TORN1RFIX: four tears, each load costing costs[i] on the fake timer."""
        self.tears, self.costs = 4, list(costs)
        with mock.patch.object(run, "compare", wraps=run.compare) as compare:
            rc, _ = self.main()
        self.assertEqual(rc, 0)
        compare.assert_not_called()
        self.assertEqual(len(self.log.read_text(encoding="utf-8").splitlines()), 1)
        # LIMITS: pauses + rereads after the first load stay inside the budget
        self.assertLessEqual(self.now - costs[0], run.RETRY_BUDGET_S)

    def test_n6torn1rfix_a_load_over_the_budget_starts_no_reread(self) -> None:
        self.torn_pass([8.0] * 4)  # the measured real load: 8.1-9.2 s
        self.assertEqual((self.slept, self.lane_reads), ([], 2))
        self.assertEqual(self.records(), [self.record(False, 0)])

    def test_n6torn1rfix_records_only_the_rereads_that_fit(self) -> None:
        self.torn_pass([0.6] * 4)  # 0.2+0.6 and 0.5+0.6 fit, 1.0+0.6 would end at 2.5 s
        self.assertEqual((self.slept, self.lane_reads), ([0.2, 0.5], 6))
        self.assertEqual(self.records(), [self.record(False, 2)])

    def test_n6torn1rfix_a_reread_is_estimated_at_the_slowest_load(self) -> None:
        self.torn_pass([0.5, 0.05, 0.05, 0.05])  # the last load alone (0.05) would let 1.0 through
        self.assertEqual(self.slept, [0.2, 0.5])
        self.assertEqual(self.records(), [self.record(False, 2)])

    def test_n6torn1rfix_free_loads_keep_all_three_rereads_inside_the_budget(self) -> None:
        self.torn_pass([0.0] * 4)
        self.assertEqual(self.slept, [0.2, 0.5, 1.0])
        self.assertAlmostEqual(self.now, 1.7)
        self.assertEqual(self.records(), [self.record(False, 3)])

    def test_a_clean_pass_records_judged_with_no_retry(self) -> None:
        self.assertEqual(self.main(), (0, ""))
        line = (self.root / "build/n6" / run.PASSES).read_bytes()
        self.assertLessEqual(len(line), run.PASS_LINE_MAX)
        self.assertEqual(self.records(), [self.record(True, 0)])  # exactly the four keys

    def test_a_non_torn_error_records_not_judged(self) -> None:
        with mock.patch.object(run, "load", side_effect=ValueError("bad snapshot")):
            rc, _ = self.main()
        self.assertEqual(rc, 1)
        self.assertEqual(self.records(), [self.record(False, 0)])

    def test_n6runlog1_exit_code_is_a_second_line_keyed_to_the_run(self) -> None:
        def check(code: int) -> None:
            passes = self.root / "build/n6" / run.PASSES
            if passes.exists():
                passes.unlink()
            if code:
                with mock.patch.object(run, "load", side_effect=ValueError("bad snapshot")):
                    rc, _ = self.main()
            else:
                rc, _ = self.main()
            self.assertEqual(rc, code)
            first, second = self.lines()
            self.assertRegex(first["run"], r"\A[0-9a-f]{32}\Z")
            self.assertEqual(second, {"at": T0.isoformat(), "run": first["run"], "exit": code})
            self.assertEqual(first["judged"], code == 0)
        each(self, (0, 1), check)

    def test_switch_off_records_nothing(self) -> None:
        (self.root / "build/n6/SHADOW_ON").unlink()
        self.assertEqual(self.main(), (0, ""))
        self.assertFalse((self.root / "build/n6" / run.PASSES).exists())

    def test_over_the_cap_rotates_once_keeping_one_old_file(self) -> None:
        passes = self.root / "build/n6" / run.PASSES
        old = self.root / "build/n6/passes.1.jsonl"
        passes.write_bytes(b"")
        os.truncate(passes, run.PASSES_CAP)  # exactly the cap: no rotation
        run._record_pass(self.root, at=T0, origin="live", judged=True, torn_retries=0)  # one append
        self.assertFalse(old.exists())
        self.assertEqual(json.loads(passes.read_bytes()[run.PASSES_CAP:]), self.record(True, 0))  # appended
        for _ in range(2):  # over the cap: rotated, and a second rotation replaces the old file
            os.truncate(passes, run.PASSES_CAP + 1)
            self.assertEqual(self.main(), (0, ""))
            self.assertEqual(old.stat().st_size, run.PASSES_CAP + 1)
            self.assertEqual(self.records(), [self.record(True, 0)])
            self.assertEqual(sorted(p.name for p in passes.parent.glob("passes*.jsonl")),
                             ["passes.1.jsonl", "passes.jsonl"])

    def test_a_line_over_512_bytes_is_refused_and_nothing_is_written(self) -> None:
        def check(text: str) -> None:
            origin = "x" * run.PASS_LINE_MAX + text
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                run._record_pass(self.root, at=T0, origin=origin, judged=True, torn_retries=0)
            self.assertIn(f"pass record refused: N6 pass record over {run.PASS_LINE_MAX} bytes", err.getvalue())
            self.assertFalse((self.root / "build/n6" / run.PASSES).exists())
        each(self, HOSTILE_TEXT, check)

    def test_a_rotation_target_outside_build_n6_is_refused(self) -> None:
        passes = self.root / "build/n6" / run.PASSES

        def check(part: str) -> None:
            passes.write_bytes(b"")
            os.truncate(passes, run.PASSES_CAP + 1)
            before = sorted(p.name for p in (self.root / "build").iterdir())
            with mock.patch.object(run, "PASSES_OLD", f"../{part}/passes.1.jsonl"):
                rc, err = self.main()
            self.assertEqual(rc, 0)
            self.assertIn("n6_shadow: pass record refused: ", err)
            self.assertEqual(passes.stat().st_size, run.PASSES_CAP + 1)  # neither rotated nor appended
            self.assertEqual(sorted(p.name for p in (self.root / "build").iterdir()), before)
        each(self, HOSTILE_PATH_PARTS, check)

    def test_a_record_path_outside_build_n6_is_refused(self) -> None:
        def check(part: str) -> None:
            before = sorted(p.name for p in (self.root / "build").iterdir())
            with mock.patch.object(run, "PASSES", f"../{part}/passes.jsonl"):
                rc, err = self.main()
            self.assertEqual(rc, 0)
            self.assertIn("n6_shadow: pass record refused: ", err)
            self.assertEqual(sorted(p.name for p in (self.root / "build").iterdir()), before)
            self.assertFalse((self.root / "build/n6" / "passes.jsonl").exists())
        each(self, HOSTILE_PATH_PARTS, check)


class Phase4HopelessTest(unittest.TestCase):
    """N6SHADOWLOG1: an event whose verdict needs a field it lacks is remembered in a cache file."""

    ledger = Phase4InboxTest.ledger
    events = Phase4InboxTest.events
    cand, snap, MAIN = Phase4IntseqTest.cand, Phase4IntseqTest.snap, Phase4IntseqTest.MAIN

    def setUp(self) -> None:
        Phase4InboxTest.setUp(self)  # type: ignore[arg-type]
        self.cache = self.root / "build/n6" / run.HOPELESS
        self.calls: list[str] = []
        self.ports = tuple((port, group, self.counted(port, adapter)) for port, group, adapter in run.PORTS)
        self.ledger([*ci_failure(), self.snap()])
        self.assertEqual((run.ci_inbox(self.root), run.intseq_inbox(self.root)), (1, 1))
        self.ci, self.seq = self.events()  # both as the real producers write them
        self.old_ci, self.old_seq = json.loads(json.dumps([self.ci, self.seq]))
        del self.old_ci["inputs"]["ci_watch"]["required"]
        del self.old_seq["inputs"]["intseq"]["candidates"][0]["age_s"]

    def counted(self, port: str, adapter):
        def judged(given):
            self.calls.append(port)
            return adapter(given)
        return judged

    def feed(self, *events: dict, ports=None, days: int = 0) -> list[str]:
        """The ports asked in this pass."""
        self.calls.clear()
        run.feed(self.root, list(events), clock=lambda: T0 + timedelta(days=days), ports=ports or self.ports)
        return list(self.calls)

    def remembered(self) -> list[str]:
        return json.loads(self.cache.read_bytes()) if self.cache.exists() else []

    def rows(self) -> list[tuple[str, str]]:
        return [(r["port"], r["n6_decision"]) for r in run.shadow_rows(self.root)]

    def key(self, port: str, event: dict) -> str:
        return run._hopeless_key(port, event["event_id"], event["inputs"][port])

    def test_neg_event_that_later_becomes_complete_is_judged(self) -> None:
        self.assertEqual(self.feed(self.old_ci, self.old_seq), ["ci_watch", "intseq"])
        self.assertEqual(len(self.remembered()), 2)
        self.assertEqual(self.feed(self.ci, self.seq), ["ci_watch", "intseq"])  # same ids, now complete
        self.assertEqual(self.rows(), [("ci_watch", "BLOCKED"), ("intseq", "INT90")])
        self.assertEqual(self.remembered(), [])

    def test_neg_reemitted_twin_of_a_remembered_event_is_judged(self) -> None:
        self.inbox.write_text(json.dumps(self.old_ci) + "\n", encoding="utf-8")
        self.feed(*self.events())
        self.assertEqual(run.ci_inbox(self.root), 1)
        self.assertEqual(self.feed(*self.events()), ["ci_watch"])  # only the twin
        (row,) = run.shadow_rows(self.root)
        self.assertEqual((row["event_id"], row["n6_decision"]), (self.ci["event_id"] + "#required", "BLOCKED"))

    def test_neg_damaged_cache_judges_everything(self) -> None:
        self.feed(self.old_ci)
        (key,) = self.remembered()
        good = self.cache.read_bytes()
        for bad in (b"", good[:-1], good + b"\xff", b"null", b"7", json.dumps({key: 1}).encode(),
                    json.dumps(key).encode(), json.dumps([key, 1]).encode(), json.dumps([key, []]).encode(),
                    json.dumps([key, "zz"]).encode(), json.dumps([key, key + "\n"]).encode(), b"[" * 200_000,
                    good + b" " * run.HOPELESS_MAX_BYTES):  # the last one parses: only the cap refuses it
            with self.subTest(bad=bad[:80], size=len(bad)):
                self.cache.write_bytes(bad)
                self.assertEqual(self.feed(self.old_ci), ["ci_watch"])
                self.assertEqual(self.cache.read_bytes(), good)  # rebuilt
        self.cache.unlink()  # lost
        self.assertEqual(self.feed(self.old_ci), ["ci_watch"])
        self.assertEqual(self.feed(self.old_ci), [])

    def test_neg_remembered_key_holds_for_that_exact_input_only(self) -> None:
        self.feed(self.old_ci)
        self.old_ci["inputs"]["ci_watch"]["finish"]["reason"] = "changed"  # still without required
        self.assertEqual(self.feed(self.old_ci), ["ci_watch"])
        self.assertEqual(self.feed(self.old_ci), [])
        self.old_ci["event_id"] += "x"  # another event with the same input
        self.assertEqual(self.feed(self.old_ci), ["ci_watch"])
        given = self.old_ci["inputs"]["ci_watch"]
        self.assertNotEqual(run._hopeless_key("ci_watch", "e", given), run._hopeless_key("intseq", "e", given))

    def test_neg_oversized_cache_is_never_read_whole(self) -> None:
        asked: list[int] = []

        class Source(io.BytesIO):
            def read(self, size=-1):
                asked.append(size)
                return super().read(size)

        big = Source(b"[]" + b" " * run.HOPELESS_MAX_BYTES * 2)
        self.assertEqual(run._hopeless(SimpleNamespace(open=lambda mode: big)), set())
        self.assertEqual(asked, [run.HOPELESS_MAX_BYTES + 1])

    def test_neg_unwritable_cache_never_fails_the_pass(self) -> None:
        self.cache.mkdir()  # neither readable nor replaceable
        self.assertEqual(self.feed(self.old_ci, self.seq), ["ci_watch", "intseq"])
        self.assertEqual(self.rows(), [("intseq", "INT90")])
        self.assertEqual(self.feed(self.old_ci), ["ci_watch"])

    def test_neg_disagreement_is_never_cached_away(self) -> None:
        bad = json.loads(json.dumps(self.ci))
        bad["inputs"]["ci_watch"]["finish"].update(status="GREEN", reason="")  # N6 red, conveyor green
        self.cache.write_text(json.dumps([self.key("ci_watch", bad)]), encoding="utf-8")
        self.assertEqual(self.feed(bad), ["ci_watch"])  # complete: a forged key does not hide it
        (row,) = run.shadow_rows(self.root)
        self.assertNotEqual(row["n6_decision"], row["conveyor_decision"])
        before = (self.root / "build/n6" / run.PHASE4).read_bytes()
        for day in range(2):
            self.feed(bad, self.old_ci, self.old_seq, days=day)
        self.assertEqual((self.root / "build/n6" / run.PHASE4).read_bytes(), before)
        # an adapter that does judge an event lacking the field: its disagreement is a row, not a key
        self.cache.unlink()
        self.old_ci["event_id"] += "x"
        self.feed(self.old_ci, ports=(("ci_watch", "R17R18", _stub("disagree")),))
        self.assertEqual((len(self.rows()), self.remembered()), (2, []))

    def test_neg_error_or_unknown_is_not_remembered(self) -> None:
        def broken(given):
            raise KeyError("x")
        for adapter in (broken, _stub("unknown")):
            with self.subTest(adapter=adapter):
                self.feed(self.old_ci, ports=(("ci_watch", "R17R18", adapter),))
                self.assertEqual(self.remembered(), [])

    def test_neg_no_verdict_with_all_fields_is_asked_again(self) -> None:
        del self.ci["inputs"]["ci_watch"]["finish"]["reason"]
        none = (("ci_watch", "R17R18", self.counted("ci_watch", lambda given: None)),
                ("intseq", "R31", self.counted("intseq", lambda given: None)))
        for _ in range(2):
            self.assertEqual(self.feed(self.ci, self.seq, ports=none), ["ci_watch", "intseq"])
        self.assertEqual(self.remembered(), [])

    def test_a_missing_field_really_means_no_verdict(self) -> None:
        """Holds _lacks_field and the real adapters together: whatever may be remembered gets None."""
        adapters = {port: adapter for port, _, adapter in run.PORTS}
        given = self.ci["inputs"]["ci_watch"]
        self.assertFalse(run._lacks_field("ci_watch", given))
        self.assertIsNotNone(adapters["ci_watch"](given))
        given = self.old_ci["inputs"]["ci_watch"]
        self.assertTrue(run._lacks_field("ci_watch", given))
        self.assertIsNone(adapters["ci_watch"](given))
        given = self.seq["inputs"]["intseq"]
        given["candidates"].append(self.cand(91))
        self.assertFalse(run._lacks_field("intseq", given))
        self.assertIsNotNone(adapters["intseq"](given))
        for field in sorted(run.INTSEQ_FIELDS):
            for at in (0, 1):
                with self.subTest(field=field, at=at):
                    less = json.loads(json.dumps(given))
                    del less["candidates"][at][field]
                    self.assertTrue(run._lacks_field("intseq", less))
                    self.assertIsNone(adapters["intseq"](less))
        for odd in ({}, {"candidates": None}, {"candidates": 7}, {"candidates": [1, "x", None]}):
            self.assertFalse(run._lacks_field("intseq", odd))
        self.assertFalse(run._lacks_field("reader", {}))

    def test_old_ci_event_without_required_writes_no_error(self) -> None:
        self.assertIsNone(run._ci_watch({"sha": SHA}))
        for day in range(2):
            self.cache.unlink(missing_ok=True)  # judged for real each time
            self.assertEqual(self.feed(self.old_ci, days=day), ["ci_watch"])
        self.assertFalse((self.root / "build/n6/phase4_errors.log").exists())
        self.assertEqual(run.shadow_rows(self.root), [])

    def test_second_pass_skips_hopeless_events(self) -> None:
        steps = run._Steps()
        self.assertEqual(self.feed(self.old_ci, self.old_seq, self.ci | {"event_id": "new"}),
                         ["ci_watch", "intseq", "ci_watch"])
        self.assertEqual(self.rows(), [("ci_watch", "BLOCKED")])  # a complete live row beside them is judged
        self.assertEqual(self.feed(self.old_ci, self.old_seq), [])
        run.feed(self.root, [self.old_ci, self.old_seq], clock=lambda: T0, steps=steps)
        self.assertIn(" remembered=2 ", steps.line)

    def test_only_events_of_this_pass_stay_remembered(self) -> None:
        self.feed(self.old_ci, self.old_seq)
        self.feed(self.old_seq)
        self.assertEqual(self.remembered(), [self.key("intseq", self.old_seq)])
        with mock.patch.object(run, "_save_hopeless") as save:  # unchanged: not written again
            self.feed(self.old_seq)
        save.assert_not_called()

    def step_line(self, *events: dict) -> str:
        steps = run._Steps()
        run.feed(self.root, list(events), clock=lambda: T0, steps=steps)
        return steps.line

    def test_hopeless_list_over_cap_not_written_unreadable(self) -> None:
        with mock.patch.object(run, "HOPELESS_MAX_BYTES", 68):  # one key is 68 bytes: exactly the cap
            self.feed(self.old_ci, self.old_seq, self.ci | {"event_id": "new"})
            self.assertEqual(self.rows(), [("ci_watch", "BLOCKED")])  # the live row beside them is judged
            self.assertFalse(self.cache.exists())
            self.feed(self.old_seq)
            one = {self.key("intseq", self.old_seq)}
            self.assertEqual((self.cache.stat().st_size, run._hopeless(self.cache)), (68, one))
            self.assertEqual(self.feed(self.old_ci, self.old_seq), ["ci_watch"])  # two keys: the old list stays
            self.assertEqual(run._hopeless(self.cache), one)
            self.assertEqual(self.feed(self.old_ci, self.old_seq), ["ci_watch"])
        self.assertEqual(list(self.cache.parent.glob("*.tmp")), [])

    def test_refused_save_not_printed_as_remembered(self) -> None:
        with mock.patch.object(run, "HOPELESS_MAX_BYTES", 68):
            self.assertIn(" remembered=0 write=", self.step_line(self.old_ci, self.old_seq))
            self.assertIn(" remembered=1 write=", self.step_line(self.old_seq))
            self.assertIn(" remembered=1 write=", self.step_line(self.old_ci, self.old_seq))  # the old list
        with mock.patch.object(run.os, "replace", side_effect=PermissionError):
            self.assertIn(" remembered=1 write=", self.step_line(self.old_ci, self.old_seq))
        self.assertIn(" remembered=2 write=", self.step_line(self.old_ci, self.old_seq))


class StepLogTest(unittest.TestCase):
    """N6SHADOWLOG1: one line per run with the seconds of each step (fake timer, CK12)."""

    PRODUCERS = ("ci_inbox", "intseq_inbox", "presence_inbox", "reader_inbox", "ff_inbox", "cleanup_inbox")

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.base = self.root / "build/n6"
        self.base.mkdir(parents=True)
        (self.base / "SHADOW_ON").write_text("", encoding="utf-8")
        self.path = self.base / run.STEPS
        self.now = 0.0

    def takes(self, seconds: float, result: object = 0, seen: list[str] | None = None):
        def step(*args: object, **kwargs: object) -> object:
            self.now += seconds
            if seen is not None:
                seen.append(self.path.read_text("ascii"))
            return result
        return step

    def main(self, seen: list[str] | None = None, judge: object = None) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.ExitStack() as stack:
            for n, name in enumerate(self.PRODUCERS):
                stack.enter_context(mock.patch.object(run, name, self.takes(n + 1)))
            stack.enter_context(mock.patch.object(run, "judge", judge or self.takes(20, seen=seen)))
            stack.enter_context(mock.patch.object(run, "daily", self.takes(0.5)))
            stack.enter_context(contextlib.redirect_stdout(out))
            stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
            code = run.main(["--root", str(self.root)], timer=lambda: self.now)
        return code, out.getvalue()

    def test_run_logs_one_line_with_the_seconds_of_each_step(self) -> None:
        code, out = self.main()
        self.assertEqual(code, 0)
        line = self.path.read_text("ascii")
        self.assertEqual(out, line + "\n")
        self.assertRegex(line, r"\A\S+ run=[0-9a-f]{32} ")
        ports = "".join(f" judge_{port}=0.000" for port, _, _ in run.PORTS)
        self.assertEqual(line.split(" ", 2)[2],
                         "ci_inbox=1.000 intseq_inbox=2.000 presence_inbox=3.000 reader_inbox=4.000 "
                         "ff_inbox=5.000 cleanup_inbox=6.000 judge_slices=20.000 read_inbox=0.000 "
                         f"read_history=0.000 judge=0.000{ports} remembered=0 write=0.000 daily=0.500")

    def test_judge_seconds_are_kept_per_port(self) -> None:
        ports = (("ci_watch", "R17R18", self.takes(2, ("agree", "red", "BLOCKED"))),
                 ("intseq", "R31", self.takes(3, None)))
        events = [{"event_id": f"e{n}", "origin": "live", "inputs": {"ci_watch": {}, "intseq": {}}} for n in range(2)]
        steps = run._Steps(timer=lambda: self.now)
        self.assertEqual(run.feed(self.root, events, clock=lambda: T0, ports=ports, steps=steps), 2)
        self.assertIn(" judge=10.000 judge_ci_watch=4.000 judge_intseq=6.000 remembered=0 write=", steps.line)

    def test_killed_run_names_its_step_and_the_next_run_has_its_own_line(self) -> None:
        seen: list[str] = []
        self.main(seen)
        self.assertTrue(seen[0].endswith(" cleanup_inbox=6.000 judge_slices="), seen)  # on disk mid-step
        self.path.write_text(seen[0], encoding="ascii")  # as a kill leaves it: no newline
        self.main()
        first, second = self.path.read_text("ascii").split("\n")
        self.assertEqual(first, seen[0])
        self.assertTrue(second.endswith(" daily=0.500"))

    def test_failed_judge_still_ends_its_line(self) -> None:
        code, out = self.main(judge=mock.Mock(side_effect=ValueError("x")))
        self.assertEqual(code, 1)
        self.assertTrue(out.endswith(" judge_slices=0.000\n"), out)

    def test_step_file_is_rotated_once_over_the_cap(self) -> None:
        old = self.base / run.STEPS_OLD
        with mock.patch.object(run, "STEPS_CAP", 4):
            self.path.write_text("aaaa", encoding="ascii")
            run._Steps(self.path).start("b")
            self.assertFalse(old.exists())  # at the cap: kept
            self.assertEqual(self.path.read_text("ascii"), "aaaa\nb")
            run._Steps(self.path).start("c")
        self.assertEqual((old.read_text("ascii"), self.path.read_text("ascii")), ("aaaa\nb", "c"))

    def test_neg_unwritable_step_file_never_stops_the_run(self) -> None:
        self.path.mkdir()
        code, out = self.main()
        self.assertEqual(code, 0)
        self.assertTrue(out.endswith(" daily=0.500\n"), out)

    def test_neg_switch_off_writes_and_prints_nothing(self) -> None:
        (self.base / "SHADOW_ON").unlink()
        self.assertEqual(self.main(), (0, ""))
        self.assertEqual(list(self.base.iterdir()), [])


class SnapRunTest(unittest.TestCase):
    """N6SNAP1: the note carries the hash of the bytes judged; those bytes are kept create-only."""
    setUp, new_root, write = ShadowRunTest.setUp, ShadowRunTest.new_root, ShadowRunTest.write
    on, judge = ShadowRunTest.on, ShadowRunTest.judge

    def note(self, lane: str) -> str:
        texts = [json.loads(x)["text"] for x in self.notes.read_text(encoding="utf-8").splitlines()]
        return next(t for t in texts if t.startswith(f"{lane} "))

    def snap(self, data: bytes) -> Path:
        return self.root / "build/n6/snap" / f"A-{hashlib.sha256(data).hexdigest()[:16]}.md"

    def test_note_hash_and_snapshot_hold_the_exact_bytes_read(self) -> None:
        data = f"﻿STATUS: PASS\r\nCOMMIT: {SHA}\r\n".encode()
        (self.root / "build/reports/A.md").write_bytes(data)
        self.on()
        self.assertEqual(self.judge(), 4)
        sha = hashlib.sha256(data).hexdigest()
        self.assertIn("A agree: conveyor pass", self.note("A"))
        self.assertIn(f" [report_sha256={sha}] [conveyor_s=", self.note("A"))
        self.assertEqual(self.snap(data).read_bytes(), data)

    def test_report_is_read_once_and_the_first_bytes_are_kept(self) -> None:
        v1, v2 = f"STATUS: PASS\nCOMMIT: {SHA}\n".encode(), b"STATUS: PASS\nrewritten\n"
        calls: list[str] = []

        def reader(path: Path) -> bytes:
            calls.append(path.stem)
            return v1 if calls.count(path.stem) == 1 else v2
        self.on()
        with mock.patch.object(run, "_read_capped", reader):
            self.judge()
        self.assertEqual(calls.count("A"), 1)
        self.assertEqual(self.snap(v1).read_bytes(), v1)
        self.assertIn(f"[report_sha256={hashlib.sha256(v1).hexdigest()}]", self.note("A"))

    def test_conflicting_snapshot_is_never_overwritten(self) -> None:
        data = (self.root / "build/reports/A.md").read_bytes()
        self.snap(data).parent.mkdir(parents=True)
        self.snap(data).write_bytes(b"other bytes")
        self.on()
        self.judge()
        self.assertEqual(self.snap(data).read_bytes(), b"other bytes")
        self.assertIn(f"[report_sha256={hashlib.sha256(data).hexdigest()}] [snap=snap_conflict]",
                      self.note("A"))

    def test_same_bytes_snapshot_is_verified_not_a_conflict(self) -> None:
        data = (self.root / "build/reports/A.md").read_bytes()
        self.snap(data).parent.mkdir(parents=True)
        self.snap(data).write_bytes(data)
        self.on()
        self.judge()
        self.assertNotIn("snap=", self.note("A"))
        self.assertIn("[report_sha256=", self.note("A"))

    def test_bad_lane_id_gives_snap_bad_id_and_no_file(self) -> None:
        lanes = {**self.lanes, "A.B": self.lanes["A"]}
        self.write("build/conveyor/lanes.json", json.dumps(lanes))
        self.write("build/conveyor/backlog.json", json.dumps({"slices": [{"id": k} for k in lanes]}))
        self.write("build/reports/A.B.md", f"STATUS: PASS\nCOMMIT: {SHA}\n")
        self.write("build/ledger/usage.json", json.dumps({"by_lane": {k: {"total_tokens": 9} for k in lanes}}))
        self.on()
        self.judge()
        self.assertIn(") [snap=snap_bad_id] [conveyor_s=", self.note("A.B"))
        self.assertNotIn("report_sha256", self.note("A.B"))
        self.assertFalse(any("A.B" in p.name for p in (self.root / "build/n6/snap").iterdir()))

    def test_snap_id_refuses_path_parts_and_reserved_names(self) -> None:
        # a plain word such as "DATA" is a legal lane id, so only the hostile parts that are not one
        hostile = tuple(p for p in HOSTILE_PATH_PARTS if not (p.isascii() and p.isalnum()))
        bad = (*hostile, "CON", "nul", "Com1", "lpt9", "aux", "prn", "", "a" * 65, "-x",
               "a/b", "a\\b", "C:x", "..", "a.b", None, 5)
        each(self, bad, lambda lane: self.assertFalse(n6_shadow.snap_id_ok(lane)))
        each(self, ("A", "N6SNAP1", "lane_1-x", "CONX", "a" * 64),
             lambda lane: self.assertTrue(n6_shadow.snap_id_ok(lane)))
        each(self, hostile,
             lambda lane: self.assertEqual(run._keep(self.root, lane, b"x"), " [snap=snap_bad_id]"))
        self.assertFalse((self.root / "build/n6").exists())

    def test_oversize_report_keeps_no_copy_and_reads_unknown(self) -> None:
        path = self.root / "build/reports/A.md"
        os.truncate(path, n6_shadow.SNAP_MAX_BYTES + 1)  # sparse, C11
        data = run._read_capped(path)
        self.assertEqual(len(data), n6_shadow.SNAP_MAX_BYTES + 1)
        self.assertEqual(run._keep(self.root, "A", data), " [snap=snap_oversize]")
        self.assertFalse((self.root / "build/n6/snap").exists())
        snap = n6_shadow.load(self.root, read=lambda p: p.read_text(encoding="utf-8"),
                              read_bytes=run._read_capped)
        self.assertIsNone(snap.reports["A"])
        self.assertTrue(snap.unreadable["A"].startswith("report over "))
        self.on()
        self.judge()
        self.assertFalse(any(p.name.startswith("A-") for p in (self.root / "build/n6").rglob("*.md")))


class SnapFastTest(unittest.TestCase):
    """N6SNAPFAST1: a pass judges while lanes.json is rewritten, and opens only the reports it needs."""
    new_root, write, on = ShadowRunTest.new_root, ShadowRunTest.write, ShadowRunTest.on

    def setUp(self) -> None:
        ShadowRunTest.setUp(self)
        self.on()
        self.opened: list[str] = []  # the lane of each report opened
        self.reads: list[str] = []  # the name of each other file read through N6.read

    def lanes_now(self, lanes: dict[str, object]) -> None:
        self.write("build/conveyor/lanes.json", json.dumps(lanes))

    def add(self, *lanes: str, **state: object) -> None:
        """Finished PASS slices that declare no chain, each with a report and its readings."""
        for lane in lanes:
            self.lanes[lane] = {**self.lanes["A"], **state}
            self.write(f"build/reports/{lane}.md", f"STATUS: PASS\nCOMMIT: {SHA}\n")
        self.lanes_now(self.lanes)
        self.write("build/conveyor/backlog.json", json.dumps({"slices": [{"id": k} for k in self.lanes]}))
        self.write("build/ledger/usage.json", json.dumps(
            {"by_lane": {k: {"total_tokens": 9} for k in self.lanes}}))

    def events(self, *events: dict[str, object]) -> None:
        self.write("build/conveyor/events.jsonl", "".join(json.dumps(e) + "\n" for e in events))

    def go(self, at_report=None, at_lanes=None, **kw: object) -> str:
        """One pass, its stderr back. ``at_report`` runs once, when the first report is opened: between
        the two reads of lanes.json. ``at_lanes(n)`` runs behind the n-th read of lanes.json."""
        real_read, real_bytes, err, count = run.N6.read, run._read_capped, io.StringIO(), iter(range(1, 99))
        todo = [at_report] if at_report else []

        def read(n6, path):
            text = real_read(n6, path)
            self.reads.append(Path(path).name)
            if at_lanes and Path(path).name == "lanes.json":
                at_lanes(next(count))
            return text

        def read_bytes(path: Path) -> bytes:
            self.opened.append(path.stem)
            if todo:
                todo.pop()()
            return real_bytes(path)
        with mock.patch.object(run.N6, "read", read), mock.patch.object(run, "_read_capped", read_bytes), \
                contextlib.redirect_stderr(err):
            run.judge(self.root, **{"clock": lambda: T0, "timer": lambda: 0.0, "head": lambda lane: SHA,
                                    "sleep": lambda s: None, **kw})
        return err.getvalue()

    def judged(self) -> set[str]:
        """The lanes with both rows; a lane with one of the two fails here."""
        got = {(r.slice_id, r.source) for r in rows(self.db)} if self.db.is_file() else set()
        lanes = {lane for lane, _ in got}
        self.assertEqual(got, {(lane, s) for lane in lanes for s in run.SOURCES})
        return lanes

    def passes(self) -> list[dict[str, object]]:
        text = (self.root / "build/n6/passes.jsonl").read_text(encoding="utf-8")
        return [json.loads(line) for line in text.splitlines()]

    def test_pass_judges_while_lanes_json_is_rewritten_at_every_read(self) -> None:
        self.lanes["RUNS"] = {"finished": False, "status": None, "updated_at": 0}
        self.lanes_now(self.lanes)
        err = self.go(at_lanes=lambda n: self.lanes_now(
            {**self.lanes, "RUNS": {**self.lanes["RUNS"], "updated_at": n}, f"NEW{n}": {"finished": False}}))
        self.assertEqual(self.judged(), {"A", "B"})
        self.assertEqual(self.reads.count("lanes.json"), 2)  # one load, no reread
        (line,) = self.passes()
        self.assertEqual(line, {"at": T0.isoformat(), "origin": "live", "judged": True, "torn_retries": 0})
        self.assertEqual(err, "n6_shadow: 2 lanes left for a later pass: "
                              "lanes.json or events.jsonl changed while the snapshot was read\n")  # RUNS and NEW1

    def test_neg_lane_that_changed_during_the_read_is_not_judged(self) -> None:
        self.write("build/reports/A.md", "STATUS: PASS secret report words\n")
        moved = {"changed": {**self.lanes, "A": {**self.lanes["A"], "status": "BLOCKED"}},
                 "gone": {"B": self.lanes["B"]},
                 "1 for true": {**self.lanes, "A": {**self.lanes["A"], "finished": 1}}}
        for name, after in moved.items():
            with self.subTest(name):
                self.new_root()
                self.on()
                err = self.go(lambda after=after: self.lanes_now(after))
                self.assertEqual(self.judged(), {"B"})
                self.assertNotIn('"A ', self.notes.read_text(encoding="utf-8"))
                self.assertFalse(any(p.name.startswith("A-") for p in (self.root / "build/n6").rglob("*.md")))
                self.assertIn("n6_shadow: 1 lanes left for a later pass", err)
                self.assertNotIn("STATUS", err)
                self.lanes_now(self.lanes)
                self.assertNotIn("left for a later pass", self.go())  # a quiet pass says nothing
                self.assertEqual(self.judged(), {"A", "B"})  # and takes the lane that was left

    def test_neg_unreadable_report_of_a_left_lane_is_not_told(self) -> None:
        (self.root / "build/reports/A.md").write_bytes(b"\xff\xfe")
        err = self.go(lambda: self.lanes_now({"B": self.lanes["B"]}))
        self.assertEqual(self.opened, ["A", "B"])
        self.assertNotIn("report unreadable", err)
        self.lanes_now(self.lanes)
        self.assertIn("N6 A: report unreadable", self.go())

    def test_neg_lane_whose_check_changed_during_the_read_is_not_judged(self) -> None:
        # each case: the lane that moves, and the chain event (if any) that ties S to it
        cases = {
            "review by name": ("CLREV-S", None), "second review by name": ("CDX-S", None),
            "rerun of a review": ("CDX-SR2", None), "INT by name": ("INT-S", None),
            "INT rerun": ("INT-S-R1", None), "fix lane": ("SFIX", None), "fix lane, dash": ("S-FIX2", None),
            "check by event": ("OTHER", {"event": "chain", "src": "S", "step": "CDX", "id": "OTHER"}),
            "landing step of several": ("TRAIN7", {"event": "chain", "src": "Q,S", "step": "TRAIN",
                                                   "id": "TRAIN7"})}
        for name, (check, event) in cases.items():
            with self.subTest(name):
                self.new_root()
                self.on()
                self.add("S")
                self.lanes[check] = {"finished": True, "status": "PASS"}
                self.lanes_now(self.lanes)
                self.events(*([event] if event else []))
                moved = {**self.lanes, check: {"finished": True, "status": "BLOCKED"}}
                self.go(lambda moved=moved: self.lanes_now(moved))
                self.assertEqual(self.judged(), {"A", "B"})
                self.assertTrue(self.passes()[-1]["judged"])

    def test_neg_lane_that_leans_on_a_changed_one_at_a_distance_is_not_judged(self) -> None:
        self.add("S")
        self.lanes.update({k: {"finished": True, "status": "PASS"} for k in ("SFIX", "CDX-SFIX")})
        self.lanes_now(self.lanes)
        self.events({"event": "autofix_queued", "route": "ön tarama", "src": "S", "id": "NEXT"},
                    {"event": "chain_refused", "reason": "prescreen fix queued", "src": "S"})
        for check in ("CDX-SFIX", "NEXT"):  # the review of S's fix lane; the lane its prescreen handed S to
            with self.subTest(check):
                before = {**self.lanes, check: {"finished": True, "status": "PASS"}}
                snap = n6_shadow.load(self.root, wanted=lambda seen: seen.lanes, read=self.moving(
                    before, {**before, check: {"finished": True, "status": "BLOCKED"}}))
                self.assertIn("S", snap.left)
                self.assertEqual(snap.judge & {"S", "A", "B"}, {"A", "B"})

    def moving(self, first: object, last: object, *, events: str | None = None):
        """A plain reader whose lanes.json is ``first`` once, then ``last``; the same for the events."""
        seen: list[str] = []

        def read(path: Path) -> str:
            seen.append(path.name)
            if path.name == "lanes.json":
                return json.dumps(first if seen.count(path.name) == 1 else last)
            if path.name == "events.jsonl" and events is not None and seen.count(path.name) > 1:
                return events
            return path.read_text(encoding="utf-8")
        return read

    def test_neg_lane_a_new_landing_step_carries_is_not_judged(self) -> None:
        # chained during the read: only the event log read again says that the new INT lane carries S
        self.add("S")
        chain = {"event": "chain", "src": "Q,S", "step": "TRAIN", "id": "INT-Q"}

        def lands() -> None:
            self.events(chain)
            self.lanes_now({**self.lanes, "INT-Q": {"finished": False}})
        self.go(lands)
        self.assertEqual(self.judged(), {"A", "B"})

    def test_left_names_only_lanes_of_lanes_json(self) -> None:
        # the slice GHOST that the new review names is no lane, so it is not counted as one left out
        snap = n6_shadow.load(self.root, wanted=lambda seen: seen.lanes,
                              read=self.moving(self.lanes, {**self.lanes, "CDX-GHOST": {"finished": False}}))
        self.assertEqual((snap.left, snap.judge), ({"CDX-GHOST"}, {"A", "B"}))

    def test_neg_partial_events_line_at_the_second_read_refuses(self) -> None:
        old = (self.root / "build/conveyor/events.jsonl").read_text(encoding="utf-8")
        for after in ({**self.lanes, "C": {}}, self.lanes):
            with self.assertRaisesRegex(n6_shadow.TornSnapshot, "partial line"):
                n6_shadow.load(self.root, wanted=lambda seen: seen.lanes,
                               read=self.moving(self.lanes, after, events=old + '{"event": "fin'))

    def test_old_lanes_with_rows_open_no_report(self) -> None:
        old = [f"OLD{n}" for n in range(300)]
        self.add(*old)
        self.go()
        self.assertEqual(self.judged(), {"A", "B", *old})
        self.opened.clear()
        self.lanes["RUNS"] = {"finished": False}
        self.add("N1", "N2", "N3", "N4", "N5")
        self.go()
        self.assertEqual(sorted(self.opened), ["N1", "N2", "N3", "N4", "N5"])  # once each; RUNS not at all
        self.assertEqual(self.judged(), {"A", "B", *old, "N1", "N2", "N3", "N4", "N5"})
        self.opened.clear()
        self.go()
        self.assertEqual(self.opened, [])

    def test_lane_with_one_of_its_two_rows_is_opened_and_completed(self) -> None:
        self.go()
        (one,) = [r for r in rows(self.db) if (r.slice_id, r.source) == ("A", "conveyor")]
        shutil.rmtree(self.root / "build/n6")
        self.on()
        record(self.db, one)
        self.go()
        self.assertEqual(self.judged(), {"A", "B"})
        self.opened.clear()
        self.go()
        self.assertEqual(self.opened, [])

    def test_neg_malformed_lanes_json_still_refuses(self) -> None:
        good = json.dumps(self.lanes)
        bad = {"half a file": good[:-1], "a list": "[]", "a lane that is no object": '{"A": 1}',
               "a hostile name": json.dumps({**self.lanes, "../A": {}})}
        for name, text in bad.items():
            for last_only in (False, True):
                with self.subTest(name, last_only=last_only):
                    self.write("build/conveyor/lanes.json", good if last_only else text)

                    def at_lanes(n: int, text: str = text, last_only: bool = last_only) -> None:
                        if last_only:  # each load reads a good file first and the bad one last
                            self.write("build/conveyor/lanes.json", text if n % 2 else good)
                    slept: list[float] = []
                    with self.assertRaises(n6_shadow.TornSnapshot):
                        self.go(at_lanes=at_lanes, sleep=slept.append)
                    self.assertEqual(slept, [0.2, 0.5, 1.0])
                    self.assertFalse(self.db.exists())
                    self.assertEqual((self.passes()[-1]["judged"], self.passes()[-1]["torn_retries"]),
                                     (False, 3))

    def test_neg_partial_events_line_still_refuses(self) -> None:
        with (self.root / "build/conveyor/events.jsonl").open("a", encoding="utf-8") as ledger:
            ledger.write('{"ts": "x", "event": "fin')
        slept: list[float] = []
        with self.assertRaisesRegex(n6_shadow.TornSnapshot, "partial line"):
            self.go(sleep=slept.append)
        self.assertEqual(slept, [0.2, 0.5, 1.0])
        self.assertEqual((self.opened, self.db.exists()), ([], False))
        self.assertFalse(self.passes()[-1]["judged"])

    def test_other_callers_get_the_full_snapshot(self) -> None:
        self.go()  # the rows of A and B are there
        self.lanes["RUNS"] = {"finished": False}
        self.lanes_now(self.lanes)
        plain = n6_shadow.load(self.root, read=lambda p: p.read_text(encoding="utf-8"))
        self.assertEqual(plain.reports, {"A": f"STATUS: PASS\nCOMMIT: {SHA}\n", "B": "STATUS: BLOCKED\n",
                                         "RUNS": None})
        self.assertEqual((plain.judge, plain.left), (None, frozenset()))
        kept = n6_shadow.load(self.root, read=lambda p: p.read_text(encoding="utf-8"),
                              read_bytes=run._read_capped)
        self.assertEqual((kept.reports, set(kept.raw)), (plain.reports, {"A", "B"}))
        # its answers: every lane judged, the same with and without a given snapshot
        given, own = (n6_shadow.compare(self.root, clock=lambda: T0, head=lambda lane: SHA, snap=snap,
                                        read=lambda p: p.read_text(encoding="utf-8")) for snap in (plain, None))
        self.assertEqual([r["lane"] for r in given["records"]], ["A", "B", "RUNS"])
        self.assertEqual(given, own)
        with self.assertRaisesRegex(n6_shadow.TornSnapshot, "^lanes.json changed while the snapshot was read$"):
            n6_shadow.load(self.root, read=self.moving(self.lanes, {**self.lanes, "C": {}}))

    def test_a_wanted_lane_is_judged_as_the_full_read_judges_it(self) -> None:
        self.add("S", "T")
        self.lanes["CLREV-S"] = {"finished": True, "status": "BLOCKED"}
        self.lanes_now(self.lanes)
        self.events({"event": "chain", "src": "S", "step": "CLREV", "id": "CLREV-S"})

        def read(path: Path) -> str:
            return path.read_text(encoding="utf-8")

        def records(snap: n6_shadow.Snapshot) -> dict[str, object]:
            return {r["lane"]: r for r in n6_shadow.compare(
                self.root, clock=lambda: T0, read=read, head=lambda lane: SHA, snap=snap)["records"]}
        some = n6_shadow.load(self.root, read=read, wanted=lambda seen: ["S", "B", "NOT-A-LANE"])
        self.assertEqual((some.judge, set(some.reports)), ({"S", "B"}, {"S", "B"}))
        full = records(n6_shadow.load(self.root, read=read))
        self.assertEqual(records(some), {k: full[k] for k in ("S", "B")})

    def test_realistic_live_chain_is_judged_agree(self) -> None:
        """JUDGE CONTRACT: a slice as the conveyor leaves it, landed by cherry-pick (main's sha is another)."""
        on_main, base = "c" * 40, "d" * 40
        ci = {"since": 1766700000.0, "sha": SHA, "branch": "ci/int-pm36", "cand": True, "state": "success",
              "url": "https://ci.invalid/1", "conclusion": "success"}
        done = {"model": "opus", "effort": "high", "started_ts": 1766690000.5, "finished_ts": 1766693600.25,
                "finished": True, "status": "PASS"}
        self.lanes = {
            "PM36": {**done, "id": "abc12345", "prev_ids": [], "base": base, "state": "working", "prompt": "p.md",
                     "slice": "PM36", "files": ["jarvis/x.py", "build/reports/PM36.md"], "worker": "codex",
                     "worktree": str(self.root / "wt/PM36"), "report": "build/reports/PM36.md", "cleanup": {}},
            **{f"{step}-PM36": {**done, "state": "missing", "files": [f"build/reports/{step}-PM36.md"],
                                "stopped": True, "updated_at": "2026-12-26T10:00:00Z"} for step in ("CLREV", "CDX")},
            "INT-PM36": {**done, "status": "GREEN", "files": ["@main-checkout"], "main_at_start": base, "ci": ci}}
        self.lanes_now(self.lanes)
        self.write("build/conveyor/backlog.json", json.dumps(
            {"slices": [{"id": "PM36", "tier": "T2", "depends_on": [], "chain": ["CLREV", "CDX", "INT"]}]}))
        self.write("build/reports/PM36.md", f"STATUS: PASS\nBRANCH: worktree-PM36\nCOMMIT: {SHA}\nPARENT: {base}\n")
        self.write("build/ledger/usage.json", json.dumps({"by_lane": {"PM36": {"total_tokens": 123456}}}))
        chain = [{"event": "chain", "src": "PM36", "step": s, "id": f"{s}-PM36", "sha": SHA}
                 for s in ("CLREV", "CDX", "INT")]
        self.events({"event": "dispatch", "lane": "PM36", "id": "abc12345", "model": "opus", "effort": "high"},
                    {"event": "finish", "lane": "PM36", "id": "abc12345", "status": "PASS"}, *chain[:2],
                    {"event": "finish", "lane": "CLREV-PM36", "status": "PASS"},
                    {"event": "finish", "lane": "CDX-PM36", "status": "PASS"}, chain[2],
                    {"event": "ci_pending", "lane": "INT-PM36", "sha": SHA, "branch": ci["branch"]},
                    {"event": "ci_result", "lane": "INT-PM36", "sha": SHA, "result": "success"},
                    {"event": "finish", "lane": "INT-PM36", "status": "GREEN", "reason": None},
                    {"event": "push", "sha": SHA, "ci_run": ci["url"], "approval": "push-int-pm36"},
                    {"event": "cleanup_equivalent", "lane": "PM36", "branch": "worktree-PM36",
                     "pairs": [{"commit": SHA, "main": on_main, "how": "patch-id"}]})
        ticked = json.loads(json.dumps(self.lanes))
        ticked["OTHER"] = {"finished": False, "updated_at": "2026-12-26T10:00:30Z"}  # another lane's tick
        self.go(lambda: self.lanes_now(ticked))
        got = {(r.slice_id, r.source): r for r in rows(self.db) if r.slice_id == "PM36"}
        self.assertEqual({k[1]: r.passed for k, r in got.items()}, {"conveyor": True, "n6": True})
        self.assertEqual(got["PM36", "conveyor"].finish_seconds, 3599.75)
        self.assertIn("PM36 agree: conveyor pass", self.notes.read_text(encoding="utf-8"))

    def append(self, *events: dict[str, object]) -> None:
        with (self.root / "build/conveyor/events.jsonl").open("a", encoding="utf-8") as ledger:
            ledger.writelines(json.dumps(e) + "\n" for e in events)

    def test_neg_ask_that_comes_while_the_reports_are_read_is_counted(self) -> None:
        # conveyor.py ci_done appends the event before it saves lanes.json: that file has not moved yet
        ask = {"event": "reader", "lane": "A", "reading": {"kind": "needs_salih", "summary": "N6 is wrong"}}
        err = self.go(lambda: self.append(ask))
        self.assertEqual(self.judged(), {"B"})
        self.assertNotIn('"A ', self.notes.read_text(encoding="utf-8"))
        self.assertIn("n6_shadow: 1 lanes left for a later pass", err)
        self.assertNotIn("left for a later pass", self.go())
        self.assertEqual(self.judged(), {"A", "B"})
        got = {r.source: r.salih_interventions for r in rows(self.db) if r.slice_id == "A"}
        self.assertEqual(got, {"conveyor": 2, "n6": 1})  # the fixture's ask and the late one, which names N6

    def test_neg_lane_a_new_event_touches_is_not_judged(self) -> None:
        cases = {
            "the lane": {"event": "finish", "lane": "S"}, "a slice": {"event": "base_refreshed", "slice": "S"},
            "a list": {"event": "outage_start", "lanes": ["Q", "S"]},
            "its review": {"event": "finish", "lane": "CDX-S"},
            "its new check": {"event": "chain", "src": "S", "step": "CDX", "id": "OTHER"},
            "a landing step": {"event": "chain", "src": "Q,S", "step": "TRAIN", "id": "TRAIN7"},
            "a check chained before": {"event": "finish", "lane": "OLDCHECK"}}
        for name, event in cases.items():
            with self.subTest(name):
                self.new_root()
                self.on()
                self.add("S")
                self.lanes["OLDCHECK"] = {"finished": True, "status": "PASS"}
                self.lanes_now(self.lanes)
                self.events({"event": "chain", "src": "S", "step": "CDX", "id": "OLDCHECK"})
                self.go(lambda event=event: self.append(event))
                self.assertEqual(self.judged(), {"A", "B"})
                self.assertTrue(self.passes()[-1]["judged"])

    def test_new_event_of_no_judged_lane_leaves_none_out(self) -> None:
        err = self.go(lambda: self.append({"event": "tick", "n": 1, "lane": None}, {"event": "finish", "lane": "GHOST"}))
        self.assertEqual((self.judged(), err), ({"A", "B"}, ""))

    def test_second_events_text_is_the_snapshots(self) -> None:
        log = self.root / "build/conveyor/events.jsonl"
        old, names = log.read_text(encoding="utf-8"), []
        plain = self.moving(self.lanes, self.lanes, events=old + '\x00\x00{"event": "tick"}\n')

        def read(path: Path) -> str:
            names.append(path.name)
            return plain(path)

        def wanted(seen: n6_shadow.Snapshot) -> list[str]:
            return ["B"] if {"event": "tick"} in seen.events else ["A", "B"]
        snap = n6_shadow.load(self.root, read=read, wanted=wanted)
        self.assertEqual((snap.events[-1], snap.padded), ({"event": "tick"}, (old.count("\n") + 1,)))
        self.assertEqual((snap.judge, set(snap.reports), snap.left), ({"B"}, {"B"}, frozenset()))
        # one more read of the log behind the reports, before the last read of lanes.json, and no loop
        self.assertEqual([n for n in names if n in ("lanes.json", "events.jsonl", "A.md", "B.md")],
                         ["lanes.json", "events.jsonl", "A.md", "B.md", "events.jsonl", "lanes.json"])

    def test_neg_events_rewritten_during_the_read_refuse(self) -> None:
        self.events({"event": "tick"}, {"event": "tock"})
        for name, text in {"shorter": '{"event": "tick"}\n', "other": '{"event": "tack"}\n' * 3, "empty": ""}.items():
            with self.subTest(name), self.assertRaisesRegex(n6_shadow.TornSnapshot, "events.jsonl was rewritten"):
                n6_shadow.load(self.root, wanted=lambda seen: seen.lanes,
                               read=self.moving(self.lanes, self.lanes, events=text))
        self.go(lambda: self.events({"event": "tick"}))  # the pass reads again and judges
        self.assertEqual((self.judged(), self.passes()[-1]["torn_retries"]), ({"A", "B"}, 1))

    def test_n6_time_per_lane_is_the_share_of_the_judged_lanes(self) -> None:
        self.go()
        self.add("N1", "N2")
        ticks = iter([0.0, 2.0])
        self.go(timer=lambda: next(ticks))
        got = {(r.slice_id, r.source): r.finish_seconds for r in rows(self.db)}
        self.assertEqual((got["N1", "n6"], got["N2", "n6"]), (1.0, 1.0))  # 2 s over two, not over all four
        none = iter([0.0, 2.0])
        self.go(timer=lambda: next(none))  # no lane is due: nothing to divide by
        self.assertTrue(self.passes()[-1]["judged"])


if __name__ == "__main__":
    unittest.main()
