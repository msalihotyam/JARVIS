"""N6-03 shadow comparator: known verdicts on sanitized past lanes, and the read-only negatives."""

from __future__ import annotations

import hashlib
import json
import random
import shutil
import tempfile
import tracemalloc
import unittest
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

from jarvis import n6_shadow
from jarvis.n6_root import _guard  # pyright: ignore[reportPrivateUsage]
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each

FIXTURES = Path(__file__).parent / "fixtures" / "n6"
FIX_SHA = "5d6f096ca07f06a046bc38bf9f3d3b55aeed1a6d"
ABSENT = object()  # no_commit_lane: leave the "files" key out


def guarded(path: Path) -> str:
    """The N6-01 sight read: guarded, read-only."""
    return _guard(path).read_text(encoding="utf-8")


def clock() -> datetime:
    return datetime(2026, 11, 7, 12, 0, tzinfo=UTC)


class N6ShadowTests(unittest.TestCase):
    def setUp(self) -> None:
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.conveyor = self.root / "build" / "conveyor"
        self.conveyor.mkdir(parents=True)
        shutil.copy(FIXTURES / "lanes.json", self.conveyor / "lanes.json")
        shutil.copy(FIXTURES / "events.jsonl", self.conveyor / "events.jsonl")
        shutil.copytree(FIXTURES / "reports", self.root / "build" / "reports")
        self.declare(*json.loads((self.conveyor / "lanes.json").read_text(encoding="utf-8")))

    def declare(self, *lanes: str) -> None:
        """backlog.json with these slices, none of which declares a chain."""
        (self.conveyor / "backlog.json").write_text(
            json.dumps({"slices": [{"id": lane} for lane in lanes]}), encoding="utf-8")

    def by_lane(self, **kwargs: object) -> dict[str, dict[str, object]]:
        result = n6_shadow.compare(self.root, clock=clock, read=guarded, **kwargs)  # type: ignore[arg-type]
        return {r["lane"]: r for r in result["records"]}

    def conveyor_digest(self) -> list[tuple[str, str]]:
        return sorted((p.relative_to(self.conveyor).as_posix(),
                       hashlib.sha256(p.read_bytes()).hexdigest())
                      for p in self.conveyor.rglob("*") if p.is_file())

    def test_past_lanes_give_known_verdicts(self) -> None:
        result = n6_shadow.compare(self.root, clock=clock, read=guarded)
        got = {r["lane"]: (r["verdict"], r["conveyor"]["verdict"], r["n6"]["verdict"])
               for r in result["records"]}
        self.assertEqual(got, {
            "N6-01": ("excluded", "excluded", "block"),   # CLREV-N6-01 is not in lanes.json
            "CDX-N6-01": ("agree", "block", "block"),
            "N6-01FIX": ("unknown", "pass", "unknown"),   # no git head injected
            "N6-02": ("excluded", "excluded", "unknown"),  # CLREV/INT children pending
            "INT100B": ("agree", "block", "block"),
        })
        records = {r["lane"]: r for r in result["records"]}
        self.assertEqual(records["N6-01FIX"]["n6"]["reason"], "no independent sha (git head)")
        self.assertIn("CLREV-N6-01 pending", records["N6-01"]["conveyor"]["reason"])
        self.assertEqual(result["totals"], {"agree": 2, "disagree": 0, "false_pass": 0,
                                            "excluded": 2, "unknown": 1})
        self.assertEqual(result["ts"], clock().isoformat())
        self.assertTrue(all(r["n6"]["reason"] and r["conveyor"]["reason"]
                            for r in result["records"]))

    def test_head_evidence_closes_the_disagreement(self) -> None:
        records = self.by_lane(head=lambda lane: FIX_SHA if lane == "N6-01FIX" else None)
        self.assertEqual(records["N6-01FIX"]["verdict"], "agree")
        wrong = self.by_lane(head=lambda lane: "0" * 40)
        self.assertEqual(wrong["N6-01FIX"]["n6"]["verdict"], "unknown")

    def test_neg_report_sha_not_the_head_is_unknown(self) -> None:
        # The ledger's chain/ci sha is copied from the report, so only the git head counts.
        for head in (lambda lane: "0" * 40, lambda lane: None):
            records = self.by_lane(head=head)
            self.assertEqual(records["N6-01FIX"]["verdict"], "unknown")
            self.assertEqual(records["N6-01FIX"]["n6"]["verdict"], "unknown")
            self.assertFalse(any(r["verdict"] in ("agree", "false_pass")
                                 and r["n6"]["verdict"] == "pass" for r in records.values()))

    def test_neg_pending_chain_child_excludes_the_lane(self) -> None:
        records = self.by_lane(head=lambda lane: FIX_SHA)
        self.assertEqual(records["N6-02"]["verdict"], "excluded")
        self.assertIn("pending", records["N6-02"]["conveyor"]["reason"])
        lanes = json.loads((self.conveyor / "lanes.json").read_text(encoding="utf-8"))
        lanes["CLREV-N6-02"] = {"status": "PASS", "finished": False}
        lanes["INT-N6-02"] = {"status": "PASS", "finished": True}
        (self.conveyor / "lanes.json").write_text(json.dumps(lanes), encoding="utf-8")
        self.assertEqual(self.by_lane()["N6-02"]["verdict"], "excluded")

    def test_finished_chain_children_are_judged(self) -> None:
        lanes = json.loads((self.conveyor / "lanes.json").read_text(encoding="utf-8"))
        for child in ("CLREV-N6-01", "CLREV-N6-02", "INT-N6-02"):
            lanes[child] = {"status": "PASS", "finished": True}
        (self.conveyor / "lanes.json").write_text(json.dumps(lanes), encoding="utf-8")
        heads = {"N6-02": "ff2a698a09b572c8c55574e6fb6293b744f8f2e0", "N6-01FIX": FIX_SHA,
                 "N6-01": "83f131420162740a1b123b258d0c0ce50a32f02a"}
        records = self.by_lane(head=heads.get)
        self.assertEqual((records["N6-02"]["verdict"], records["N6-02"]["n6"]["verdict"]),
                         ("agree", "pass"))
        self.assertEqual((records["N6-01"]["verdict"], records["N6-01"]["n6"]["verdict"]),
                         ("agree", "block"))
        self.assertIn("CDX-N6-01 BLOCKED", records["N6-01"]["conveyor"]["reason"])

    def test_neg_pending_chain_child_is_never_pass(self) -> None:
        # EXAMSAFE1: a chained check absent or unfinished keeps N6 off PASS, commit and no-commit forms
        sha = "1" * 40
        chain = ({"event": "chain", "src": "L1", "id": "L1-CHK"},)
        forms = ((f"STATUS: PASS\nCOMMIT: {sha}\n", {}), ("STATUS: PASS\nCOMMIT: none\n",
                                                          {"files": ["build/reports/L1.md"]}))
        for report, grant in forms:
            lane = {"status": "PASS", "finished": True, **grant}
            for child in ({"L1-CHK": {"status": "RUNNING", "finished": False}}, {}):
                snap = n6_shadow.Snapshot({"L1": lane, **child}, chain, {"L1": report})
                self.assertEqual(n6_shadow.n6_verdict(snap, "L1", lambda _l: sha),
                                 ("unknown", "chained check L1-CHK pending"), (report, child))
            done = n6_shadow.Snapshot({"L1": lane, "L1-CHK": {"status": "PASS", "finished": True}},
                                      chain, {"L1": report}, declared={"L1": ()})
            self.assertEqual(n6_shadow.n6_verdict(done, "L1", lambda _l: sha)[0], "pass", report)
            blocked = n6_shadow.Snapshot({"L1": lane, "L1-CHK": {"status": "BLOCKED", "finished": True},
                                          "L1-CHK2": {"status": "RUNNING", "finished": False}},
                                         chain + ({"event": "chain", "src": "L1", "id": "L1-CHK2"},),
                                         {"L1": report})
            self.assertEqual(n6_shadow.n6_verdict(blocked, "L1", lambda _l: sha),
                             ("block", "chained check L1-CHK BLOCKED"), report)

    def test_neg_torn_snapshot_raises(self) -> None:
        lanes = (self.conveyor / "lanes.json").read_text(encoding="utf-8")
        reads: list[Path] = []

        def moving(path: Path) -> str:
            reads.append(path)
            if path.name == "lanes.json" and len(reads) > 1:
                return lanes.replace('"PASS"', '"BLOCKED"', 1)
            return path.read_text(encoding="utf-8")

        with self.assertRaises(n6_shadow.TornSnapshot):
            n6_shadow.compare(self.root, clock=clock, read=moving)
        (self.conveyor / "lanes.json").write_text(lanes[: len(lanes) // 2], encoding="utf-8")
        with self.assertRaises(n6_shadow.TornSnapshot):
            n6_shadow.load(self.root, read=guarded)
        (self.conveyor / "lanes.json").write_text(lanes, encoding="utf-8")
        with (self.conveyor / "events.jsonl").open("a", encoding="utf-8") as ledger:
            ledger.write('{"ts": "x", "event": "fin')
        with self.assertRaises(n6_shadow.TornSnapshot):
            n6_shadow.load(self.root, read=guarded)

    def test_neg_nul_padding_from_a_crashed_append_is_recovered_other_garbage_raises(self) -> None:
        ledger = self.conveyor / "events.jsonl"
        clean = ledger.read_text(encoding="utf-8")
        base = len(clean.splitlines())
        takeover = {"ts": "2026-11-19T22:34:21", "event": "lock_takeover", "old_pid": 4192, "reason": "os_lock"}
        # the live 2026-11-19 shape: zero fill left by a dead writer, then the next append after it
        ledger.write_text(clean + "\x00" * 359 + json.dumps(takeover) + "\n" + "\x00" * 7 + "\n"
                          + "\x00" * 5, encoding="utf-8", newline="")
        snap = n6_shadow.load(self.root, read=guarded)
        self.assertEqual(snap.events[-1], takeover)
        self.assertEqual(snap.padded, (base + 1, base + 2, base + 3))  # EOF fill reported too
        self.assertEqual(len(n6_shadow.compare(self.root, clock=clock, read=guarded)["records"]),
                         len(snap.lanes))
        # the conveyor writes ensure_ascii=False: a U+2028 / U+0085 in a string is not a line end
        odd = dict(takeover, reason="a b\u0085c")
        ledger.write_text(clean + json.dumps(odd, ensure_ascii=False) + "\n", encoding="utf-8", newline="")
        self.assertEqual(n6_shadow.load(self.root, read=guarded).events[-1], odd)
        ledger.write_text("\x00" * 359, encoding="utf-8", newline="")  # a lost ledger, not an empty one
        with self.assertRaises(n6_shadow.TornSnapshot):
            n6_shadow.load(self.root, read=guarded)
        for bad in ("\x00" * 3 + '{"ts": "x", "ev\n', '{"ts":\x00 "x"}\n', "not json\n", "[1]\n",
                    '{"ts": "x", "ev' + "\x00" * 4):
            ledger.write_text(clean + bad + json.dumps(takeover) + "\n" if bad.endswith("\n")
                              else clean + bad, encoding="utf-8", newline="")
            with self.assertRaises(n6_shadow.TornSnapshot, msg=repr(bad)):
                n6_shadow.load(self.root, read=guarded)

    def test_neg_an_unreadable_report_makes_only_that_lane_unknown(self) -> None:
        report = self.root / "build" / "reports" / "CDX-N6-01.md"
        clean = self.by_lane()
        variants = {"invalid utf-8": b"\xff\xfe bad", "utf-16": "STATUS: PASS\n".encode("utf-16"),
                    "cp1252": "STATUS: BLOCKED caf\xe9\n".encode("cp1252")}
        for name, data in variants.items():
            report.write_bytes(data)
            got = self.by_lane()
            self.assertEqual(n6_shadow.load(self.root, read=guarded).unreadable.keys(), {"CDX-N6-01"}, name)
            self.assertEqual((got["CDX-N6-01"]["verdict"], got["CDX-N6-01"]["n6"]["verdict"]),
                             ("unknown", "unknown"), name)
            self.assertTrue(str(got["CDX-N6-01"]["n6"]["reason"]).startswith("report unreadable: Unicode"), name)
            self.assertEqual({k: v for k, v in got.items() if k != "CDX-N6-01"},
                             {k: v for k, v in clean.items() if k != "CDX-N6-01"}, name)
        report.unlink()
        report.mkdir()  # a directory where the report should be: OSError, not the pass
        self.assertEqual(self.by_lane()["CDX-N6-01"]["n6"]["verdict"], "unknown")
        report.rmdir()

        def refused(path: Path) -> str:
            if path.name == "INT100B.md":
                raise PermissionError("guard refused")
            return guarded(path)
        snap = n6_shadow.load(self.root, read=refused)
        self.assertEqual(snap.unreadable, {"INT100B": "PermissionError: guard refused"})
        # a UTF-8 BOM is not report text: the conveyor reads utf-8-sig, so N6 must too
        fix = self.root / "build" / "reports" / "N6-01FIX.md"
        fix.write_bytes(b"\xef\xbb\xbf" + fix.read_bytes())
        self.assertEqual(self.by_lane()["N6-01FIX"]["n6"]["reason"], "no independent sha (git head)")

    def test_neg_report_text_alone_never_passes(self) -> None:
        lanes = json.loads((self.conveyor / "lanes.json").read_text(encoding="utf-8"))
        lanes["N6-02"]["status"] = "BLOCKED"
        (self.conveyor / "lanes.json").write_text(json.dumps(lanes), encoding="utf-8")
        (self.root / "build" / "reports" / "ROGUE.md").write_text(
            f"STATUS: PASS\nCOMMIT: {FIX_SHA}\n", encoding="utf-8")
        records = self.by_lane()
        self.assertEqual(records["N6-02"]["n6"]["verdict"], "block")
        self.assertNotIn("ROGUE", records)
        self.assertEqual(records["N6-01FIX"]["n6"]["verdict"], "unknown")
        self.assertFalse(any(r["verdict"] == "false_pass" for r in records.values()))

    def test_neg_never_writes_under_build_conveyor(self) -> None:
        before = self.conveyor_digest()
        refuse = mock.Mock(side_effect=AssertionError("shadow wrote"))
        with mock.patch.object(Path, "write_text", refuse),                 mock.patch.object(Path, "write_bytes", refuse),                 mock.patch.object(Path, "mkdir", refuse),                 mock.patch.object(Path, "touch", refuse):
            result = n6_shadow.compare(self.root, clock=clock, read=guarded)
        self.assertEqual(result["totals"]["agree"], 2)
        self.assertEqual(self.conveyor_digest(), before)
        self.assertFalse(hasattr(n6_shadow, "write"))

    def no_commit_lane(self, report: str, files: object) -> dict[str, object]:
        """A finished PASS lane RO-1 with ``report``; ``files`` ABSENT leaves the grant out."""
        lanes = json.loads((self.conveyor / "lanes.json").read_text(encoding="utf-8"))
        lanes["RO-1"] = {"finished": True, "status": "PASS"}
        if files is not ABSENT:
            lanes["RO-1"]["files"] = files
        (self.conveyor / "lanes.json").write_text(json.dumps(lanes), encoding="utf-8")
        self.declare(*lanes)
        (self.root / "build" / "reports" / "RO-1.md").write_text(report, encoding="utf-8")
        return self.by_lane(head=lambda lane: None)["RO-1"]

    def test_commit_none_on_a_report_only_lane_passes(self) -> None:
        for files in (["build/reports/RO-1.md"], ["build\\reports\\RO-1.md"], [],
                      ["./build/reports/RO-1.md"], ["build/reports/"], ["build/reports/*"],
                      ["build/reports/sub/../RO-1.md"]):
            with self.subTest(files=files):
                record = self.no_commit_lane("STATUS: PASS\nCOMMIT: none\nFILES: report\n", files)
                self.assertEqual((record["verdict"], record["n6"]["verdict"]), ("agree", "pass"))

    def test_neg_commit_none_without_a_files_list_blocks(self) -> None:
        for files in (ABSENT, None, "build/reports/RO-1.md", {"build/reports/RO-1.md": 1}, 0):
            with self.subTest(files=files):
                record = self.no_commit_lane("STATUS: PASS\nCOMMIT: none\n", files)
                self.assertEqual(record["n6"], {"verdict": "block", "reason":
                                                "COMMIT: none but the lane has no files grant"})
                self.assertEqual(record["verdict"], "disagree")

    def test_neg_commit_none_grant_escaping_build_reports_blocks(self) -> None:
        for entry in ("build/reports/../jarvis/x.py", "build\\reports\\..\\jarvis\\x.py",
                      "build/reports/./../../x.py", "build/reports/..", "/build/reports/RO-1.md",
                      "C:/build/reports/RO-1.md", "Build/Reports/RO-1.md", "build/reportsx/a.md",
                      "", None, 7):
            with self.subTest(entry=entry):
                record = self.no_commit_lane("STATUS: PASS\nCOMMIT: none\n",
                                             ["build/reports/RO-1.md", entry])
                self.assertEqual(record["n6"], {"verdict": "block", "reason":
                                                f"COMMIT: none but the slice grants {entry}"})

    def test_neg_malformed_commit_still_blocks(self) -> None:
        sha = FIX_SHA
        for report, reason in (
                (f"STATUS: PASS\nCOMMIT: {sha[:7]}\n", "report needs exactly one 40-hex COMMIT"),
                (f"STATUS: PASS\nCOMMIT: {sha} (main)\n", "report needs exactly one 40-hex COMMIT"),
                (f"STATUS: PASS\nBRANCH: x COMMIT: {sha}\n", "report needs exactly one 40-hex COMMIT"),
                (f"```\nSTATUS: PASS\nCOMMIT: {sha}\n```\n", "report says ```"),
                (f"STATUS: PASS\nCOMMIT: {sha}\nCOMMIT: {sha}\n", "report needs exactly one 40-hex COMMIT"),
                (f"STATUS: PASS\nCOMMIT: none\nCOMMIT: {sha}\n", "report needs exactly one 40-hex COMMIT"),
                ("STATUS: PASS\nCOMMIT: none\nCOMMIT: none\n", "report needs exactly one 40-hex COMMIT"),
                ("STATUS: PASS\nCOMMIT: none(read-only)\n", "report needs exactly one 40-hex COMMIT"),
                ("STATUS: PASS\nCOMMIT:none\n", "report needs exactly one 40-hex COMMIT"),
                ("STATUS: PASS\nCOMMIT: None\n", "report needs exactly one 40-hex COMMIT"),
                ("```\nSTATUS: PASS\nCOMMIT: none\n", "report says ```")):
            with self.subTest(report=report):
                record = self.no_commit_lane(report, ["build/reports/RO-1.md"])
                self.assertEqual(record["n6"], {"verdict": "block", "reason": reason})

    def test_neg_report_file_with_text_after_a_foreign_line_break_blocks(self) -> None:
        for mark in ("\u2028", "\x85", "\x0c"):
            with self.subTest(mark=ascii(mark)):
                record = self.no_commit_lane(
                    f"STATUS: PASS\nCOMMIT: none (x){mark}committed 1234567abc\nFILES: none\n",
                    ["build/reports/RO-1.md"])
                self.assertEqual(record["n6"], {"verdict": "block",
                                                "reason": "report needs exactly one 40-hex COMMIT"})

    def test_neg_commit_none_on_a_code_lane_blocks(self) -> None:
        record = self.no_commit_lane("STATUS: PASS\nCOMMIT: none\n",
                                     ["build/reports/RO-1.md", "jarvis/n6_shadow.py"])
        self.assertEqual(record["n6"], {"verdict": "block",
                                        "reason": "COMMIT: none but the slice grants jarvis/n6_shadow.py"})
        self.assertEqual(record["verdict"], "disagree")

    def test_neg_commit_none_still_needs_state_and_chain(self) -> None:
        lanes = json.loads((self.conveyor / "lanes.json").read_text(encoding="utf-8"))
        lanes["CDX-N6-01"]["files"] = []
        lanes["N6-01"]["files"] = []  # a grant, so the chain is what blocks
        (self.conveyor / "lanes.json").write_text(json.dumps(lanes), encoding="utf-8")
        for lane in ("CDX-N6-01", "INT100B", "N6-01"):
            (self.root / "build" / "reports" / f"{lane}.md").write_text(
                "STATUS: PASS\nCOMMIT: none\n", encoding="utf-8")
        records = self.by_lane()
        self.assertEqual(records["CDX-N6-01"]["n6"]["verdict"], "block")  # lane state BLOCKED
        self.assertEqual(records["INT100B"]["n6"]["verdict"], "block")    # lane state DROPPED
        self.assertEqual(records["N6-01"]["n6"]["verdict"], "block")      # CDX-N6-01 chained, BLOCKED
        self.assertIn("chained check CDX-N6-01", records["N6-01"]["n6"]["reason"])

    def test_default_verdicts_unchanged_without_commit_none(self) -> None:
        got = {lane: (r["verdict"], r["n6"]["verdict"], r["n6"]["reason"])
               for lane, r in self.by_lane().items()}
        self.assertEqual(got["N6-01FIX"], ("unknown", "unknown", "no independent sha (git head)"))
        self.assertEqual(got["CDX-N6-01"][:2], ("agree", "block"))
        self.assertEqual(got["INT100B"][:2], ("agree", "block"))

    def first_sweep_lane(self, lane: str, report: str) -> dict[str, object]:
        """A real first-sweep lane: finished PASS, report-only grant, no chain event, no git head."""
        lanes = json.loads((self.conveyor / "lanes.json").read_text(encoding="utf-8"))
        lanes[lane] = {"finished": True, "status": "PASS", "files": [f"build/reports/{lane}.md"]}
        (self.conveyor / "lanes.json").write_text(json.dumps(lanes), encoding="utf-8")
        self.declare(*lanes)
        (self.root / "build" / "reports" / f"{lane}.md").write_text(report, encoding="utf-8")
        return self.by_lane(head=lambda lane: None)[lane]

    def assert_first_sweep_pass(self, record: dict[str, object]) -> None:
        # N6-REGR1: the 2026-11-12 06:42 sweep said "report needs exactly one 40-hex COMMIT" here.
        self.assertEqual(record["verdict"], "agree")
        self.assertEqual(record["conveyor"], {"verdict": "pass", "reason": "lane finished PASS"})
        self.assertEqual(record["n6"], {"verdict": "pass", "reason":
                                        "no-commit report, lane state and report-only grant agree"})

    def test_botaudit_first_sweep_candidate_now_passes(self) -> None:
        report = ("STATUS: PASS\nFINDINGS: 9\n  F1 the graduation % only measures key 1\n"
                  "  F9 asks have no agreement measurement at all\n"
                  "BRANCH: worktree-BOTAUDIT (base main 23316741, no commits)\n"
                  "COMMIT: none\n"
                  "FILES: build/reports/BOTAUDIT.md (gitignored)\n"
                  "RUNS: analysis scripts only, read-only, no tests\n")
        self.assert_first_sweep_pass(self.first_sweep_lane("BOTAUDIT", report))

    def test_cdxint74b_first_sweep_candidate_now_passes(self) -> None:
        report = ("STATUS: PASS\nLANE: CDXINT74B\n"
                  "SCOPE: JULESWAITFIX c1471d33 (on JULESWAIT e98aaf29) + SPEEDWARM2D a410df32\n"
                  "BRANCH: worktree-CDXINT74B (report-only; source read from main checkout)\n"
                  "COMMIT: none\n"
                  "FILES: build/reports/CDXINT74B.md (worktree-CDXINT74B)\n"
                  "RUNS: Codex 1 call (rc=0); no tests run (read-only lane)\n")
        self.assert_first_sweep_pass(self.first_sweep_lane("CDXINT74B", report))

    def test_clrev82_first_sweep_candidate_now_passes(self) -> None:
        report = ("STATUS: PASS\n"
                  "BRANCH: worktree-CLREV82 (read-only review, no commits; base main 104e0fb2)\n"
                  "COMMIT: none\n"
                  "FILES: build/reports/CLREV82.md only\n"
                  "RUNS: python -m unittest tests.test_work_controls ... Ran 26 tests OK\n"
                  "CHANGED ASSERTS: none\nADJACENT FILES: none touched\n")
        self.assert_first_sweep_pass(self.first_sweep_lane("CLREV82", report))

    def test_the_four_refused_report_only_slices_now_agree(self) -> None:
        # N6NONEFORM1: the COMMIT lines of the four finished slices N6 blocked on 20-21 Dec
        for lane, line in (("TESTMAP1", "COMMIT: none (read-only)"),
                           ("FIRSTPASS1", "COMMIT: none (read-only)"),
                           ("SYSMAP3", "COMMIT: none (read-only analysis, T1)"),
                           ("BUILDINV1", "COMMIT: none (read-only lane)")):
            with self.subTest(lane=lane):
                self.assert_first_sweep_pass(self.first_sweep_lane(lane, f"STATUS: PASS\n{line}\n"))

    def test_neg_never_opens_the_live_db(self) -> None:
        paths: list[Path] = []

        def tracing(path: Path) -> str:
            paths.append(path)
            return path.read_text(encoding="utf-8")

        with mock.patch("sqlite3.connect", side_effect=AssertionError("db opened")):
            n6_shadow.compare(self.root, clock=clock, read=tracing)
        self.assertTrue(paths)
        self.assertFalse(any("jarvis.db" in str(p) for p in paths))


OPEN = {"operator_pause": False, "memory": {"free_gb": 8.0, "held": False},
        "quota": {"used_pct": 10, "line_pct": 10, "hour": 12}}


def guarded_bytes(path: Path) -> bytes:
    """The N6SNAP1 byte read: guarded, read-only, capped as the runner caps it."""
    with _guard(path).open("rb") as source:
        return source.read(n6_shadow.SNAP_MAX_BYTES + 1)


class NoCommitRemarkTests(unittest.TestCase):
    """N6NONEFORM1: ``COMMIT: none (remark)`` is the no-commit form, and nothing wider is."""

    REFUSED = ("block", "report needs exactly one 40-hex COMMIT")
    PASSED = ("pass", "no-commit report, lane state and report-only grant agree")

    def judge(self, *commits: str, files: object = ("build/reports/RO-1.md",),
              checks: dict[str, object] | None = None) -> tuple[str, str]:
        """N6's verdict on finished PASS lane RO-1; ``checks`` maps chained check id -> lane state."""
        lane: dict[str, object] = {"finished": True, "status": "PASS"}
        if files is not ABSENT:
            lane["files"] = list(files) if isinstance(files, tuple) else files
        lanes = {"RO-1": lane, **{k: v for k, v in (checks or {}).items() if v is not None}}
        events = tuple({"event": "chain", "src": "RO-1", "id": check} for check in checks or {})
        report = "\n".join(("STATUS: PASS", "BRANCH: x", *commits, "FILES: report", ""))
        snap = n6_shadow.Snapshot(lanes, events, {"RO-1": report}, declared={"RO-1": ()})  # type: ignore[arg-type]
        return n6_shadow.n6_verdict(snap, "RO-1", lambda _lane: None)

    def test_no_commit_with_a_remark_passes_for_a_report_only_slice(self) -> None:
        for remark in ("(read-only)", "(read-only lane)", "(read-only analysis, T1)", "( x )",
                       "(salt okunur, değişiklik yok)", "(" + "x" * 198 + ")"):
            with self.subTest(remark=remark[:40]):
                self.assertEqual(self.judge(f"COMMIT: none {remark}"), self.PASSED)

    def test_neg_no_commit_with_a_remark_and_code_grant_blocks(self) -> None:
        line = "COMMIT: none (read-only)"
        self.assertEqual(self.judge(line, files=("build/reports/RO-1.md", "jarvis/x.py")),
                         ("block", "COMMIT: none but the slice grants jarvis/x.py"))
        for files in (ABSENT, None, "build/reports/RO-1.md"):
            with self.subTest(files=str(files)[:40]):
                self.assertEqual(self.judge(line, files=files),
                                 ("block", "COMMIT: none but the lane has no files grant"))

    def test_neg_remark_form_waits_for_every_chained_check(self) -> None:
        line = "COMMIT: none (read-only)"
        for state, want in (
                ({"status": "BLOCKED", "finished": True}, ("block", "chained check RO-1-CHK BLOCKED")),
                ({"status": "RUNNING", "finished": False}, ("unknown", "chained check RO-1-CHK pending")),
                (None, ("unknown", "chained check RO-1-CHK pending")),
                ({"status": "PASS", "finished": True}, self.PASSED)):
            with self.subTest(state=state):
                self.assertEqual(self.judge(line, checks={"RO-1-CHK": state}), want)

    def test_neg_sha_in_the_remark_blocks(self) -> None:
        for word in (FIX_SHA, FIX_SHA[:7], FIX_SHA[:12], FIX_SHA[:7].upper(), "20261221",
                     f"base_{FIX_SHA[:7]}", f"base={FIX_SHA[:8]};", f"x..{FIX_SHA[:7]}"):
            with self.subTest(word=word):
                self.assertEqual(self.judge(f"COMMIT: none (base {word})"), self.REFUSED)
                self.assertEqual(self.judge(f"COMMIT: none ({word})"), self.REFUSED)
        for word in (FIX_SHA[:6], "g" + FIX_SHA[:7], FIX_SHA[:7] + "z"):  # too short, or no hex word
            with self.subTest(word=word):
                self.assertEqual(self.judge(f"COMMIT: none (base {word})"), self.PASSED)

    def test_neg_two_commit_lines_block(self) -> None:
        remark = "COMMIT: none (read-only)"
        for other in (remark, "COMMIT: none", f"COMMIT: {FIX_SHA}", "COMMIT:"):
            for pair in ((remark, other), (other, remark)):
                with self.subTest(pair=pair):
                    self.assertEqual(self.judge(*pair), self.REFUSED)

    def test_neg_text_without_brackets_blocks(self) -> None:
        for line in ("COMMIT: none read-only", "COMMIT: none, report-only", "COMMIT: none yet",
                     "COMMIT: none; PUSHED: no", "COMMIT: none.", "COMMIT: none ",
                     "COMMIT: none(read-only)", "COMMIT: none  (read-only)", "COMMIT: none\t(read-only)",
                     "COMMIT: none [read-only]", "COMMIT: none (read-only", "COMMIT: none read-only)",
                     "COMMIT: none (read-only).", "COMMIT: none (read-only) ",
                     "COMMIT: none (read-only) (T1)", "COMMIT: none (read (only))",
                     "COMMIT: none ()", "COMMIT: none ( )", "COMMIT: none (read\u2028only)",
                     "COMMIT:  none (read-only)", "COMMIT: None (read-only)",
                     "COMMIT: NONE (read-only)"):
            with self.subTest(line=line):
                self.assertEqual(self.judge(line), self.REFUSED)
        # another case of the label is not a COMMIT line at all
        self.assertEqual(self.judge("Commit: none (read-only)"), self.REFUSED)

    def test_neg_overlong_remark_blocks(self) -> None:
        for size in (201, 5000):
            with self.subTest(size=size):
                self.assertEqual(self.judge("COMMIT: none (" + "x" * (size - 2) + ")"), self.REFUSED)

    def test_neg_text_after_a_foreign_line_break_blocks(self) -> None:
        # N6NONEFORM1FIX F1: splitlines() ended the COMMIT line at each of these, "\n" alone ends it
        for mark in ("\u2028", "\u2029", "\x85", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\r"):
            for tail in ("committed 1234567abc", "tail", "", f"COMMIT: {FIX_SHA}"):
                for line in ("COMMIT: none (x)", "COMMIT: none"):
                    if mark == "\r" and not tail:
                        continue  # "\r\n" is a plain line end
                    with self.subTest(mark=ascii(mark), tail=tail[:20], line=line):
                        self.assertEqual(self.judge(f"{line}{mark}{tail}"), self.REFUSED)
            for line in (f"COMMIT: {FIX_SHA}{mark}tail", f"COMMIT:{mark}{FIX_SHA}",
                         f"COMMIT: {mark} {FIX_SHA}", f"COMMIT: {FIX_SHA}{mark} "):
                with self.subTest(mark=ascii(mark), line=ascii(line)[:20]):
                    self.assertEqual(self.judge(line), self.REFUSED)
        for line in ("COMMIT: none (x)", "COMMIT: none"):
            with self.subTest(line=line, end="CRLF"):
                self.assertEqual(self.judge(line + "\r"), self.PASSED)
                self.assertEqual(self.judge(line + "\r\r"), self.REFUSED)

    def test_neg_commit_line_behind_a_foreign_line_break_still_counts(self) -> None:
        # refused before the split changed: a second COMMIT line inside another physical line
        for mark in ("\u2028", "\x85", "\x0c", "\r"):
            for line in ("COMMIT: none (x)", "COMMIT: none", f"COMMIT: {FIX_SHA}"):
                with self.subTest(mark=ascii(mark), line=line[:20]):
                    self.assertEqual(self.judge(line, f"NOTE: x{mark}COMMIT: {FIX_SHA}"), self.REFUSED)

    def test_neg_character_outside_the_closed_set_blocks(self) -> None:
        # N6NONEFORM1FIX F2: Kelvin sign, long s, e acute; then forms the review did not name
        for char in ("\u212a", "\u017f", "\u00e9", "\u0430", "\uff11", "\u0660", "\u0307", "\u200b",
                     "\u00a0", "\u2014", "\u202e", "\ufeff", "\ufffd", "\ud800", "\U0001f600", "\t",
                     "\x00", "\x1f", "\x7f", "\x80", "\uff08"):
            for remark in (f"{char}deadbee", f"deadbee{char}", f"{char}read-only", f"read{char}only",
                           f"read-only{char}", char):
                with self.subTest(char=ascii(char), remark=ascii(remark)):
                    self.assertEqual(self.judge(f"COMMIT: none ({remark})"), self.REFUSED)

    def test_every_character_of_the_closed_set_passes(self) -> None:
        turkish = "\u00e7\u011f\u0131\u00f6\u015f\u00fc\u00c7\u011e\u0130\u00d6\u015e\u00dc"
        for char in [chr(code) for code in range(0x20, 0x7F) if chr(code) not in "()"] + list(turkish):
            with self.subTest(char=ascii(char)):
                self.assertEqual(self.judge(f"COMMIT: none (x{char}y)"), self.PASSED)
        self.assertEqual(self.judge(f"COMMIT: none ({turkish})"), self.PASSED)
        for char in turkish:  # a letter beside it: no hex word of its own
            for word in (f"{char}deadbee", f"deadbee{char}"):
                with self.subTest(word=ascii(word)):
                    self.assertEqual(self.judge(f"COMMIT: none ({word})"), self.PASSED)
                    self.assertEqual(self.judge(f"COMMIT: none ({word} deadbee)"), self.REFUSED)


class N6ShadowSnapTests(unittest.TestCase):
    """N6SNAP1 surface of jarvis/n6_shadow.py: snap_id_ok and load(read_bytes=...)."""

    setUp = N6ShadowTests.setUp
    declare = N6ShadowTests.declare

    def report(self, lane: str = "CDX-N6-01") -> Path:
        return self.root / "build" / "reports" / f"{lane}.md"

    def test_snap_id_ok_takes_plain_slice_ids(self) -> None:
        for lane in ("N6-01", "CDX-N6-01", "INT100B", "a", "N6SNAP1-PS", "x_y", "9" * 64,
                     "CON1X", "console", "nullable", "COM", "LPT", "com10"):
            self.assertTrue(n6_shadow.snap_id_ok(lane), lane)

    def test_neg_snap_id_ok_refuses_every_path_or_device_shape(self) -> None:
        bad: list[object] = [
            None, 7, b"N6-01", ["N6-01"], "",                       # not a str / empty
            "N6.01", "..", ".", "a/b", "a\\b", "C:", "C:x", "/abs",  # dot, separators, drive
            "_x", "-x", "9" * 65, "N6 01", "N6-01\n", "\tN6",       # lead char, length, space
            "con", "CON", "Prn", "aux", "NUL", "com1", "COM9", "lpt1", "LPT9",  # devices, any case
            "N6А01", "СON", "Ｎ6", "N6０", "COM¹", "N6​01",  # unicode
        ]
        for lane in bad:
            self.assertFalse(n6_shadow.snap_id_ok(lane), repr(lane))

    def test_read_bytes_keeps_the_exact_bytes_and_decodes_them_once(self) -> None:
        data = b"\xef\xbb\xbfSTATUS: PASS\r\nline two\rend caf\xc3\xa9\n"
        self.report().write_bytes(data)
        calls: list[str] = []

        def counted(path: Path) -> bytes:
            calls.append(path.name)
            return guarded_bytes(path)

        def text_read(path: Path) -> str:
            self.assertNotEqual(path.parent.name, "reports", "reports must not be read as text")
            return guarded(path)
        snap = n6_shadow.load(self.root, read=text_read, read_bytes=counted)
        self.assertEqual(snap.raw["CDX-N6-01"], data)
        self.assertEqual(snap.reports["CDX-N6-01"], "STATUS: PASS\nline two\nend café\n")
        self.assertEqual(sorted(calls), sorted(f"{lane}.md" for lane in snap.lanes))
        self.assertEqual(snap.unreadable, {})
        legacy = n6_shadow.load(self.root, read=guarded)
        self.assertEqual(legacy.raw, {})  # the text-only path keeps no bytes

    def test_neg_bad_utf8_bytes_make_only_that_lane_unreadable(self) -> None:
        for data in (b"STATUS: PASS \xff\n", b"\xc3", "STATUS: PASS\n".encode("utf-16")):
            self.report().write_bytes(data)
            snap = n6_shadow.load(self.root, read=guarded, read_bytes=guarded_bytes)
            self.assertEqual(snap.unreadable.keys(), {"CDX-N6-01"}, repr(data[:20]))
            self.assertTrue(snap.unreadable["CDX-N6-01"].startswith("UnicodeDecodeError"))
            self.assertIsNone(snap.reports["CDX-N6-01"])
            self.assertEqual(snap.raw["CDX-N6-01"], data)  # the judged bytes stay as evidence for _keep

    def test_neg_cap_is_exact_and_an_oversize_report_is_never_parsed(self) -> None:
        head = b"STATUS: PASS\n"
        cap = n6_shadow.SNAP_MAX_BYTES
        self.report().write_bytes(head + b" " * (cap - len(head)))  # exactly the cap: judged
        snap = n6_shadow.load(self.root, read=guarded, read_bytes=guarded_bytes)
        self.assertNotIn("CDX-N6-01", snap.unreadable)
        self.assertTrue(str(snap.reports["CDX-N6-01"]).startswith("STATUS: PASS"))
        self.assertEqual(len(snap.raw["CDX-N6-01"]), cap)
        with self.report().open("ab") as tail:
            tail.write(b" ")  # one byte over
        real = n6_shadow._decode  # pyright: ignore[reportPrivateUsage]

        def only_capped(data: bytes) -> str:
            if len(data) > cap:
                raise AssertionError("an oversize report was parsed")
            return real(data)
        with mock.patch.object(n6_shadow, "_decode", side_effect=only_capped):
            snap = n6_shadow.load(self.root, read=guarded, read_bytes=guarded_bytes)
        self.assertIsNone(snap.reports["CDX-N6-01"])
        self.assertEqual(snap.unreadable["CDX-N6-01"], f"report over {cap} bytes")
        self.assertEqual(len(snap.raw["CDX-N6-01"]), cap + 1)  # the runner marks it snap_oversize

    def test_neg_missing_or_refused_report_keeps_no_bytes(self) -> None:
        self.report().unlink()

        def refused(path: Path) -> bytes:
            if path.name == "INT100B.md":
                raise PermissionError("guard refused")
            return guarded_bytes(path)
        snap = n6_shadow.load(self.root, read=guarded, read_bytes=refused)
        self.assertIsNone(snap.reports["CDX-N6-01"])
        self.assertNotIn("CDX-N6-01", snap.raw)
        self.assertNotIn("CDX-N6-01", snap.unreadable)
        self.assertEqual(snap.unreadable, {"INT100B": "PermissionError: guard refused"})
        self.assertNotIn("INT100B", snap.raw)


def supervised(**changes: object):
    """The G02 decide callback: the real supervisor over a fixed Situation, no files read."""
    from jarvis.work_supervisor import DEFAULT_POLICY, Situation, supervise

    def decide(_event: dict[str, object]) -> object:
        return supervise(Situation.from_dict({**OPEN, "policy": DEFAULT_POLICY, **changes}))
    return decide


class N6ShadowSuperviseTests(unittest.TestCase):
    """G02: supervise over a read-only snapshot, its decisions against the conveyor's events."""

    def setUp(self) -> None:
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.conveyor = self.root / "build" / "conveyor"
        self.conveyor.mkdir(parents=True)
        (self.conveyor / "lanes.json").write_text("{}", encoding="utf-8")
        self.events([{"event": "dispatch", "lane": "A1", "id": "A1"},
                     {"event": "lane_done", "lane": "A1"},
                     {"event": "disk_hold", "free_gb": 2.0},
                     {"event": "outage_hold", "why": "x", "lanes": []},
                     {"event": "pace_gate", "reason": "quota 90% vs line 50%"},
                     {"event": "pace_gate", "reason": ""},
                     {"event": "lease_hold"}, {"event": "memory_unknown"}])

    def events(self, rows: list[object]) -> None:
        (self.conveyor / "events.jsonl").write_text(
            "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

    def run_shadow(self, decide: object) -> dict[str, object]:
        return n6_shadow.supervise_shadow(self.root, clock=clock, read=guarded,
                                          decide=decide)  # type: ignore[arg-type]

    def verdicts(self, decide: object) -> list[tuple[str, str, str]]:
        return [(r["kind"], r["conveyor"]["verdict"], r["verdict"])
                for r in self.run_shadow(decide)["records"]]  # type: ignore[index]

    def test_open_situation_agrees_with_dispatch_and_false_passes_holds(self) -> None:
        self.assertEqual(self.verdicts(supervised()), [
            ("dispatch", "start", "agree"),
            ("disk_hold", "hold", "false_pass"),
            ("outage_hold", "hold", "false_pass"),
            ("pace_gate", "hold", "false_pass"),  # the empty-reason release is not an event
        ])

    def test_operator_pause_wins_r25(self) -> None:
        got = self.run_shadow(supervised(operator_pause=True))
        self.assertEqual([r["verdict"] for r in got["records"]],  # type: ignore[index]
                         ["disagree", "agree", "agree", "agree"])
        self.assertIn("operator.pause", got["records"][0]["n6"]["reason"])  # type: ignore[index]

    def test_memory_wait_holds(self) -> None:
        got = self.verdicts(supervised(memory={"free_gb": 1.0, "held": False}))
        self.assertEqual([v for _k, _c, v in got], ["disagree", "agree", "agree", "agree"])

    def test_record_shape_totals_and_agreement(self) -> None:
        got = self.run_shadow(supervised())
        self.assertEqual(got["ts"], "2026-11-07T12:00:00+00:00")
        self.assertEqual(got["records"][0], {  # type: ignore[index]
            "ts": "2026-11-07T12:00:00+00:00", "verdict": "agree", "event": 1, "kind": "dispatch",
            "lane": "A1", "conveyor": {"verdict": "start", "reason": "dispatch"},
            "n6": {"verdict": "start", "reason": "dispatch pace.on_line"}})
        self.assertEqual(got["totals"], {"agree": 1, "disagree": 0, "false_pass": 3,
                                         "excluded": 0, "unknown": 0})
        self.assertEqual(got["agreement"], 0.25)
        self.assertEqual(json.loads(json.dumps(got)), got)  # log-ready for N6.note

    # N6ROWG02FIX: "non_claude_only" (no pacing line) is judged against the dispatched lane's worker.
    PACE = {"quota": {"used_pct": 10, "line_pct": None, "hour": 12}}

    def lanes(self, worker: object = "absent") -> None:
        state = {} if worker == "absent" else {"worker": worker}
        (self.conveyor / "lanes.json").write_text(json.dumps({"A1": state}), encoding="utf-8")

    def test_non_claude_only_holds_a_claude_dispatch_and_agrees_only_with_pace_gate(self) -> None:
        for worker in ("absent", "claude"):
            with self.subTest(worker=worker):
                self.lanes(worker)
                got = self.run_shadow(supervised(**self.PACE))
                self.assertEqual([(r["kind"], r["verdict"]) for r in got["records"]], [  # type: ignore[index]
                    ("dispatch", "disagree"), ("disk_hold", "false_pass"),
                    ("outage_hold", "false_pass"), ("pace_gate", "agree")])
                self.assertIn("pace.unknown_line", got["records"][3]["n6"]["reason"])  # type: ignore[index]
                self.assertIn("non-claude worker at disk_hold",
                              got["records"][1]["n6"]["reason"])  # type: ignore[index]
                self.assertEqual(got["agreement"], 0.25)

    def test_non_claude_only_starts_codex_and_jules(self) -> None:
        for worker in ("codex", "jules"):
            with self.subTest(worker=worker):
                self.lanes(worker)
                got = self.verdicts(supervised(**self.PACE))
                self.assertEqual(got, [("dispatch", "start", "agree"),
                                       ("disk_hold", "hold", "false_pass"),
                                       ("outage_hold", "hold", "false_pass"),
                                       ("pace_gate", "hold", "agree")])

    def test_neg_non_claude_only_all_worker_holds_false_pass_whatever_lane_key(self) -> None:
        # a lane key on a hold never routes it to a worker: disk/outage stop all, pace_gate only Claude
        for worker in ("absent", "claude", "codex", "auto"):
            for lane in ("A1", "B9", None, 7, ["A1"]):
                with self.subTest(worker=worker, lane=lane):
                    self.lanes(worker)
                    self.events([{"event": "disk_hold", "lane": lane}, {"event": "outage_hold", "lane": lane},
                                 {"event": "pace_gate", "reason": "q", "lane": lane}])
                    self.assertEqual(self.verdicts(supervised(**self.PACE)), [
                        ("disk_hold", "hold", "false_pass"), ("outage_hold", "hold", "false_pass"),
                        ("pace_gate", "hold", "agree")])

    def test_neg_non_claude_only_kind_variants(self) -> None:
        decision = SimpleNamespace(constraint="non_claude_only", action="dispatch", rule_id="pace.unknown_line")
        for kind in ("Disk_Hold", "disk_hold ", "outage-hold", "pace_gate", "dispatch", "", None, 1,
                     ["disk_hold"], ("disk_hold",), {"disk_hold": 1}):
            with self.subTest(kind=kind):  # only the exact all-worker kinds start; nothing raises
                self.assertEqual(n6_shadow.n6_act(decision, None, kind)[0], "hold")
        for kind in ("disk_hold", "outage_hold"):
            with self.subTest(kind=kind):
                self.assertEqual(n6_shadow.n6_act(decision, "claude", kind)[0], "start")
        self.events([{"event": "Disk_Hold"}, {"event": "OUTAGE_HOLD"}, {"event": "disk_hold "}])
        self.assertEqual(self.verdicts(supervised(**self.PACE)), [])  # not conveyor holds: no record

    def test_all_worker_holds_unchanged_for_any_and_none(self) -> None:
        for kind in ("disk_hold", "outage_hold"):
            for constraint, act in (("any", "start"), ("none", "hold")):
                with self.subTest(kind=kind, constraint=constraint):
                    decision = SimpleNamespace(constraint=constraint, action="a", rule_id="r")
                    self.assertEqual(n6_shadow.n6_act(decision, "codex", kind), (act, "a r"))

    def test_neg_non_claude_only_unknown_worker_fails_closed(self) -> None:
        def check(value: object) -> None:
            self.lanes(value)
            self.assertEqual(self.verdicts(supervised(**self.PACE))[0], ("dispatch", "start", "disagree"))
        each(self, ["auto", "", "Codex", " codex", "codex ", "JULES", "cоdex", "codex\x00",
                    None, 1, True, ["codex"], {"codex": 1}, *HOSTILE_TEXT[:3]], check)

    def test_neg_non_claude_only_dispatch_lane_unknown_holds(self) -> None:
        self.lanes("codex")
        for lane in ("B9", None, 7, ["A1"]):
            with self.subTest(lane=lane):
                self.events([{"event": "dispatch", "lane": lane, "id": "A1"}])
                self.assertEqual(self.verdicts(supervised(**self.PACE)), [("dispatch", "start", "disagree")])

    def test_worker_does_not_change_any_or_none(self) -> None:
        self.lanes("claude")
        self.assertEqual(self.verdicts(supervised())[0], ("dispatch", "start", "agree"))
        self.lanes("codex")
        self.assertEqual(self.verdicts(supervised(operator_pause=True))[0], ("dispatch", "start", "disagree"))

    def test_no_scheduling_events_gives_no_agreement(self) -> None:
        self.events([{"event": "lane_done", "lane": "A1"}])
        got = self.run_shadow(supervised())
        self.assertEqual((got["records"], got["agreement"]), ([], None))

    def test_neg_malformed_situation_is_unknown_never_raises(self) -> None:
        got = self.run_shadow(supervised(fix={"x": 1}))  # Situation.from_dict raises ValueError
        self.assertEqual({r["verdict"] for r in got["records"]}, {"unknown"})  # type: ignore[index]
        self.assertIsNone(got["agreement"])

    def test_neg_decide_returns_wrong_type_is_unknown(self) -> None:
        from jarvis.work_supervisor import supervise

        def check(value: object) -> None:
            got = self.run_shadow(lambda _e: value)
            self.assertEqual({r["verdict"] for r in got["records"]}, {"unknown"})  # type: ignore[index]
        each(self, (*HOSTILE_NUMBERS, *HOSTILE_TEXT[:3], {"constraint": "any"}), check)
        # supervise itself refuses a non-Situation with constraint "none": a hold, never a start
        got = self.verdicts(lambda e: supervise(e))  # type: ignore[arg-type]
        self.assertEqual(got[0], ("dispatch", "start", "disagree"))

    def test_neg_decide_raising_type_error_is_unknown(self) -> None:
        def boom(_event: object) -> object:
            raise TypeError("bad")
        self.assertEqual({v for _k, _c, v in self.verdicts(boom)}, {"unknown"})

    def test_neg_wrong_type_event_fields(self) -> None:
        def check(value: object) -> None:
            self.events([{"event": "dispatch", "lane": value}, {"event": "pace_gate", "reason": value},
                         {"event": value}])
            got = self.run_shadow(supervised())
            self.assertEqual(got["records"][0]["lane"], None)  # type: ignore[index]
            self.assertEqual(len(got["records"]), 1)  # type: ignore[arg-type]
        each(self, [v for v in HOSTILE_NUMBERS if not isinstance(v, str)] + [[], {}, [1]], check)

    def test_neg_decide_cannot_mutate_the_snapshot(self) -> None:
        def mutate(event: dict[str, object]) -> object:
            event["event"] = "dispatch"
            event["lane"] = "ZZ"
            return supervised()(event)
        got = self.run_shadow(mutate)
        self.assertEqual([r["kind"] for r in got["records"]],  # type: ignore[index]
                         ["dispatch", "disk_hold", "outage_hold", "pace_gate"])

    def test_neg_corrupt_ledger_raises_torn(self) -> None:
        (self.conveyor / "events.jsonl").write_text('{"event": "dispatch"\n', encoding="utf-8")
        with self.assertRaises(n6_shadow.TornSnapshot):
            self.run_shadow(supervised())
        (self.conveyor / "lanes.json").unlink()
        with self.assertRaises(FileNotFoundError):
            self.run_shadow(supervised())

    def test_neg_race_lanes_moving_raises_torn(self) -> None:
        seen: list[Path] = []

        def moving(path: Path) -> str:
            text = guarded(path)
            seen.append(path)
            if path.name == "lanes.json" and seen.count(path) == 2:
                return '{"A1": {}}'
            return text
        with self.assertRaises(n6_shadow.TornSnapshot):
            n6_shadow.supervise_shadow(self.root, clock=clock, read=moving, decide=supervised())

    def test_neg_never_writes_under_build_conveyor(self) -> None:
        before = sorted((p.name, hashlib.sha256(p.read_bytes()).hexdigest())
                        for p in self.conveyor.iterdir())
        refuse = mock.Mock(side_effect=AssertionError("shadow wrote a file"))
        with mock.patch.object(Path, "write_text", refuse), \
                mock.patch.object(Path, "write_bytes", refuse), \
                mock.patch.object(Path, "mkdir", refuse), mock.patch.object(Path, "touch", refuse):
            self.run_shadow(supervised(operator_pause=True))
        after = sorted((p.name, hashlib.sha256(p.read_bytes()).hexdigest())
                       for p in self.conveyor.iterdir())
        self.assertEqual(before, after)


def _old_blocked(snap: n6_shadow.Snapshot, lane: str) -> str | None:
    """The pre-DETOX-N6SHADOWDIAG1 per-lane scan, kept as the oracle for chain_index."""
    for event in snap.events:
        if event.get("event") == "chain" and event.get("src") == lane:
            child = snap.lanes.get(str(event.get("id")))
            if child and child.get("finished") is True and child.get("status") in n6_shadow.BLOCK:
                return f"{event.get('id')} {child.get('status')}"
    return None


def _old_pending(snap: n6_shadow.Snapshot, lane: str) -> str | None:
    for event in snap.events:
        if event.get("event") == "chain" and event.get("src") == lane:
            child = snap.lanes.get(str(event.get("id")))
            if not child or child.get("finished") is not True:
                return str(event.get("id"))
    return None


class ChainIndexTests(unittest.TestCase):
    """DETOX-N6SHADOWDIAG1: one chain index per pass gives the per-lane scan's answers."""

    def assert_same(self, snap: n6_shadow.Snapshot) -> None:
        chains = n6_shadow.chain_index(snap)
        for lane in snap.lanes:
            for given in (chains, None):
                self.assertEqual(n6_shadow._blocked_child(snap, lane, given), _old_blocked(snap, lane))
                self.assertEqual(n6_shadow._pending_child(snap, lane, given), _old_pending(snap, lane))

    def test_hostile_src_and_id_give_the_old_scan_answers(self) -> None:
        def check(value: object) -> None:
            lanes: dict[str, dict[str, object]] = {
                "L": {"finished": True, "status": "PASS"},
                "C": {"finished": True, "status": "BLOCKED"},
                str(value): {"finished": True, "status": "STUCK"}}
            events = ({"event": "chain", "src": value, "id": "C"},
                      {"event": "chain", "src": "L", "id": value},
                      {"event": "chain", "src": "L", "id": "C"},
                      {"event": "chain", "src": str(value), "id": "missing"},
                      {"event": "ci", "src": "L", "id": "C"},
                      {"src": "L", "id": value})
            self.assert_same(n6_shadow.Snapshot(lanes, events, {}))
        each(self, HOSTILE_TEXT + HOSTILE_NUMBERS + (None, ["L"], {"L": 1}), check)

    def test_first_child_in_event_order_wins(self) -> None:
        lanes: dict[str, dict[str, object]] = {
            "L": {"finished": True, "status": "PASS"}, "P": {"finished": False},
            "X": {"finished": True, "status": "BLOCKED"}, "Y": {"finished": True, "status": "STUCK"}}
        events = tuple({"event": "chain", "src": "L", "id": i} for i in ("Y", "P", "gone", "X"))
        snap = n6_shadow.Snapshot(lanes, events, {})
        self.assert_same(snap)
        self.assertEqual(n6_shadow.chain_index(snap), {"L": ["Y", "P", "gone", "X"]})
        self.assertEqual(n6_shadow._blocked_child(snap, "L"), "Y STUCK")
        self.assertEqual(n6_shadow._pending_child(snap, "L", n6_shadow.chain_index(snap)), "P")

    def test_compare_judges_a_given_snapshot_without_reading(self) -> None:
        snap = n6_shadow.Snapshot({"L": {"finished": True, "status": "BLOCKED"}}, (), {"L": None})
        read = mock.Mock(side_effect=AssertionError("read"))
        result = n6_shadow.compare("unused", clock=clock, read=read, snap=snap)
        self.assertEqual([r["verdict"] for r in result["records"]], ["agree"])
        read.assert_not_called()


class ChainIndexOracleTests(unittest.TestCase):
    """N6SHADOWFIX3: verdicts with a prebuilt index equal the per-call rebuild on a busy snapshot."""

    def test_many_lanes_and_events_give_the_same_verdicts_with_and_without_chains(self) -> None:
        rng = random.Random(6)
        ids = [f"L{i}" for i in range(40)]
        lanes: dict[str, dict[str, object]] = {}
        reports: dict[str, str | None] = {}
        heads: dict[str, str] = {}
        for i, lane in enumerate(ids):
            status = rng.choice(["PASS", "PASS", "BLOCKED", "STUCK", "MERGED"])
            lanes[lane] = {"finished": rng.random() > 0.15, "status": status}
            sha = f"{i:040x}"
            reports[lane] = rng.choice([f"STATUS: PASS\nCOMMIT: {sha}\n", f"STATUS: {status}\n", None])
            heads[lane] = rng.choice([sha, "f" * 40])
        events: list[dict[str, object]] = []
        for _ in range(400):
            src, child = rng.choice(ids), rng.choice(ids + ["gone-1", "gone-2"])
            events.append(rng.choice([{"event": "chain", "src": src, "id": child},
                                      {"event": "ci", "src": src, "id": child},
                                      {"event": "reader", "lane": src}]))
        snap = n6_shadow.Snapshot(lanes, tuple(events), reports, declared=dict.fromkeys(ids[:35], ()))
        chains = n6_shadow.chain_index(snap)
        seen = set()
        for lane in ids:
            truth = n6_shadow.conveyor_verdict(snap, lane)
            mine = n6_shadow.n6_verdict(snap, lane, heads.get)
            self.assertEqual(n6_shadow.conveyor_verdict(snap, lane, chains=chains), truth, lane)
            self.assertEqual(n6_shadow.n6_verdict(snap, lane, heads.get, chains=chains), mine, lane)
            seen |= {truth[0], mine[0]}
        self.assertEqual(seen, {"pass", "block", "excluded", "unknown"})


class TrainReadyTests(unittest.TestCase):
    """N6SHADOWREADY1: a lane in a train is judged only when the train landed or parked (a row is final)."""

    SHA = "a" * 40
    PASS: dict[str, object] = {"finished": True, "status": "PASS"}
    declared: tuple[str, ...] = ()

    def judge(self, *events: dict[str, object], **children: dict[str, object]) -> tuple[str, object, object]:
        """(compare verdict, conveyor pair, n6 pair) of the finished PASS lane L, which declares `declared`."""
        row_ = {"ts": "2026-12-20T19:02:47", "event": "chain", "src": "L", "sha": self.SHA}  # the ledger's shape
        snap = n6_shadow.Snapshot({"L": self.PASS, **children}, tuple({**row_, **e} for e in events),
                                  {"L": f"STATUS: PASS\nCOMMIT: {self.SHA}\n", **dict.fromkeys(children)},
                                  declared={"L": self.declared})
        read = mock.Mock(side_effect=AssertionError("read"))
        result = n6_shadow.compare("unused", clock=clock, read=read, head=lambda _l: self.SHA, snap=snap)
        row = next(r for r in result["records"] if r["lane"] == "L")
        conveyor, n6 = ((row[k]["verdict"], row[k]["reason"]) for k in ("conveyor", "n6"))
        # the callers without a prebuilt index must answer the same
        self.assertEqual(n6_shadow.conveyor_verdict(snap, "L"), conveyor)
        self.assertEqual(n6_shadow.n6_verdict(snap, "L", lambda _l: self.SHA), n6)
        return row["verdict"], conveyor, n6

    def assert_pending(self, got: tuple[str, object, object], child: str) -> None:
        reason = f"chained check {child} pending"
        self.assertEqual(got, ("excluded", ("excluded", reason), ("unknown", reason)))

    CLREV: dict[str, object] = {"step": "CLREV", "id": "CLREV_L"}
    CDX: dict[str, object] = {"step": "CDX", "id": "CDX_L"}
    READY: dict[str, object] = {"step": "TRAIN-READY", "id": "INT-L"}

    def test_neg_train_ready_waits_for_its_train(self) -> None:
        for src in ("L", "L,M", "M,L"):
            with self.subTest(src):
                got = self.judge(self.CLREV, self.CDX, {**self.READY, "src": src},
                                 CLREV_L=self.PASS, CDX_L=self.PASS)
                self.assert_pending(got, "TRAIN-READY INT-L")

    def test_neg_ready_then_red_train_never_passes(self) -> None:
        red, parked = self.train(1, step="TRAIN-RED"), self.train(2, "L", "TRAIN-PARKED")
        ride = (self.READY, self.train(1), red, self.READY, self.train(2, "L"))
        lanes = {"T1": self.RED, "T2": self.RED}
        waits = ("TRAIN-READY INT-L", "TRAIN T1", "TRAIN-RED T1", "TRAIN-READY INT-L", "TRAIN T2")
        for count, child in enumerate(waits, 1):
            with self.subTest(count):
                self.assert_pending(self.judge(*ride[:count], **lanes), child)
        self.assert_blocked(self.judge(*ride, parked, **lanes), "T2")

    HANDED = ("excluded", ("excluded", "handed to R1"), ("unknown", "chained check handed to R1 pending"))
    REBASE: dict[str, object] = {"step": "REBASE", "id": "R1"}

    def test_neg_a_lane_handed_to_a_rebase_lane_gets_no_row(self) -> None:
        def step(name: str, src: str, cid: str) -> dict[str, object]:
            return {"step": name, "src": src, "id": cid}
        push: dict[str, object] = {"event": "push", "sha": self.SHA}
        green: dict[str, object] = {**self.GREEN, "ci": {"sha": self.SHA}}
        later: dict[str, tuple[dict[str, object], ...]] = {
            "nothing": (), "its reviews": (step("CLREV", "R1", "C1"), step("CDX", "R1", "X1")),
            "its INT": (step("INT", "R1", "I1"), push), "its rerun": (step("INT-RERUN", "R1", "I1"), push),
            "its train landed": (self.train(1, "M,R1", "TRAIN-LANDED"),),
            "its train parked": (self.train(1, "R1", "TRAIN-PARKED"),),
            "the lane landed": (self.train(1, "M,L", "TRAIN-LANDED"),), "the lane parked": (self.train(1, "L,R1", "TRAIN-PARKED"),),
            "its own INT": (step("INT", "L", "I1"), push), "a late review": (self.CLREV, self.CDX),
            "refused": ({"event": "chain_refused"},), "a second rebase": (step("REBASE", "R1", "R2"),),
            "a second hand-over": (step("REBASE", "L", "R2"),)}
        before: dict[str, tuple[dict[str, object], ...]] = {
            "nothing": (), "queued": (self.READY,), "a red train": (self.READY, self.train(2, "M,L"), self.train(2, "M,L", "TRAIN-RED")),
            "a parked train": (self.train(2, "L", "TRAIN-PARKED"),), "a red INT": (step("INT", "L", "I2"),),
            "refused": ({"event": "chain_refused"},)}
        states: tuple[dict[str, object], ...] = (self.PASS, self.RED, green, {"finished": False}, *(
            {"finished": True, "status": odd} for odd in ("MISSING", "DEAD", "CI_PENDING", None, 7, ["BLOCKED"])))
        for self.declared in ((), ("CLREV", "CDX", "INT")):
            for first, early in before.items():
                for then, late in later.items():
                    with self.subTest(before=first, later=then, declared=self.declared):
                        self.assertEqual(self.judge(*early, self.REBASE, *late, T2=self.RED, I2=self.RED), self.HANDED)
                        for state in states:
                            names = dict.fromkeys(("R1", "R2", "C1", "X1", "I1", "T1", "CLREV_L", "CDX_L"), state)
                            self.assertEqual(self.judge(*early, self.REBASE, *late, T2=self.RED, I2=self.RED, **names),
                                             self.HANDED, state)

    def test_neg_only_a_review_from_before_the_hand_over_blocks(self) -> None:
        landed = self.train(1, "M,R1", "TRAIN-LANDED")
        lanes = {"R1": self.PASS, "T1": self.GREEN}
        for review, cid in ((self.CLREV, "CLREV_L"), (self.CDX, "CDX_L")):
            with self.subTest(cid):
                self.assert_blocked(self.judge(review, self.REBASE, landed, **lanes, **{cid: self.RED}), cid)
                self.assertEqual(self.judge(self.REBASE, review, landed, **lanes, **{cid: self.RED}), self.HANDED)
                for state in (self.PASS, {"finished": False}, {"finished": True, "status": "MISSING"}):
                    self.assertEqual(self.judge(review, self.REBASE, landed, **lanes, **{cid: state}), self.HANDED)

    def test_neg_the_rebase_lane_is_judged_by_its_own_steps(self) -> None:
        full = ("CLREV", "CDX", "INT")
        events = [{"event": "chain", **e} for e in (
            {"step": "CLREV", "src": "L", "id": "CLREV-L"}, {"step": "CDX", "src": "L", "id": "CDX-L"},
            {**self.REBASE, "src": "L"}, {"step": "CLREV", "src": "R1", "id": "CLREV-R1"},
            self.train(1, "M,R1", "TRAIN-LANDED"), {"step": "CDX", "src": "R1", "id": "CDX-R1"})]
        lanes = {**dict.fromkeys(("L", "R1", "CLREV-L", "CDX-L", "CLREV-R1", "CDX-R1"), self.PASS), "T1": self.GREEN}

        def pair(chain: list[dict[str, object]], **states: dict[str, object]) -> list[tuple[str, str]]:
            snap = n6_shadow.Snapshot({**lanes, **{k.replace("_", "-"): v for k, v in states.items()}}, tuple(chain),
                                      {}, declared={"L": full, "R1": full})
            return [n6_shadow.conveyor_verdict(snap, lane) for lane in ("L", "R1")]
        handed = ("excluded", "handed to R1")
        self.assertEqual(pair(events), [handed, ("pass", "lane finished PASS")])
        for name in ("CDX_R1", "CLREV_R1"):  # F1 and F3 of the last review: no false pass, the block row is R1's
            got = pair(events, **{name: self.RED})
            self.assertEqual((got[0], got[1][0]), (handed, "block"), name)
        self.assertEqual(pair(events, CDX_R1={"finished": False}), [handed, ("excluded", "chained check CDX-R1 pending")])
        del lanes["CDX-R1"]  # N6ROWS1: a review lane counts by its name, so the one that never began has no lane
        self.assertEqual(pair(events[:5]), [handed, ("excluded", "chained check declared chain pending")])

    def test_neg_own_int_waits_until_its_push(self) -> None:
        def own(step: str, src: str, cid: str) -> dict[str, object]:
            return {"step": step, "src": src, "id": cid}
        first, rerun = own("INT", "L", "I1"), own("INT-RERUN", "I1", "I1-R1")
        push = {"event": "push", "sha": "b" * 40}
        lanes = {"I1": {**self.GREEN, "ci": {"sha": "c" * 40}}, "I1-R1": {**self.GREEN, "ci": {"sha": "b" * 40}}}
        self.assert_pending(self.judge(self.READY, first, push, **lanes), "INT I1")
        self.assert_pending(self.judge(self.READY, first, rerun, **lanes), "INT-RERUN I1-R1")
        self.assertEqual(self.judge(self.READY, first, rerun, push, **lanes), self.AGREE)
        self.assert_blocked(self.judge(self.READY, first, rerun, **{**lanes, "I1-R1": self.RED}), "I1-R1")
        for ci in (None, {}, {"sha": None}, "b" * 40):  # no candidate sha: nothing proves the push
            with self.subTest(ci):
                got = self.judge(first, push, {"event": "push"}, I1={**self.GREEN, "ci": ci})
                self.assert_pending(got, "INT I1")
        for sha in (123, 1.5, True, None, ["b"], {"b": 1}):  # a sha is text; the str() of another type proves nothing
            for sent, candidate in ((sha, str(sha)), (str(sha), sha)):
                with self.subTest(sent=sent, candidate=candidate):
                    got = self.judge(first, {**push, "sha": sent}, I1={**self.GREEN, "ci": {"sha": candidate}})
                    self.assert_pending(got, "INT I1")

    def test_neg_a_lane_named_twice_is_carried_once(self) -> None:
        names = ["L", *(f"R{i}" for i in range(18))]
        events = [{"step": "INT-RERUN", "src": f"{old},{old}", "id": new} for old, new in zip(names, names[1:])]
        snap = n6_shadow.Snapshot({}, tuple({"event": "chain", **e} for e in events), {})
        tracemalloc.start()
        try:
            index = n6_shadow.chain_index(snap)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertEqual(index["L"], ["R17"])
        self.assertLess(peak, 200_000)  # doubled at every step it is over 2 MB

    def test_neg_review_chained_after_the_landing_decides(self) -> None:
        landed = self.train(1, "M,L", "TRAIN-LANDED")
        for self.declared in ((), ("CLREV", "INT"), ("CLREV", "CDX", "INT")):
            for events in ((self.READY, self.CLREV, landed, self.CDX), (self.READY, self.CDX, self.CLREV, landed)):
                with self.subTest(declared=self.declared, events=events):
                    for cdx in ({}, {"CDX_L": {"finished": False}}):
                        self.assert_pending(self.judge(*events, T1=self.GREEN, CLREV_L=self.PASS, **cdx), "CDX_L")
                    self.assert_blocked(self.judge(*events, T1=self.GREEN, CLREV_L=self.PASS, CDX_L=self.RED), "CDX_L")
                    got = self.judge(*events, T1=self.GREEN, CLREV_L=self.PASS, CDX_L=self.PASS)
                    self.assertEqual(got, self.AGREE)

    def test_neg_train_ready_with_unfinished_cdx_stays_pending(self) -> None:
        for name, cdx in (("unfinished", {"CDX_L": {"finished": False}}), ("absent", {})):
            with self.subTest(name):
                got = self.judge(self.CLREV, self.CDX, self.READY, CLREV_L=self.PASS, **cdx)
                self.assert_pending(got, "CDX_L")

    def test_neg_train_ready_with_blocked_cdx_never_passes(self) -> None:
        for step in ("TRAIN-READY", "TRAIN", "TRAIN-RED", "TRAIN-LANDED"):  # whatever lands, this check blocks
            with self.subTest(step):
                got = self.judge(self.CLREV, self.CDX, self.READY, self.train(1, "L", step),
                                 CLREV_L=self.PASS, CDX_L=self.RED, T1=self.GREEN)
                self.assert_blocked(got, "CDX_L")

    def test_neg_check_without_a_report_waits_for_a_late_one(self) -> None:
        for status in ("DEAD", "MISSING"):  # the conveyor still takes a report written later
            late: dict[str, object] = {"finished": True, "status": status}
            with self.subTest(status):
                self.assert_pending(self.judge(self.CDX, CDX_L=late), "CDX_L")
                self.assert_pending(self.judge(self.CDX, self.READY, self.train(1, "L", "TRAIN-LANDED"),
                                               CDX_L=late, T1=self.GREEN), "CDX_L")
                self.assert_pending(self.judge({"step": "INT", "id": "I1"}, I1=late), "I1")
                own = n6_shadow.Snapshot({"L": late}, (), {"L": None})
                self.assertEqual(n6_shadow.conveyor_verdict(own, "L"),
                                 ("excluded", f"status {status} is not judged in the shadow stage"))
        for status in ("BLOCKED", "DROPPED", "STUCK", "PARTIAL"):
            with self.subTest(status):
                own = n6_shadow.Snapshot({"L": {"finished": True, "status": status}}, (), {"L": None})
                self.assertEqual(n6_shadow.conveyor_verdict(own, "L"), ("block", f"lane finished {status}"))

    def test_neg_a_status_or_sha_that_is_no_string_waits_and_stops_no_pass(self) -> None:
        for odd in (["BLOCKED"], {"a": 1}, None, 7):
            bad: dict[str, object] = {"finished": True, "status": odd}
            with self.subTest(odd):
                self.assert_pending(self.judge(self.CDX, CDX_L=bad), "CDX_L")
                self.assert_pending(self.judge(self.CDX, self.READY, CDX_L=bad), "CDX_L")
                self.assert_pending(self.judge({"step": "INT", "id": "I1"}, I1=bad), "I1")
                self.assert_pending(self.judge({"step": "INT", "id": "I1"}, {"event": "push", "sha": odd},
                                               I1={**self.GREEN, "ci": {"sha": odd}}), "INT I1")
                self.assertEqual(self.judge(BAD=bad), self.AGREE)  # the good lane next to it is judged
                own = n6_shadow.Snapshot({"L": bad}, (), {"L": None})
                self.assertEqual(n6_shadow.conveyor_verdict(own, "L"),
                                 ("excluded", f"status {odd} is not judged in the shadow stage"))

    def test_neg_int_step_with_absent_child_stays_pending(self) -> None:
        got = self.judge(self.CLREV, {"step": "INT", "id": "INT-L"}, CLREV_L=self.PASS)
        self.assert_pending(got, "INT-L")

    def test_neg_train_step_with_unfinished_child_stays_pending(self) -> None:
        got = self.judge(self.CLREV, {"step": "TRAIN", "id": "TRAIN_1"}, CLREV_L=self.PASS,
                         TRAIN_1={"finished": False})
        self.assert_pending(got, "TRAIN TRAIN_1")

    def test_neg_event_without_step_stays_pending(self) -> None:
        self.assert_pending(self.judge(self.CLREV, {"id": "INT-L"}, CLREV_L=self.PASS), "INT-L")

    # N6SHADOWREADY1FIX: a train logs all its members in one comma-joined src; the newest decides.
    GREEN: dict[str, object] = {"finished": True, "status": "GREEN"}
    RED: dict[str, object] = {"finished": True, "status": "BLOCKED"}
    AGREE = ("agree", ("pass", "lane finished PASS"), ("pass", "report, lane state and git head agree"))

    @staticmethod
    def train(number: int, src: str = "L,M", step: str = "TRAIN") -> dict[str, object]:
        return {"step": step, "src": src, "id": f"T{number}"}

    def assert_blocked(self, got: tuple[str, object, object], child: str) -> None:
        block = ("block", f"chained check {child} BLOCKED")
        self.assertEqual(got, ("agree", block, block))

    def test_neg_shared_train_decides_for_every_member_place(self) -> None:
        for src in ("L", "L,M", "M,L", "K,L,M", "A,B,C,D,E,L"):
            with self.subTest(src):
                events = (self.CLREV, self.READY, self.train(1, src))
                states: tuple[dict[str, object], ...] = (
                    {}, {"T1": {"finished": False}}, {"T1": self.RED}, {"T1": self.GREEN})
                for state in states:  # no outcome event yet, so no train lane state is final
                    self.assert_pending(self.judge(*events, CLREV_L=self.PASS, **state), "TRAIN T1")
                landed, parked = (self.train(1, src, step) for step in ("TRAIN-LANDED", "TRAIN-PARKED"))
                self.assertEqual(self.judge(*events, landed, CLREV_L=self.PASS, T1=self.GREEN), self.AGREE)
                self.assert_blocked(self.judge(*events, parked, CLREV_L=self.PASS, T1=self.RED), "T1")

    def test_neg_train_waiting_for_ci_stays_pending(self) -> None:
        waits: dict[str, object] = {"finished": True, "status": "CI_PENDING"}
        for src in ("L", "L,M"):
            with self.subTest(src):
                self.assert_pending(self.judge(self.train(1, src), T1=waits), "TRAIN T1")
                landed = (self.train(1, src), self.train(1, src, "TRAIN-LANDED"))
                self.assert_pending(self.judge(*landed, T1=waits), "T1")
        self.assert_pending(self.judge({"step": "INT", "id": "INT-L"}, **{"INT-L": waits}), "INT-L")

    def test_neg_parked_train_blocks_on_any_red_status_and_a_red_one_waits(self) -> None:
        for status in ("DEAD", "STOP", "FAIL", "PASS", "COMPLETE", "BLOCKED"):  # all red to the conveyor
            for src, outcome in (("L,M", "TRAIN-RED"), ("L", "TRAIN-PARKED"), ("L,M", "TRAIN-LANDED")):
                with self.subTest(status=status, outcome=outcome):
                    train: dict[str, object] = {"step": "TRAIN", "src": src, "id": "INT-TRAIN1"}
                    got = self.judge(self.READY, train, {**train, "step": outcome},
                                     **{"INT-TRAIN1": {"finished": True, "status": status}})
                    if outcome == "TRAIN-RED":  # its members ride again
                        self.assert_pending(got, "TRAIN-RED INT-TRAIN1")
                        continue
                    block = ("block", f"chained check INT-TRAIN1 {status}")
                    self.assertEqual(got, ("agree", block, block))
        parked = {"step": "TRAIN-PARKED", "id": "INT-TRAIN1"}  # only a landed train may pass
        self.assert_pending(self.judge(parked, **{"INT-TRAIN1": self.GREEN}), "TRAIN-PARKED INT-TRAIN1")
        self.assert_pending(self.judge(parked), "INT-TRAIN1")

    def test_real_train_id_passes_only_when_landed(self) -> None:
        train: dict[str, object] = {"step": "TRAIN", "src": "L,M", "id": "INT-TRAIN1"}
        self.assert_pending(self.judge(train, **{"INT-TRAIN1": self.GREEN}), "TRAIN INT-TRAIN1")
        landed = {**train, "step": "TRAIN-LANDED"}
        self.assertEqual(self.judge(train, landed, **{"INT-TRAIN1": self.GREEN}), self.AGREE)
        waits: dict[str, object] = {"finished": True, "status": "CI_PENDING"}
        self.assert_pending(self.judge(train, **{"INT-TRAIN1": waits}), "TRAIN INT-TRAIN1")

    def test_train_rule_leaves_other_children_as_before(self) -> None:
        for child in ("CLREV_L", "INT-L", "INT-TRAINING1", "XINT-TRAIN1", "INT-TRAIN1-B"):
            with self.subTest(child):  # a PASS check is no block, only a train must be GREEN
                got = self.judge({"step": "INT", "id": child}, **{child: self.PASS})
                self.assertEqual(got, self.AGREE)

    def test_newest_train_decides(self) -> None:
        for one, two in (("L", "L"), ("L,M", "L"), ("L,M,K,J", "L,M"), ("L", "M,L")):
            for outcome in ("TRAIN-RED", "TRAIN-PARKED", "TRAIN-INVALID"):
                with self.subTest(one=one, two=two, outcome=outcome):
                    red = (self.READY, self.train(1, one), self.train(1, one, outcome))
                    if outcome == "TRAIN-PARKED":
                        self.assert_blocked(self.judge(*red, T1=self.RED), "T1")
                    else:
                        self.assert_pending(self.judge(*red, T1=self.RED), f"{outcome} T1")
                    self.assert_pending(self.judge(*red, self.READY, T1=self.RED), "TRAIN-READY INT-L")
                    events = (*red, self.READY, self.train(2, two))
                    self.assert_pending(self.judge(*events, T1=self.RED, T2=self.GREEN), "TRAIN T2")
                    landed = (*events, self.train(2, two, "TRAIN-LANDED"))
                    self.assertEqual(self.judge(*landed, T1=self.RED, T2=self.GREEN), self.AGREE)

    def test_neg_older_green_train_never_hides_the_newest(self) -> None:
        events = (self.train(1), self.train(1, step="TRAIN-INVALID"), self.train(2, "M,L"))
        self.assert_pending(self.judge(*events, T1=self.GREEN), "TRAIN T2")
        self.assert_pending(self.judge(*events, T1=self.GREEN, T2={"finished": False}), "TRAIN T2")
        self.assert_pending(self.judge(*events, T1=self.GREEN, T2=self.RED), "TRAIN T2")
        parked = self.train(2, "M,L", "TRAIN-PARKED")
        self.assert_blocked(self.judge(*events, parked, T1=self.GREEN, T2=self.RED), "T2")

    def test_neg_green_train_never_hides_another_check(self) -> None:
        landed = self.train(1, step="TRAIN-LANDED")
        events = (self.CDX, self.READY, self.train(1), landed)
        self.assert_blocked(self.judge(*events, CDX_L=self.RED, T1=self.GREEN), "CDX_L")
        self.assert_pending(self.judge(*events, T1=self.GREEN), "CDX_L")
        late = (self.train(1), self.CDX)  # a check chained after the train counts too
        self.assert_blocked(self.judge(*late, CDX_L=self.RED, T1=self.GREEN), "CDX_L")

    def test_train_of_other_lanes_is_no_child(self) -> None:
        for src in ("M", "L2,M", "XL,M", "l,M", ""):
            with self.subTest(src):
                self.assertEqual(self.judge(self.train(1, src), T1=self.RED), self.AGREE)
                self.assertEqual(self.judge({**self.READY, "src": src}), self.AGREE)

    def test_only_train_steps_split_the_src(self) -> None:
        def index(**event: object) -> dict[str, list[str]]:
            return n6_shadow.chain_index(n6_shadow.Snapshot({}, ({"event": "chain", "id": "X", **event},), {}))
        for step in ("CLREV", None, 5, ["TRAIN"], {"TRAIN": 1}):
            with self.subTest(step=step):
                self.assertEqual(index(src="L,M", step=step), {"L,M": ["X"]})
        for step, child in (("TRAIN-READY", "TRAIN-READY X"), ("TRAIN", "TRAIN X"), ("TRAIN-LANDED", "X")):
            self.assertEqual(index(src="L,M", step=step), {"L": [child], "M": [child]})
        for src in (None, 5, ["L"], {"L": 1}):
            with self.subTest(src=src):
                self.assertEqual(index(src=src, step="TRAIN"), {})
        self.assertEqual(index(src="L,M", step="TRAIN", event="ci"), {})


class DeclaredChainTests(unittest.TestCase):
    """N6SHADOWREADY1FIX3: before its first chain event a finished PASS lane is judged by its declared chain."""

    SHA, PASS, RED = TrainReadyTests.SHA, TrainReadyTests.PASS, TrainReadyTests.RED
    FULL = ("CLREV", "CDX", "INT")
    assert_pending, assert_blocked = TrainReadyTests.assert_pending, TrainReadyTests.assert_blocked

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.conveyor = self.root / "build" / "conveyor"
        self.conveyor.mkdir(parents=True)
        (self.root / "build" / "reports").mkdir()

    def put(self, name: str, data: object) -> None:
        """Write a conveyor file: raw bytes, raw text or JSON; None means the file is not there."""
        path = self.conveyor / name
        if data is None:
            path.unlink(missing_ok=True)
        else:
            text = data if isinstance(data, (bytes, str)) else json.dumps(data)
            path.write_bytes(text if isinstance(text, bytes) else text.encode("utf-8"))

    def judge(self, backlog: object = None, autopilot: object = None, *, lane: str = "L",
              events: tuple[dict[str, object], ...] = (), lanes: dict[str, object] | None = None,
              read=guarded) -> tuple[str, object, object]:
        """(compare verdict, conveyor pair, n6 pair) of `lane` through the real load()."""
        rows = {lane: self.PASS, **(lanes or {})}
        self.put("lanes.json", rows)
        self.put("events.jsonl", "".join(
            json.dumps({"ts": "2026-12-22T10:00:00", "event": "chain", "src": lane, "sha": self.SHA, **e}) + "\n"
            for e in events))
        self.put("backlog.json", backlog)
        self.put("autopilot.json", autopilot)
        for name, row in rows.items():
            (self.root / "build" / "reports" / f"{name}.md").write_text(
                f"STATUS: {row['status']}\nCOMMIT: {self.SHA}\n", encoding="utf-8")
        snap = n6_shadow.load(self.root, read=read)
        result = n6_shadow.compare(self.root, clock=clock, read=read, head=lambda _l: self.SHA, snap=snap)
        row = next(r for r in result["records"] if r["lane"] == lane)
        conveyor, n6 = ((row[k]["verdict"], row[k]["reason"]) for k in ("conveyor", "n6"))
        return row["verdict"], conveyor, n6

    def slices(self, *chains: object, **more: object) -> dict[str, object]:
        return {"slices": [{"id": "L", "chain": chain} for chain in chains], **more}

    def assert_passes(self, got: tuple[str, object, object]) -> None:
        self.assertEqual(got, TrainReadyTests.AGREE)

    def test_neg_states_17_and_18_differ(self) -> None:
        for chain in (self.FULL, ["CLREV"], ["INT"]):
            with self.subTest(chain=chain):  # state 17: the declared next step has no event yet
                self.assert_pending(self.judge(self.slices(chain)), "declared chain")
        for row in ({"id": "L"}, {"id": "L", "chain": []}):
            with self.subTest(row=row):  # state 18: no chain at all
                self.assert_passes(self.judge({"slices": [row]}))

    def test_neg_an_id_in_none_of_the_files_waits(self) -> None:
        other = {"slices": [{"id": "M"}, {"id": 5}, {}]}
        for backlog, autopilot in ((None, None), (other, None), (None, other), (other, {}), ({"slices": []}, other)):
            with self.subTest(backlog=backlog, autopilot=autopilot):
                self.assert_pending(self.judge(backlog, autopilot), "chain unknown")
        snap = n6_shadow.Snapshot({"L": self.PASS}, (), {"L": f"STATUS: PASS\nCOMMIT: {self.SHA}\n"})
        self.assertEqual(n6_shadow.conveyor_verdict(snap, "L"), ("excluded", "chained check chain unknown pending"))

    def test_neg_a_generated_slice_lives_only_in_the_autopilot_file(self) -> None:
        fix, empty = {"id": "LFIX1", "chain": list(self.FULL)}, {"slices": [{"id": "L"}]}
        for key in ("chain_slices", "slices"):
            with self.subTest(key):
                self.assert_pending(self.judge(empty, {key: [fix]}, lane="LFIX1"), "declared chain")
                self.assert_passes(self.judge(empty, {key: [{"id": "LFIX1"}]}, lane="LFIX1"))

    def test_neg_two_different_chains_are_no_answer(self) -> None:
        full, bare = list(self.FULL), [{"id": "L"}]
        for backlog, autopilot in ((self.slices(full), {"slices": bare}), (self.slices(full), {"chain_slices": bare}),
                                   (self.slices(full, ["CLREV"]), None), (self.slices([], full, []), None),
                                   (None, {"slices": bare, "chain_slices": self.slices(full)["slices"]})):
            with self.subTest(backlog=backlog, autopilot=autopilot):
                self.assert_pending(self.judge(backlog, autopilot), "chain unknown")
        self.assert_pending(self.judge(self.slices(full, full), self.slices(full)), "declared chain")
        self.assert_passes(self.judge([{"id": "L"}], {"slices": bare}))  # a backlog may be a bare list

    def test_neg_a_chain_that_is_no_list_of_names_makes_only_its_id_unknown(self) -> None:
        for chain in (None, "CLREV", {}, 0, False, [""], [5], ["CLREV", None], [" "], ["\t"], ["INT", " "]):
            with self.subTest(chain=chain):
                backlog = self.slices(chain)
                backlog["slices"].append({"id": "M"})
                self.assert_pending(self.judge(backlog, lanes={"M": self.PASS}), "chain unknown")
                landed = {"step": "TRAIN-LANDED", "src": "M,L", "id": "INT-TRAIN1"}
                got = self.judge(backlog, events=(landed,), lanes={"INT-TRAIN1": TrainReadyTests.GREEN})
                self.assert_pending(got, "chain unknown")
                self.assert_passes(self.judge(backlog, lane="M"))

    def test_neg_an_unknown_chain_waits_also_with_chain_events(self) -> None:
        clrev, cdx = ({"step": step, "id": f"{step}-L"} for step in ("CLREV", "CDX"))
        ready, landed, parked = ({"step": step, "src": "M,L", "id": "INT-TRAIN1"}
                                 for step in ("TRAIN-READY", "TRAIN-LANDED", "TRAIN-PARKED"))
        own, push = {"step": "INT", "id": "INT-L"}, {"event": "push"}
        green = {**TrainReadyTests.GREEN, "ci": {"sha": self.SHA}}
        passed = {"CLREV-L": self.PASS, "CDX-L": self.PASS, "INT-TRAIN1": green, "INT-L": green}
        for backlog in (None, self.slices(self.FULL, ["CLREV"]), self.slices([], self.FULL), self.slices("CLREV")):
            for events in ((), (clrev,), (clrev, cdx), (landed,), (clrev, cdx, ready, landed), (clrev, landed, cdx),
                           (clrev, own, push)):
                with self.subTest(backlog=backlog, events=events):
                    lanes = {e["id"]: passed[e["id"]] for e in events if "id" in e}
                    self.assert_pending(self.judge(backlog, events=events, lanes=lanes), "chain unknown")
                    if clrev in events:  # only a blocked child decides it earlier
                        got = self.judge(backlog, events=events, lanes={**lanes, "CLREV-L": self.RED})
                        self.assert_blocked(got, "CLREV-L")
            got = self.judge(backlog, events=(clrev, parked), lanes={**passed, "INT-TRAIN1": self.RED})
            self.assert_blocked(got, "INT-TRAIN1")

    def test_neg_a_row_archived_between_two_passes_never_passes(self) -> None:
        self.assert_pending(self.judge(self.slices(self.FULL)), "declared chain")
        self.assert_pending(self.judge({"slices": []}), "chain unknown")

    def test_neg_a_torn_file_leaves_the_pass_out(self) -> None:
        good = {"slices": [{"id": "L"}]}
        both = ('{"slices": [{"id": "L"}', "", "5", "null", '{"slices": [], "slices": []}', '{"slices": [{"id": "L", "x": NaN}]}',
                '{"slices": 5}', '{"slices": null}', '{"slices": {"id": "L"}}', '{"slices": [5]}',
                '{"slices": [{"id": "L", "id": "M"}]}', b'{"slices": [{"id": "\xff"}]}', "[" * 200_000)
        for name, texts in (("backlog.json", (*both, "{}", "[5]")),
                            ("autopilot.json", (*both, "[]", '{"chain_slices": 5}', '{"chain_slices": ["L"]}'))):
            for text in texts:
                with self.subTest(name, text=text[:40]), self.assertRaisesRegex(n6_shadow.TornSnapshot, name):
                    self.judge(**{"backlog": good, name.removesuffix(".json"): text})

            def refuse(path: Path, name: str = name) -> str:
                if path.name == name:
                    raise PermissionError(13, "in use")
                return guarded(path)
            with self.subTest(name, text="in use"), self.assertRaisesRegex(n6_shadow.TornSnapshot, name):
                self.judge(good, good, read=refuse)
        self.assert_passes(self.judge(good, good))

    def test_neg_the_cap_counts_bytes(self) -> None:
        text = json.dumps({"slices": [{"id": "L", "title": "\u015f" * 50}]}, ensure_ascii=False)
        size = len(text.encode("utf-8"))
        for name in ("backlog", "autopilot"):
            with self.subTest(name):
                with mock.patch.object(n6_shadow, "DECLARED_MAX_BYTES", size):
                    self.assert_passes(self.judge(**{name: text}))
                with mock.patch.object(n6_shadow, "DECLARED_MAX_BYTES", size - 1), \
                        self.assertRaisesRegex(n6_shadow.TornSnapshot, f"{name}.json"):
                    self.judge(**{name: text})

    def test_the_files_are_read_between_the_two_reads_of_lanes(self) -> None:
        names: list[str] = []

        def read(path: Path) -> str:
            names.append(path.name)
            return guarded(path)
        good = {"slices": [{"id": "L"}]}
        self.judge(good, good)
        n6_shadow.load(self.root, read=read)
        self.assertEqual([n for n in names if n.endswith(".json")],
                         ["lanes.json", "backlog.json", "autopilot.json", "lanes.json"])

    def test_child_lanes_are_judged_as_today(self) -> None:
        for lane in ("CLREV-L", "CDX-L", "INT-L"):
            for backlog in (None, {"slices": [{"id": lane}]}, {"slices": [{"id": lane, "chain": self.FULL}]}):
                with self.subTest(lane, backlog=backlog):
                    self.assertNotIn("pending", str(self.judge(backlog, lane=lane)))

    def test_a_chain_event_or_an_own_block_answers_before_the_declared_chain(self) -> None:
        declared, clrev = self.slices(self.FULL), {"step": "CLREV", "id": "CLREV-L"}
        got = self.judge(declared, lanes={"L": self.RED})
        self.assertEqual((got[0], got[1][0], got[2][0]), ("agree", "block", "block"))
        self.assert_pending(self.judge(declared, events=(clrev,)), "CLREV-L")
        self.assert_blocked(self.judge(declared, events=(clrev,), lanes={"CLREV-L": self.RED}), "CLREV-L")

    def test_neg_a_refused_chain_waits_for_a_landing(self) -> None:
        declared, refused = self.slices(self.FULL), {"event": "chain_refused", "reason": "no head"}
        clrev, passed = {"step": "CLREV", "id": "CLREV-L"}, {"CLREV-L": self.PASS}
        self.assert_pending(self.judge(declared, events=(refused,)), "refused chain")
        for events in ((clrev, refused), (refused, clrev)):
            self.assert_pending(self.judge(declared, events=events, lanes=passed), "refused chain")
        self.assert_blocked(self.judge(declared, events=(clrev, refused), lanes={"CLREV-L": self.RED}), "CLREV-L")
        landed = {"step": "TRAIN-LANDED", "src": "M,L", "id": "INT-TRAIN1"}
        lanes = {"INT-TRAIN1": TrainReadyTests.GREEN}  # N6ROWS1: a review lane counts by its name, so there is none yet
        self.assert_pending(self.judge(declared, events=(refused, landed), lanes=lanes), "declared chain")
        lanes = {**lanes, "CLREV-L": self.PASS, "CDX-L": self.PASS}
        self.assert_passes(self.judge(declared, events=(clrev, {"step": "CDX", "id": "CDX-L"}, refused, landed), lanes=lanes))
        got = self.judge(declared, events=(refused,), lanes={"L": self.RED})
        self.assertEqual((got[0], got[1][0], got[2][0]), ("agree", "block", "block"))


class WholeChainTests(unittest.TestCase):
    """N6SHADOWREADY1FIX4: a row is final, so a finished PASS lane with a declared chain passes only
    when the whole chain is through. A moment is an event (dict) or a lane's new state (tuple)."""

    SHA, PASS, RED, GREEN = (getattr(TrainReadyTests, name) for name in ("SHA", "PASS", "RED", "GREEN"))
    judge, declared = TrainReadyTests.judge, TrainReadyTests.declared
    assert_pending = TrainReadyTests.assert_pending
    RUNS: dict[str, object] = {"finished": False, "status": "RUNNING"}

    @staticmethod
    def ended(status: str, sha: str = "") -> dict[str, object]:
        return {"finished": True, "status": status, "ci": {"sha": sha}}

    @staticmethod
    def step(step: str, child: str, src: str = "L") -> dict[str, object]:
        return {"step": step, "id": child, "src": src}

    def review(self, step: str, child: str = "") -> tuple[object, ...]:
        child = child or f"{step}-L"
        states = (self.RUNS, self.ended("DEAD"), self.ended("COMPLETE"), self.RUNS, self.PASS)
        return (self.step(step, child), *((child, state) for state in states))

    def landings(self) -> dict[str, tuple[object, ...]]:
        """Every way to main, from the first landing event up to the one that lands."""
        ready, push, b = self.step("TRAIN-READY", "INT-L"), {"event": "push"}, "b" * 40
        own = (self.step("INT", "INT-L"), ("INT-L", self.RUNS), ("INT-L", self.ended("CI_PENDING")),
               ("INT-L", self.PASS), ("INT-L", self.ended("GREEN", self.SHA)))
        return {
            "train": (ready, self.step("TRAIN", "INT-TRAIN1", "M,L"), ("INT-TRAIN1", self.RUNS), ("INT-TRAIN1", self.RED),
                      self.step("TRAIN-RED", "INT-TRAIN1", "M,L"), ready, self.step("TRAIN", "INT-TRAIN2", "L,M"),
                      ("INT-TRAIN2", self.GREEN), self.step("TRAIN-LANDED", "INT-TRAIN2", "L,M")),
            "own INT": (*own, push),
            "rerun": (*own, self.step("INT-RERUN", "INT-L-2"), ("INT-L-2", self.PASS),
                      ("INT-L-2", self.ended("GREEN", b)), {**push, "sha": b})}

    def walk(self, chain: tuple[str, ...], *moments: object, end: str = "pass") -> None:
        """Judge L after every single moment: it waits, refused or not, and only the last one gives `end`."""
        self.declared = chain
        events: list[dict[str, object]] = []
        lanes: dict[str, dict[str, object]] = {}
        for count, moment in enumerate((None, *moments)):
            if isinstance(moment, dict):
                events.append(moment)
            elif isinstance(moment, tuple):
                lanes[moment[0]] = moment[1]
            with self.subTest(chain=chain, count=count, moment=moment):
                if count == len(moments):
                    got = self.judge(*events, **lanes)
                    self.assertEqual((got[0], got[1][0], got[2][0]), ("agree", end, end), got)
                    continue
                for refusal in ((), ({"event": "chain_refused"},)):
                    got = self.judge(*events, *refusal, **lanes)
                    self.assertEqual((got[0], got[1][0], got[2][0]), ("excluded", "excluded", "unknown"), got)

    def test_neg_a_chain_with_a_landing_passes_only_when_it_landed(self) -> None:
        clrev, cdx = self.review("CLREV"), self.review("CDX")
        for name, landing in self.landings().items():
            with self.subTest(name):
                self.walk(("CLREV", "CDX", "INT"), *clrev, *cdx, *landing)
                self.walk(("CLREV", "INT"), *clrev, *landing)
                self.walk(("CLREV", "INT"), *cdx, *landing, *clrev)  # the sampled reviewer is not the declared one
                self.walk(("INT",), *landing)

    def test_neg_a_landing_with_a_lost_review_event_waits(self) -> None:
        self.declared = ("CLREV", "CDX", "INT")
        clrev, cdx = self.review("CLREV"), self.review("CDX")
        for name, landing in self.landings().items():
            for lost in ((clrev[0],), (cdx[0],), (clrev[0], cdx[0])):  # N6ROWS1: the lane is lost too; alone it counts by its name
                with self.subTest(name, lost=len(lost)):
                    gone = {event["id"] for event in lost}
                    moments = [m for m in (*clrev, *cdx, *landing) if m not in lost
                               and not (isinstance(m, tuple) and m[0] in gone)]
                    events = [m for m in moments if isinstance(m, dict)]
                    got = self.judge(*events, **dict(m for m in moments if isinstance(m, tuple)))
                    self.assert_pending(got, "declared chain")

    def test_neg_a_chain_without_a_landing_passes_only_when_every_step_passed(self) -> None:
        clrev, cdx, again = self.review("CLREV"), self.review("CDX"), self.review("CLREV", "CLREV-L-2")
        self.walk(("CLREV",), *clrev)
        self.walk(("CLREV", "CDX"), *clrev, *cdx)
        self.walk(("CLREV", "CDX"), *cdx, *clrev)
        self.walk(("CLREV", "CDX"), *clrev, *again[:-1], *cdx, again[-1])  # the newest run of a step decides
        self.walk(("CLREV", "CDX"), *clrev, *cdx[:-1], ("CLREV-L", self.RUNS), cdx[-1], clrev[-1])

    def test_neg_a_trial_lane_passes_only_when_two_different_reviews_passed(self) -> None:
        def mark(*moments: object, steps: tuple[str, ...], value: object) -> tuple[object, ...]:
            return tuple({**m, "tekinc": value} if isinstance(m, dict) and m.get("step") in steps else m
                         for m in moments)
        full, again = ("CLREV", "CDX", "INT"), {step: self.review(step, f"{step}-L-2") for step in ("CLREV", "CDX")}
        for first, second in (("CLREV", "CDX"), ("CDX", "CLREV")):
            one, two, red = self.review(first), self.review(second), (f"{second}-L", self.RED)
            for name, landing in self.landings().items():
                with self.subTest(name, first=first):
                    marked = mark(*one, steps=(first,), value=first)
                    self.walk(full, *marked, *landing, *two)
                    self.walk(full, *marked, *landing, *two[:-1], red, end="block")
                    self.walk((first, "INT"), *marked, *landing, *again[first], *two)  # one step twice is one
                    for value in (first, "", None):  # the field counts, not its value
                        self.walk(full, *one, *mark(*landing, steps=("TRAIN-READY", "INT"), value=value), *two)
                        self.walk(full, *mark(*one, steps=(first,), value=value), *landing, *two)
            self.walk((first,), *mark(*one, steps=(first,), value=first), *two)  # no landing declared
            for self.declared, wait in (((), "second review"), (full, "declared chain")):  # never sampled
                events = (*mark(one[0], steps=(first,), value=first), self.step("TRAIN-LANDED", "T1", "M,L"))
                got = self.judge(*events, **{f"{first}-L": self.PASS, "T1": self.GREEN})
                self.assert_pending(got, wait)

    def test_an_empty_chain_is_judged_as_today(self) -> None:
        self.walk(())
        clrev = self.review("CLREV")
        self.assert_pending(self.judge(clrev[0], **{"CLREV-L": self.RUNS}), "CLREV-L")
        self.assertEqual(self.judge(clrev[0], **{"CLREV-L": self.PASS}), TrainReadyTests.AGREE)

    def test_neg_a_block_after_a_passed_review_never_passes_before(self) -> None:
        clrev, cdx = self.review("CLREV"), self.review("CDX")
        parked = (*self.landings()["train"][:4], self.step("TRAIN-PARKED", "INT-TRAIN1", "M,L"))
        for chain in (("CLREV", "CDX", "INT"), ("CLREV", "CDX")):
            self.walk(chain, *clrev, *cdx[:-1], ("CDX-L", self.RED), end="block")
            self.walk(chain, *clrev, cdx[0], ("CDX-L", self.RED), end="block")
        self.walk(("CLREV", "CDX", "INT"), *clrev, *cdx, *parked, end="block")
        self.walk(("CLREV", "CDX", "INT"), *clrev, *cdx, self.step("INT", "INT-L"), ("INT-L", self.RED), end="block")


class PrescreenAndHandQueuedTests(unittest.TestCase):
    """N6ROWS1: the fix of a prescreen takes the slice over, and a review counts by its lane's name."""

    QUEUED: dict[str, object] = {"event": "autofix_queued", "id": "L-PS", "route": "ön tarama"}
    REFUSED: dict[str, object] = {"event": "chain_refused", "reason": "prescreen fix queued"}
    FORM: dict[str, object] = {"event": "chain_refused", "reason": "report has a finding line"}
    TO_FIX = ("excluded", ("excluded", "handed to L-PS"), ("unknown", "chained check handed to L-PS pending"))
    AGREE = ("agree", ("pass", "lane finished PASS"), ("pass", "report, lane state and git head agree"))
    RUNNING: dict[str, object] = {"finished": False}

    def setUp(self) -> None:
        self.other = TrainReadyTests("judge")  # its fixtures, not its tests
        self.PASS, self.RED = self.other.PASS, self.other.RED
        self.assert_pending, self.assert_blocked = self.other.assert_pending, self.other.assert_blocked
        self.declared: tuple[str, ...] = ("CLREV", "CDX")

    def judge(self, *events: dict[str, object], **children: dict[str, object]) -> tuple[str, object, object]:
        """`TrainReadyTests.judge`, with the finish event the conveyor writes for every finished child."""
        self.other.declared = self.declared
        ends = [self.finish(name, state.get("status")) for name, state in children.items() if state.get("finished")]
        return self.other.judge(*events, *ends, **children)

    @staticmethod
    def finish(lane: object, status: object) -> dict[str, object]:
        return {"event": "finish", "lane": lane, "status": status}

    def test_neg_autofix_event_alone_is_no_handover(self) -> None:
        self.assert_pending(self.judge(self.QUEUED), "declared chain")
        self.assertEqual(list(n6_shadow.with_handovers([self.QUEUED])), [self.QUEUED])

    def test_neg_refused_event_alone_is_no_handover(self) -> None:
        self.assert_pending(self.judge(self.REFUSED), "refused chain")
        self.assertEqual(list(n6_shadow.with_handovers([self.REFUSED])), [self.REFUSED])

    def test_neg_an_odd_pair_is_no_handover(self) -> None:
        first, then = {**self.QUEUED, "src": "L"}, {**self.REFUSED, "src": "L"}
        odd: list[tuple[dict[str, object], dict[str, object]]] = [
            (then, first), (first, {**then, "src": "M"}), (first, {**then, "reason": "gate failed"}),
            (first, {**then, "event": "chain"}), ({**first, "event": "autofix"}, then),
            ({**first, "route": "bulgu"}, then), ({k: v for k, v in first.items() if k != "route"}, then)]
        odd += [({**first, "id": bad}, then) for bad in (None, 5, ["x"], "", "../x", "a b", "a,b", "x" * 65)]
        odd += [({**first, "src": bad}, {**then, "src": bad}) for bad in (["L"], None, 7, "L,M", "../L")]
        for pair in odd:
            with self.subTest(str(pair)[:80]):
                self.assertEqual(list(n6_shadow.with_handovers(pair)), list(pair))
        # one pair is one handover: a second refusal needs its own fix
        step = {"event": "chain", "step": "REBASE", "src": "L", "id": "L-PS", "prescreen": True}
        self.assertEqual(list(n6_shadow.with_handovers([first, then, then])), [first, then, step, then])

    def test_a_prescreen_pair_hands_the_slice_on(self) -> None:
        late: dict[str, object] = {"step": "CDX", "id": "CDX-L"}
        for declared in ((), ("CLREV", "CDX"), ("CLREV", "CDX", "INT")):
            with self.subTest(declared):
                self.declared = declared
                self.assertEqual(self.judge(self.QUEUED, self.REFUSED), self.TO_FIX)
                # a check asked for after the handover is no longer L's, by its event and by its name
                self.assertEqual(self.judge(self.QUEUED, self.REFUSED, late, **{"CDX-L": self.RED}), self.TO_FIX)
        self.assertEqual(self.judge(self.QUEUED, self.REFUSED, L=self.RED),
                         self.judge(L=self.RED))  # contract 5: a blocked slice keeps its own row
        self.assertEqual(self.judge(self.QUEUED, self.REFUSED, L=self.RED)[1][0], "block")

    def test_hand_queued_review_decides_the_slice(self) -> None:
        def both(cdx: dict[str, object]) -> dict[str, dict[str, object]]:
            return {"CLREV-L": self.PASS, "CDX-L": cdx}
        for events in ((self.FORM,), ()):
            with self.subTest(events=len(events)):
                self.assertEqual(self.judge(*events, **both(self.PASS)), self.AGREE)
                self.assert_blocked(self.judge(*events, **both(self.RED)), "CDX-L")
                self.assert_pending(self.judge(*events, **both(self.RUNNING)), "CDX-L")
        self.assert_pending(self.judge(self.FORM, **{"CLREV-L": self.PASS}), "refused chain")
        self.assert_pending(self.judge(**{"CLREV-L": self.PASS}), "declared chain")
        clrev: dict[str, object] = {"step": "CLREV", "id": "CLREV-L"}  # one by event, one by hand
        self.assertEqual(self.judge(clrev, self.FORM, **both(self.PASS)), self.AGREE)
        # a refused chain that also declares a landing still waits for that landing
        self.declared = ("CLREV", "CDX", "INT")
        self.assert_pending(self.judge(self.FORM, **both(self.PASS)), "declared chain")
        self.assert_pending(self.judge(self.FORM, **{"CLREV-L": self.PASS}), "refused chain")
        # a refused chain that declares nothing has no step a review could stand for
        self.declared = ()
        self.assert_pending(self.judge(self.FORM, **both(self.PASS)), "refused chain")

    def healed(self, *events: dict[str, object], ends: tuple[dict[str, object], ...] | None = None,
               **review: object) -> tuple[str, str]:
        """The live shape of XLSXRULE1FIX: its review by hand blocked, and hours later heal() lent it
        the PASS of CDX-L2, the review of the next fix. (verdict, conveyor reason) of L.
        ``ends`` are the finish events of CDX-L, by default the one that blocked."""
        sha, blocked = self.other.SHA, "STATUS: BLOCKED\r\nFINDINGS: 1\r\nF1 MAJOR a.py:1 wrong\r\n"
        cdx = {**self.PASS, "healed_by": "CDX-L2", **review}
        text = cdx.pop("report", blocked)
        lanes = {"L": self.PASS, "L2": self.PASS, "CLREV-L": self.PASS, "CDX-L": cdx, "CDX-L2": self.PASS}
        reports: dict[str, Any] = {**dict.fromkeys(lanes), "L": f"STATUS: PASS\nCOMMIT: {sha}\n", "CDX-L": text}
        row = {"ts": "2026-12-23T14:20:00", "src": "L", "sha": sha}
        log = (*events, self.finish("CLREV-L", "PASS"),
               *((self.finish("CDX-L", "BLOCKED"),) if ends is None else ends), self.finish("CDX-L2", "PASS"),
               {"event": "heal", "lane": "CDX-L", "was": "BLOCKED", "status": "PASS", "by": "CDX-L2"})
        snap = n6_shadow.Snapshot(lanes, tuple({**row, **e} for e in log), reports,
                                  declared={"L": self.declared})
        got = n6_shadow.compare("unused", clock=clock, read=mock.Mock(side_effect=AssertionError("read")),
                                head=lambda _l: sha, snap=snap)
        found = next(r for r in got["records"] if r["lane"] == "L")
        return found["verdict"], found["conveyor"]["reason"]

    LENT = ("agree", "chained check CDX-L BLOCKED")

    def test_a_pass_lent_to_a_hand_queued_review_does_not_pass_the_slice(self) -> None:
        for self.declared in (("CLREV", "CDX"), ("CLREV", "CDX", "INT")):
            with self.subTest(self.declared):
                self.assertEqual(self.healed(self.FORM), self.LENT)

    def test_a_lent_pass_is_judged_by_the_event_log_and_never_by_the_report(self) -> None:
        reports: tuple[str | None, ...] = (
            "STATUS: BLOCKED: two findings\n", "STATUS: BLOCKED \n", "**STATUS: BLOCKED**\n", "# Review\nSTATUS: BLOCKED\n",
            "\nSTATUS: BLOCKED\n", "STATUS: PASS\n", "", None)
        for report in reports:
            with self.subTest(str(report)):
                self.assertEqual(self.healed(self.FORM, report=report), self.LENT)
        for healed_by in ("CDX-L", None, 7, ["CDX-L2"]):  # who lent it, or that nobody says so, changes nothing
            with self.subTest(healed_by=healed_by):
                self.assertEqual(self.healed(self.FORM, healed_by=healed_by), self.LENT)

    def test_the_last_own_finish_of_a_hand_queued_review_decides(self) -> None:
        good, bad = self.finish("CDX-L", "PASS"), self.finish("CDX-L", "BLOCKED")
        for status in ("FAIL", "DROPPED", "STUCK", "GREEN", "pass", "", None, True, ["PASS"], {"PASS": 1}):
            with self.subTest(str(status)):
                self.assertEqual(self.healed(self.FORM, ends=(good, self.finish("CDX-L", status))), self.LENT)
        self.assertEqual(self.healed(self.FORM, ends=(good, bad)), self.LENT)
        bare = {key: value for key, value in good.items() if key != "status"}
        self.assertEqual(self.healed(self.FORM, ends=(good, bare)), self.LENT)  # no status is no PASS
        for ends in ((good,), (bad, good), (good, bad, good)):
            with self.subTest(ends=len(ends)):  # its own later PASS is no lent one
                self.assertEqual(self.healed(self.FORM, ends=ends), ("agree", "lane finished PASS"))
        self.assertEqual(self.healed(self.FORM, finished=False), ("excluded", "chained check CDX-L pending"))
        # a review that a chain event names is read as before this slice
        named: dict[str, object] = {"event": "chain", "step": "CDX", "id": "CDX-L"}
        self.assertEqual(self.healed(named), ("agree", "lane finished PASS"))

    def test_neg_a_hand_queued_pass_without_a_finish_event_is_no_pass(self) -> None:
        good = self.finish("CDX-L", "PASS")
        for name, ends in (("none", ()), ("another lane's", (self.finish("CDX-LX", "PASS"),)),
                           ("no name", ({**good, "lane": None},)), ("a list", ({**good, "lane": ["CDX-L"]},)),
                           ("a start", ({**good, "event": "start"},))):
            with self.subTest(name):
                self.assertEqual(self.healed(self.FORM, ends=ends),
                                 ("excluded", "chained check CDX-L without a finish event pending"))

    HEALED = ("COMPLETE", "DONE", "GREEN", "OK", "PASS", "SOMETHING")

    def test_no_status_of_the_lane_file_changes_what_a_hand_queued_review_said(self) -> None:
        """N6ROWS1FIX2: the last finish event alone decides, so no list of healed statuses can miss one."""
        good, passed = self.finish("CDX-L", "PASS"), ("agree", "lane finished PASS")
        landing = ("excluded", "chained check declared chain pending")
        for self.declared, own in ((("CLREV", "CDX"), passed), ((), passed), (("CLREV", "CDX", "INT"), landing)):
            for status in (*self.HEALED, "BLOCKED", "MISSING", "CI_PENDING", None, ["PASS"]):
                with self.subTest(declared=self.declared, status=str(status)):
                    self.assertEqual(self.healed(status=status), self.LENT)
                    self.assertEqual(self.healed(status=status, ends=(good,)), own)
                    self.assertEqual(self.healed(status=status, ends=()),
                                     ("excluded", "chained check CDX-L without a finish event pending"))
                    for late in ("MISSING", "DEAD"):  # a report may still come: no row yet, for a row is final
                        self.assertEqual(self.healed(status=status, ends=(good, self.finish("CDX-L", late))),
                                         ("excluded", "chained check CDX-L without a report pending"))

    def test_the_reviews_before_the_handover_decide_the_slice(self) -> None:
        """N6ROWS1FIX2: a run that finished later is the heir's, and it hides no earlier run."""
        hand = (self.QUEUED, self.REFUSED)
        rebase: tuple[dict[str, object], ...] = ({"step": "REBASE", "id": "L-PS"},)
        named: dict[str, object] = {"step": "CDX", "id": "CDX-LR2"}

        def run(first: str, again: str, *log: dict[str, object]) -> tuple[str, object, object]:
            lanes = {"CDX-L": {**self.PASS, "status": first}, "CDX-LR2": {**self.PASS, "status": again}}
            self.other.declared = self.declared
            return self.other.judge(*log, **lanes)
        red, ok = self.finish("CDX-L", "BLOCKED"), self.finish("CDX-L", "PASS")
        red2, ok2 = self.finish("CDX-LR2", "BLOCKED"), self.finish("CDX-LR2", "PASS")
        for over in (hand, rebase):
            for first in ("BLOCKED", *self.HEALED):
                with self.subTest(over=len(over), first=first):
                    self.assert_blocked(run(first, "PASS", red, *over, named, ok2), "CDX-L")
                    self.assert_blocked(run(first, "PASS", red, *over, ok2), "CDX-L")
                    self.assert_blocked(run(first, "PASS", red, *over, ok, ok2), "CDX-L")
            with self.subTest(over=len(over)):
                self.assertEqual(run("PASS", "BLOCKED", ok, *over, named, red2), self.TO_FIX)
                self.assertEqual(run("PASS", "BLOCKED", ok, *over, red2), self.TO_FIX)
                self.assertEqual(run("BLOCKED", "BLOCKED", *over, red, red2), self.TO_FIX)
                self.assertEqual(run("BLOCKED", "PASS", red, ok2, *over), self.TO_FIX)
                self.assert_blocked(run("PASS", "BLOCKED", ok, red2, *over), "CDX-LR2")
                # a chain row from before the handover names a run of the slice, whenever that run ends
                self.assert_blocked(run("PASS", "BLOCKED", ok, named, *over, red2), "CDX-LR2")

    def test_handovers_do_not_copy_all_finishes(self) -> None:
        """The memory of the pass, not its time: a copy per handover took 20 MB and more here."""
        count = 800
        lanes: dict[str, dict[str, object]] = {}
        log: list[dict[str, object]] = []
        for n in range(count):
            lanes |= {f"L{n}": self.PASS, f"CDX-L{n}": self.PASS}
            log += [{"event": "finish", "lane": f"CDX-L{n}", "status": "BLOCKED"},
                    {"event": "chain", "src": f"L{n}", "step": "REBASE", "id": f"R{n}"},
                    {"event": "finish", "lane": f"CDX-L{n}", "status": "PASS"}]
        snap = n6_shadow.Snapshot(lanes, tuple(log), {}, declared={})
        tracemalloc.start()
        try:
            index = n6_shadow.chain_index(snap)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertLess(peak, 5_000_000)
        # the finish before the handover counts, the later PASS does not
        self.assertEqual(index, {f"L{n}": [f"CDX-L{n}{n6_shadow._LENT}"] for n in range(count)})

    def test_a_refused_chain_with_no_review_to_queue_stays_refused(self) -> None:
        both = {"CLREV-L": self.PASS, "CDX-L": self.PASS}
        for steps in (("INT",), (), None):
            for lanes in ({}, both):
                with self.subTest(steps=steps, lanes=len(lanes)):
                    snap = n6_shadow.Snapshot(
                        {"L": self.PASS, **lanes}, ({**self.FORM, "src": "L"}, *(self.finish(n, "PASS") for n in lanes)),
                        {}, declared={} if steps is None else {"L": steps})
                    self.assertIn("refused chain", n6_shadow.chain_index(snap)["L"])
                    self.assertEqual(n6_shadow.conveyor_verdict(snap, "L"),
                                     ("excluded", "chained check refused chain pending"))

    def test_a_blocked_slice_does_not_wait_for_a_hand_queued_review(self) -> None:
        alone = self.judge(L=self.RED)
        self.assertEqual(alone[1][0], "block")
        self.assertEqual(self.judge(L=self.RED, **{"CDX-L": self.RUNNING}), alone)

    def test_rerun_review_replaces_the_first(self) -> None:
        clrev: dict[str, dict[str, object]] = {"CLREV-L": self.PASS}
        cdx: dict[str, object] = {"step": "CDX", "id": "CDX-L"}
        for events in ((), (cdx,), (cdx, {**cdx, "id": "CDX-LR2"})):
            for order in (("CDX-L", "CDX-LR2"), ("CDX-LR2", "CDX-L")):
                with self.subTest(events=len(events), order=order):
                    def run(first: dict[str, object], again: dict[str, object]) -> tuple[str, object, object]:
                        lanes = {"CDX-L": first, "CDX-LR2": again}
                        return self.judge(*events, **clrev, **{name: lanes[name] for name in order})
                    self.assertEqual(run(self.RED, self.PASS), self.AGREE)
                    self.assert_blocked(run(self.PASS, self.RED), "CDX-LR2")
                    self.assert_pending(run(self.PASS, self.RUNNING), "CDX-LR2")
        ten = {"CDX-LR10": self.RED, "CDX-LR9": self.PASS, "CDX-LR2": self.PASS}
        self.assert_blocked(self.judge(**clrev, **ten), "CDX-LR10")  # a number, not a text
        for name in ("CLREV-LR2", "CDX-LR0", "CDX-LR02", "CDX-LR12345", "CDX-LR", "CDX-LR2X"):
            with self.subTest(name):  # no rerun: the first review still decides
                self.assertEqual(self.judge(**clrev, **{"CDX-L": self.PASS, name: self.RED}), self.AGREE)

    def test_neg_review_of_another_slice_with_a_longer_name_does_not_count(self) -> None:
        clrev: dict[str, dict[str, object]] = {"CLREV-L": self.PASS}
        for name in ("CDX-LX", "CDX-L-PS", "CDX-XL", "CDX-", "CDX", "cdx-L", "XCDX-L", "CDXL"):
            with self.subTest(name):
                self.assert_pending(self.judge(**clrev, **{name: self.PASS}), "declared chain")
        # LR2 is a slice of its own: CDX-LR2 is its first review, not the second one of L
        self.assert_pending(self.judge(**clrev, **{"CDX-LR2": self.PASS, "LR2": self.PASS}), "declared chain")
        cases: tuple[tuple[dict[str, object], dict[str, tuple[str, ...] | None], object], ...] = (
                ({"L": {}, "LR2": {}, "CDX-LR2": {}}, {}, {("LR2", "CDX"): (0, "CDX-LR2")}),
                ({"L": {}, "CDX-LR2": {}}, {"LR2": ("CDX",)}, {("LR2", "CDX"): (0, "CDX-LR2")}),
                ({"L": {}, "CDX-LR2": {}}, {}, {("L", "CDX"): (2, "CDX-LR2")}),
                ({"CDX-ZR2": {}, "CDX-Z": {}, "INT-L": {}, "L": {}}, {}, {}))
        for lanes, declared, want in cases:
            with self.subTest(str(lanes)[:80]):
                snap = n6_shadow.Snapshot(lanes, (), {}, declared=declared)
                self.assertEqual(n6_shadow.review_lanes(snap), want)


if __name__ == "__main__":
    unittest.main()
