"""N6-SHADOWDIFF1: the daily shadow diff classifies each disagreement once, reads only."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import sqlite3
import tempfile
import contextlib
import unittest
from contextlib import closing
from unittest import mock
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from jarvis import n6_shadow
from jarvis.n6_kpi import KpiRow, record
from tests.adversarial import HOSTILE_PATH_PARTS, each

ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location("n6_shadow_diff", ROOT / "scripts" / "n6_shadow_diff.py")
assert _SPEC and _SPEC.loader
diff = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(diff)

TZ = timezone(timedelta(hours=3))
SHADOW = datetime(2026, 11, 1, tzinfo=TZ)
SHA = "a" * 40
DAY = date(2026, 11, 13)


def _ts(*ymd: int) -> float:
    return datetime(*ymd, tzinfo=TZ).timestamp()


def _note(lane: str, n6_reason: str, at: datetime = SHADOW) -> str:
    text = f"{lane} disagree: conveyor pass (lane finished PASS); n6 block ({n6_reason})"
    return json.dumps({"at": at.isoformat(), "text": text})


def _onote(lane: str, origin: str, at: datetime, verdict: str = "agree") -> str:
    n6, why = ("pass", "agree") if verdict != "disagree" else ("block", "report says ```")
    conv = "block" if verdict == "false_pass" else "pass"
    text = (f"{lane} {verdict}: conveyor {conv} (lane finished PASS); n6 {n6} ({why})"
            f" [origin={origin}]")
    return json.dumps({"at": at.isoformat(), "text": text})


def count_index_builds(*modules: object) -> tuple[list[object], contextlib.ExitStack]:
    """N6SHADOWFIX3: every chain_index build, patched where it is defined and where it is imported."""
    real, built, stack = n6_shadow.chain_index, [], contextlib.ExitStack()

    def counting(snap: object) -> dict[str, list[str]]:
        built.append(snap)  # the snapshot is kept alive, so its id stays unique for the count
        return real(snap)
    for module in (n6_shadow, *modules):
        stack.enter_context(mock.patch.object(module, "chain_index", counting))
    return built, stack


class ShadowDiffTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for sub in ("build/n6", "build/conveyor", "build/reports"):
            (self.root / sub).mkdir(parents=True)
        lanes = {
            "HEALED": {"finished": True, "status": "PASS", "finished_ts": _ts(2026, 11, 5),
                       "files": ["jarvis/x.py"]},
            "OLD": {"finished": True, "status": "PASS", "finished_ts": _ts(2026, 10, 10),
                    "files": ["jarvis/y.py"]},
            "GOOD": {"finished": True, "status": "PASS", "finished_ts": _ts(2026, 11, 6),
                     "files": ["jarvis/z.py"]},
        }
        self._w("build/conveyor/lanes.json", json.dumps(lanes))
        heal = {"ts": _ts(2026, 11, 5), "event": "heal", "lane": "HEALED", "was": "BLOCKED",
                "status": "PASS", "by": "HEALED2"}
        self._w("build/conveyor/events.jsonl", json.dumps(heal) + "\n")
        self._w("build/reports/HEALED.md", "STATUS: BLOCKED\nCOMMIT: none\n")
        self._w("build/reports/OLD.md", "STATUS: PASS\nBRANCH: b\n")
        self._w("build/reports/GOOD.md", f"STATUS: PASS\nCOMMIT: {SHA}\n")
        notes = [_note("HEALED", "report says STATUS: BLOCKED"),
                 _note("OLD", "report needs exactly one 40-hex COMMIT"),
                 "{not json", '{"at": "x", "text": 1}',
                 _note("GOOD", "report says ```", SHADOW + timedelta(days=6))]
        self._w("build/n6/notes.jsonl", "\n".join(notes) + "\n")
        self._w("build/n6/SHADOW_ON", "")
        record(self.root / "build/n6/kpi.db",
               KpiRow("GOOD", "n6", False, 0, 0, 0, 1.0, 0, SHADOW))

    def _w(self, rel: str, text: str) -> None:
        (self.root / rel).write_text(text, encoding="utf-8")

    def _records(self) -> dict[str, dict]:
        rep = diff.build(self.root, DAY)
        return {r["lane"]: r for r in rep["records"]}

    def test_n6runlog1_an_old_note_without_durations_still_reads_beside_a_new_one(self) -> None:
        old = _onote("OLDROW", "live", SHADOW)
        new = json.loads(_onote("NEWROW", "live", SHADOW))
        new["text"] = new["text"].replace(" [origin=live]", " [conveyor_s=60.0] [n6_s=1.0] [origin=live]")
        path = self.root / "build/n6/runlog.jsonl"
        path.write_text(old + "\n" + json.dumps(new) + "\n", encoding="utf-8")
        counts, newest, _, live = diff.read_notes(path)
        self.assertEqual((counts["agree"], counts["other"]), (2, 0))
        self.assertEqual(set(newest), {"OLDROW", "NEWROW"})
        self.assertEqual(len(live), 2)

    def test_healed_lane_with_blocked_report_is_orchestrator_wrong(self) -> None:
        r = self._records()["HEALED"]
        self.assertEqual((r["class"], r["rule"], r["behaviour"], r["era"]),
                         ("orchestrator_or_conveyor_wrong", "report_not_pass", "R12", "live"))
        self.assertIn("build/conveyor/events.jsonl:1", r["evidence"])

    def test_old_no_commit_report_is_stricter_format_sweep(self) -> None:
        r = self._records()["OLD"]
        self.assertEqual((r["class"], r["rule"], r["era"]), ("n6_stricter_format", "pre_rule", "sweep"))

    def test_live_block_of_valid_pass_report_is_n6_wrong(self) -> None:
        rep = diff.build(self.root, DAY)
        r = {x["lane"]: x for x in rep["records"]}["GOOD"]
        self.assertEqual((r["class"], r["rule"], r["era"]), ("n6_wrong", "rule_accepts", "live"))
        self.assertEqual(r["kpi"], {"n6": False})
        self.assertEqual(rep["live"]["n6_wrong"], 1)
        self.assertIn("GOOD (live, rule_accepts)", diff.render_md(rep))

    def _live_notes(self) -> None:
        d = lambda n: SHADOW + timedelta(days=n)  # noqa: E731
        extra = [_onote("X1", "live", d(1)), _onote("X2", "live", d(2)),
                 _onote("GOOD", "live", d(3), "disagree"), _onote("FP", "live", d(4), "false_pass"),
                 _onote("S1", "sweep", d(3)), _onote("R1", "replay", d(3))]
        with (self.root / "build/n6/notes.jsonl").open("a", encoding="utf-8") as fh:
            fh.write("\n".join(extra) + "\n")
        lanes = json.loads((self.root / "build/conveyor/lanes.json").read_text(encoding="utf-8"))
        lanes["FP"] = {"finished": True, "status": "BLOCKED", "finished_ts": _ts(2026, 11, 5),
                       "files": ["jarvis/f.py"]}  # measurable, so its n6 pass is a false_pass
        self._w("build/conveyor/lanes.json", json.dumps(lanes))
        self._w("build/reports/FP.md", "STATUS: BLOCKED\nCOMMIT: none\n")

    def test_notes_without_an_origin_marker_are_never_live(self) -> None:
        rep = diff.build(self.root, DAY)
        self.assertEqual((rep["live_rounds"], rep["live_unsafe"]), (0, 0))

    def test_live_rounds_and_unsafe_count_only_marked_live_notes_since_the_date(self) -> None:
        self._live_notes()
        rep = diff.build(self.root, DAY)
        self.assertEqual((rep["live_rounds"], rep["live_false_pass"], rep["live_n6_wrong"],
                          rep["live_unsafe"]), (4, 1, 1, 2))
        rep = diff.build(self.root, DAY, since=date(2026, 11, 3))
        self.assertEqual((rep["since"], rep["live_rounds"], rep["live_unsafe"]),
                         ("2026-11-03", 3, 2))
        rep = diff.build(self.root, DAY, since=date(2026, 11, 6))
        self.assertEqual((rep["live_rounds"], rep["live_unsafe"]), (0, 0))
        self.assertIn("Live rounds: 4", diff.render_md(diff.build(self.root, DAY)))

    def test_later_agree_note_for_same_lane_does_not_hide_an_earlier_live_unsafe_note(self) -> None:
        self._live_notes()
        d = lambda n: SHADOW + timedelta(days=n)  # noqa: E731
        later = [_onote("FP", "sweep", d(5)), _onote("GOOD", "live", d(5))]  # newest per lane: agree
        with (self.root / "build/n6/notes.jsonl").open("a", encoding="utf-8") as fh:
            fh.write("\n".join(later) + "\n")
        rep = diff.build(self.root, DAY)
        self.assertEqual((rep["live_rounds"], rep["live_false_pass"], rep["live_n6_wrong"],
                          rep["live_unsafe"]), (5, 1, 1, 2))
        rep = diff.build(self.root, DAY, since=date(2026, 11, 6))  # only the later live agree note remains
        self.assertEqual((rep["live_rounds"], rep["live_unsafe"]), (1, 0))

    def test_cli_since_prints_the_counts_and_writes_nothing(self) -> None:
        import contextlib
        import io
        self._live_notes()
        at = _ts(2026, 12, 1)  # both live disagreements' reports rewritten after their notes
        for lane in ("GOOD", "FP"):
            os.utime(self.root / f"build/reports/{lane}.md", (at, at))
        before = sorted(self.root.rglob("*"))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(diff.main(["--root", str(self.root), "--since", "2026-11-03",
                                        "--summary"]), 0)
        self.assertEqual(out.getvalue().splitlines(),
                         ["SINCE: 2026-11-03", "LIVE ROUNDS: 3",
                          "LIVE UNSAFE: 2 (false_pass 1, n6_wrong 1)", "LIVE UNPROVEN: 2"])
        self.assertEqual(sorted(self.root.rglob("*")), before)

    def test_same_inputs_give_identical_json(self) -> None:
        js, _ = diff.write(self.root, DAY)
        first = js.read_bytes()
        diff.write(self.root, DAY)
        self.assertEqual(js.read_bytes(), first)

    def test_inputs_stay_read_only(self) -> None:
        inputs = [p for p in self.root.rglob("*") if p.is_file()]

        def seen() -> dict[Path, tuple[str, int]]:
            return {p: (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
                    for p in inputs}

        before = seen()
        js, md = diff.write(self.root, DAY)
        self.assertEqual(seen(), before)
        written = {p for p in self.root.rglob("*") if p.is_file()} - set(inputs)
        self.assertEqual(written, {js, md})
        self.assertFalse((self.root / "build/n6/LIMITED_ON").exists())

    def _add_code_lane(self, lane: str, report: str) -> dict:
        """A post-rule code lane whose report N6 blocks on the commit line."""
        path = self.root / "build/conveyor/lanes.json"
        lanes = json.loads(path.read_text(encoding="utf-8"))
        lanes[lane] = {"finished": True, "status": "PASS", "finished_ts": _ts(2026, 11, 7),
                       "files": ["jarvis/q.py"]}
        path.write_text(json.dumps(lanes), encoding="utf-8")
        self._w(f"build/reports/{lane}.md", report)
        with (self.root / "build/n6/notes.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(_note(lane, "report needs exactly one 40-hex COMMIT") + "\n")
        return self._records()[lane]

    def test_commit_none_with_hex_on_another_key_is_pass_without_commit(self) -> None:
        for extra in (f"BASE_COMMIT: {SHA}", f"PARENT: {SHA}", f"commit-base {SHA}"):
            r = self._add_code_lane("NOCOMMIT", f"STATUS: PASS\nCOMMIT: none\n{extra}\n")
            self.assertEqual((r["class"], r["rule"]),
                             ("orchestrator_or_conveyor_wrong", "pass_without_commit"), extra)

    def test_commit_line_with_a_named_sha_still_counts(self) -> None:
        for line in ("COMMIT: aaaaaaa", f"`COMMIT: {SHA}` (amended)", f"commit: {SHA[:12]}"):
            r = self._add_code_lane("NAMED", f"STATUS: PASS\n{line}\n")
            self.assertEqual((r["class"], r["rule"]), ("n6_stricter_format", "format_only"), line)

    def test_wal_kpi_db_is_refused_and_left_untouched(self) -> None:
        db = self.root / "build/n6/kpi.db"
        with closing(sqlite3.connect(db)) as con:
            self.assertEqual(con.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
            con.commit()
        self.assertEqual(db.read_bytes()[18:20], b"\x02\x02")
        side = [db.with_name(db.name + s) for s in ("-wal", "-shm")]
        for p in side:
            p.unlink(missing_ok=True)
        before = hashlib.sha256(db.read_bytes()).hexdigest()
        with self.assertRaisesRegex(RuntimeError, "WAL mode"):
            diff.read_kpi(db)
        self.assertEqual(diff.main(["--root", str(self.root), "--date", DAY.isoformat()]), 2)
        self.assertEqual([p.exists() for p in side], [False, False])
        self.assertEqual(hashlib.sha256(db.read_bytes()).hexdigest(), before)

    def test_stale_wal_or_garbage_kpi_db_is_refused_without_sidecars(self) -> None:
        db = self.root / "build/n6/kpi.db"
        wal = db.with_name(db.name + "-wal")
        wal.write_bytes(b"stale")
        with self.assertRaisesRegex(RuntimeError, "WAL mode"):
            diff.read_kpi(db)
        self.assertFalse(db.with_name(db.name + "-shm").exists())
        wal.unlink()
        db.write_bytes(b"x" * 100)
        with self.assertRaisesRegex(RuntimeError, "not a readable sqlite db"):
            diff.read_kpi(db)

    def test_malformed_note_lines_are_counted(self) -> None:
        rep = diff.build(self.root, DAY)
        self.assertEqual((rep["notes"]["lines"], rep["notes"]["malformed"]), (5, 2))
        self.assertEqual(len(rep["records"]), 3)

    # N6DAILY1: date-range backfill from the existing notes; each day sees only notes before it ends.
    def _files(self) -> dict[str, bytes]:
        return {p.relative_to(self.root).as_posix(): p.read_bytes()
                for p in self.root.rglob("*") if p.is_file()}

    def test_until_drops_later_notes_entirely(self) -> None:
        rep = diff.build(self.root, DAY, until=SHADOW + timedelta(days=1))
        self.assertEqual(sorted(r["lane"] for r in rep["records"]), ["HEALED", "OLD"])
        self.assertEqual(rep["notes"]["lines"], 4)  # GOOD's note is gone, malformed lines stay

    def test_backfill_writes_one_report_per_day_and_nothing_else(self) -> None:
        before = self._files()
        out = self.root / "build/n6/daily"
        code = diff.main(["--root", str(self.root), "--backfill", "2026-11-01", "2026-11-07"])
        self.assertEqual(code, 0)
        after = self._files()
        self.assertEqual({k: v for k, v in after.items() if k in before}, before)  # inputs unchanged
        days = [f"2026-11-0{n}" for n in range(1, 8)]
        self.assertEqual(set(after) - set(before),
                         {f"build/n6/daily/{d}{e}" for d in days for e in (".json", ".md")})
        first = json.loads((out / "2026-11-01.json").read_text(encoding="utf-8"))
        last = json.loads((out / "2026-11-07.json").read_text(encoding="utf-8"))
        self.assertEqual((first["date"], len(first["records"])), ("2026-11-01", 2))
        self.assertEqual((last["date"], len(last["records"])), ("2026-11-07", 3))

    def test_backfill_end_before_start_is_refused(self) -> None:
        import contextlib
        import io
        with contextlib.redirect_stderr(io.StringIO()) as err:
            code = diff.main(["--root", str(self.root), "--backfill", "2026-11-03", "2026-11-01"])
        self.assertEqual(code, 2)
        self.assertIn("before start", err.getvalue())
        self.assertFalse((self.root / "build/n6/daily").exists())

    def test_build_makes_the_chain_index_once_per_snapshot(self) -> None:
        plain = diff.build(self.root, DAY)
        built, patched = count_index_builds(diff)
        with patched:
            counted = diff.build(self.root, DAY)
        self.assertEqual(counted, plain)
        self.assertEqual(len(built), 1)


V1 = f"STATUS: PASS\nCOMMIT: {SHA}\nCOMMIT: {'b' * 40}\n".encode()  # APILANEMODEL1 first version
V2 = f"STATUS: PASS\nCOMMIT: {SHA}\n"  # the clean rewrite on disk today


class SnapDiffTest(unittest.TestCase):
    """N6SNAP1: a hashed note is judged against the kept snapshot only, never today's report."""
    setUp, _w, _records = ShadowDiffTest.setUp, ShadowDiffTest._w, ShadowDiffTest._records

    def lane(self, lane: str, marker: str, kept: bytes | None = None, sha: str | None = None) -> dict:
        path = self.root / "build/conveyor/lanes.json"
        lanes = json.loads(path.read_text(encoding="utf-8"))
        lanes[lane] = {"finished": True, "status": "PASS", "finished_ts": _ts(2026, 11, 7),
                       "files": ["jarvis/q.py"]}
        path.write_text(json.dumps(lanes), encoding="utf-8")
        self._w(f"build/reports/{lane}.md", V2)
        if kept is not None:
            snap = self.root / "build/n6/snap" / f"{lane}-{(sha or hashlib.sha256(kept).hexdigest())[:16]}.md"
            snap.parent.mkdir(exist_ok=True)
            snap.write_bytes(kept)
        text = (f"{lane} disagree: conveyor pass (lane finished PASS); n6 block "
                f"(report needs exactly one 40-hex COMMIT){marker} [origin=live]")
        with (self.root / "build/n6/notes.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": SHADOW.isoformat(), "text": text}) + "\n")
        return self._records()[lane]

    def test_rewritten_report_is_judged_by_its_first_version_not_n6_wrong(self) -> None:
        sha = hashlib.sha256(V1).hexdigest()
        r = self.lane("APILANEMODEL1", f" [report_sha256={sha}]", V1)
        self.assertNotEqual(r["class"], "n6_wrong")
        self.assertIn(f"build/n6/snap/APILANEMODEL1-{sha[:16]}.md", r["evidence"])
        before = sorted(self.root.rglob("*"))
        rep = diff.build(self.root, DAY)
        self.assertEqual(rep["legacy"], 3)  # HEALED, OLD, GOOD from setUp
        self.assertEqual(sorted(self.root.rglob("*")), before)  # the diff only reads snap/

    def test_legacy_note_keeps_todays_behaviour(self) -> None:
        r = self.lane("APILANEMODEL1", "")
        self.assertEqual((r["class"], r["rule"]), ("n6_wrong", "rule_accepts"))
        self.assertIn("build/reports/APILANEMODEL1.md", r["evidence"])
        rep = diff.build(self.root, DAY)
        self.assertEqual(rep["legacy"], 4)
        self.assertIn("Legacy notes (no report_sha256): 4", diff.render_md(rep))

    def test_unkept_snapshot_is_not_measurable_with_the_reason(self) -> None:
        sha = hashlib.sha256(V1).hexdigest()
        cases = (("MISS", f" [report_sha256={sha}]", None, "snap_missing"),
                 ("MISM", f" [report_sha256={sha}]", b"STATUS: PASS\n", "snap_mismatch"),
                 ("OVER", " [snap=snap_oversize]", None, "snap_oversize"),
                 ("CONF", f" [report_sha256={sha}] [snap=snap_conflict]", V1, "snap_conflict"),
                 ("A.B", " [snap=snap_bad_id]", None, "snap_bad_id"))
        for lane, marker, kept, why in cases:
            with self.subTest(lane=lane):
                r = self.lane(lane, marker, kept, sha)
                self.assertEqual((r["class"], r["rule"]), ("not_measurable", why))

    def test_judged_report_refuses_bad_ids_and_oversize_files(self) -> None:
        sha = "c" * 64
        hostile = tuple(p for p in HOSTILE_PATH_PARTS if not (p.isascii() and p.isalnum()))  # "DATA" is a legal id
        each(self, hostile,
             lambda lane: self.assertEqual(diff.judged_report(self.root, lane, sha, None), (None, "snap_bad_id")))
        big = self.root / "build/n6/snap" / f"BIG-{sha[:16]}.md"
        big.parent.mkdir()
        big.write_bytes(b"")
        os.truncate(big, n6_shadow.SNAP_MAX_BYTES + 1)  # sparse, C11
        self.assertEqual(diff.judged_report(self.root, "BIG", sha, None), (None, "snap_oversize"))
        undecodable = hashlib.sha256(b"\xff").hexdigest()
        (self.root / "build/n6/snap" / f"BAD-{undecodable[:16]}.md").write_bytes(b"\xff")
        self.assertEqual(diff.judged_report(self.root, "BAD", undecodable, None), (None, "snap_undecodable"))


class RewrittenReportTest(unittest.TestCase):
    """N6CLASSIFY1: a report rewritten after N6's note is judged from the snap or counted unproven."""
    setUp, _w, _records, lane = ShadowDiffTest.setUp, ShadowDiffTest._w, ShadowDiffTest._records, SnapDiffTest.lane

    def touched(self, lane: str, marker: str, after: timedelta, kept: bytes | None = None) -> dict:
        self.lane(lane, marker, kept)
        at = (SHADOW + after).timestamp()  # the note is at SHADOW; the mtime is injected, no wall clock
        os.utime(self.root / f"build/reports/{lane}.md", (at, at))
        return self._records()[lane]

    def test_rewritten_report_with_a_snap_is_classified_from_the_snap(self) -> None:
        sha = hashlib.sha256(V1).hexdigest()
        r = self.touched("APILANEMODEL1", f" [report_sha256={sha}]", timedelta(minutes=2), V1)
        self.assertEqual((r["class"], r["rule"]), ("n6_stricter_format", "format_only"))  # V1, not V2
        self.assertIn(f"build/n6/snap/APILANEMODEL1-{sha[:16]}.md", r["evidence"])
        self.assertEqual((r["report_rewritten"], r["unproven"]), (True, False))
        self.assertEqual(diff.build(self.root, DAY)["live_unproven"], 0)

    def test_rewritten_report_without_a_snap_is_unproven_and_live_unsafe_is_unchanged(self) -> None:
        r = self.touched("DORASCREEN2R2FIX", "", timedelta(minutes=7))
        self.assertEqual((r["class"], r["rule"]), ("n6_wrong", "rule_accepts"))
        self.assertEqual((r["report_rewritten"], r["unproven"]), (True, True))
        rep = diff.build(self.root, DAY)
        self.assertEqual((rep["live_unproven"], rep["live_unproven_lanes"]), (1, ["DORASCREEN2R2FIX"]))
        self.assertEqual((rep["live_n6_wrong"], rep["live_unsafe"], rep["live"]["n6_wrong"]), (1, 1, 2))  # + GOOD
        self.assertIn("Live unproven (report rewritten after the note, no snap): 1 (DORASCREEN2R2FIX)",
                      diff.render_md(rep))

    def test_untouched_report_is_classified_as_today(self) -> None:
        r = self.touched("GOODX", "", -timedelta(hours=1))
        self.assertEqual((r["class"], r["rule"]), ("n6_wrong", "rule_accepts"))
        self.assertEqual((r["report_rewritten"], r["unproven"]), (False, False))
        rep = diff.build(self.root, DAY)
        self.assertEqual((rep["live_unproven"], rep["live_unsafe"]), (0, 1))
        self.assertIn("Live unproven (report rewritten after the note, no snap): 0;", diff.render_md(rep))


if __name__ == "__main__":
    unittest.main()
