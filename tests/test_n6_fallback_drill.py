"""N6ROLLDRILL1: the fallback-switch rehearsal runs only in its own temp copy, loses or doubles
no slice, resolves a flip between intent and receipt as UNKNOWN_OUTCOME, and leaves one manager."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if "n6_fallback_drill" not in sys.modules:
    _spec = importlib.util.spec_from_file_location("n6_fallback_drill", ROOT / "scripts" / "n6_fallback_drill.py")
    sys.modules["n6_fallback_drill"] = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(sys.modules["n6_fallback_drill"])
drill = sys.modules["n6_fallback_drill"]
lr, n6_lease = drill.lr, drill.n6_lease
LIVE_SWITCH = ROOT / "build" / "n6" / "LIMITED_ON"


# -- N6LIVEDRILL2 (K260-3): the live observer, one case per DRILL_TABLE row, each in its own temp root -----------
table = drill.table
if "n6_phase_exit" not in sys.modules:
    _pspec = importlib.util.spec_from_file_location("n6_phase_exit", ROOT / "scripts" / "n6_phase_exit.py")
    sys.modules["n6_phase_exit"] = importlib.util.module_from_spec(_pspec)
    _pspec.loader.exec_module(sys.modules["n6_phase_exit"])
phase_exit = sys.modules["n6_phase_exit"]
_cspec = importlib.util.spec_from_file_location("n6drill_conveyor", ROOT / "scripts" / "conveyor.py")
conveyor = importlib.util.module_from_spec(_cspec)
_cspec.loader.exec_module(conveyor)
LANES, DEPS, CLAIM = "build/conveyor/lanes.json", "build/n6/deps.json", "build/n6/claim.json"
RESULT, ON, RECEIPT = "build/n6/claim_result.json", "build/n6/LIMITED_ON", "build/n6/fallback_drill.json"
STARTED, LIVE = "build/conveyor/inbox/started/", "build/n6/drill_live"
LOCK = "build/n6/fallback_drill.lock"
HELD = {"epoch": 1, "owner": "n6", "slice_id": "S1", "expires": drill.T0 + 900, "applied": []}
RES = {"epoch": 1, "slice_id": "S1", "state": "started", "reason": ""}
DEP = {"deps": [], "int": False, "sha": None, "pushed": False}
SIGNED = {"id": "drill", "decision": "K171", "signed_at": "2026-01-01T00:00:00Z"}
OPENED = {"signoff_id": "drill", "decision": "K171", "opened_at": "2026-01-01T00:00:00Z"}
AT = 1_797_000_000  # injected clock for the marker names
LATER = AT + 3600


def marker(sid, at=AT):
    """The started marker name the conveyor itself writes (Conveyor.started_path), on an injected clock."""
    with tempfile.TemporaryDirectory() as tmp:
        return conveyor.Conveyor.started_path(SimpleNamespace(now=lambda: at, inbox=Path(tmp)), sid).name


def _off_starts(t):
    """scripts/conveyor.py as it is once it starts pending N6 slices with the switch off (N6INBOXPACK1RL)."""
    p = mock.patch.object(importlib.import_module("scripts.conveyor"), "N6_OFF_STARTS", True, create=True)
    p.start()
    t.addCleanup(p.stop)


def _add_s2(t):
    t.edit(DEPS, lambda v: {**v, "backlog": [*v["backlog"], {"id": "S2", "state": "pending", **DEP}]})


def _drop_s2(t):
    t.edit(DEPS, lambda v: {**v, "backlog": [e for e in v["backlog"] if e["id"] != "S2"]})


def _lane(**kw):
    return lambda v: {**v, "S1": {**v["S1"], **kw}}


def _dep_state(t, sid, state):
    t.edit(DEPS, lambda v: {**v, "backlog": [{**e, "state": state} if e["id"] == sid else e for e in v["backlog"]]})


def _s2_running(t):  # CDX F3: a slice N6 already runs, with no started marker of its own
    t.edit(DEPS, lambda v: {**v, "backlog": [*v["backlog"], {"id": "S2", "state": "started", **DEP}]})
    t.edit("build/conveyor/backlog.json", lambda v: {"slices": [
        *v["slices"], {"id": "S2", "tier": "T1", "n6": True, "depends_on": []}]})
    t.edit(LANES, lambda v: {**v, "S2": {"id": "aaaa0001", "status": None, "finished": False}})


def _s2_done(lane_id, *markers):
    def end(t):
        t.edit(LANES, lambda v: {**v, "S2": {"id": lane_id, "status": "PASS", "finished": True}})
        _dep_state(t, "S2", "done")
        for name in markers:
            t.put(STARTED + name, "S2")
    return end


# rid: (slice whose rows hold rid, overall, before begin, after the flip, S1 lane at end / flip)
CASES = {
    "DT01": ("S1", "PASS", None, None, {}),
    "DT02": ("S1", "FAIL", None, None, {"status": "FAIL"}),
    "DT03": ("S2", "FAIL", _add_s2, _drop_s2, {}),
    "DT04": ("S2", "NOT_YET", _add_s2, None, {}),
    "DT05": ("S1", "NOT_YET", None, None, {"finished": False}),
    "DT06": ("S1", "FAIL", None, lambda t: t.put(CLAIM, {**HELD, "epoch": 2}), {}),
    "DT07": ("S1", "FAIL", None, lambda t: t.put(STARTED + marker("S1", LATER), "S1"), {}),
    "DT08": ("S1", "FAIL", None, lambda t: t.edit(LANES, _lane(id="deadbeef")), {}),
    "DT09": ("S0", "NOT_YET", None, lambda t: t.put(STARTED + marker("S9", LATER), "S9"), {}),
    "DT10": ("S1", "NOT_YET", None, lambda t: t.put(RESULT, {**RES, "state": ""}), {}),
    "DT11": ("S0", "NOT_YET", None,
             lambda t: t.edit(LANES, lambda v: {**v, "S0": {"id": None, "status": "FAIL", "finished": True}}), {}),
    "DT12": ("S1", "NOT_YET", None, lambda t: t.put(LANES, '{"S1": {}, "S1": {}}'), {}),
    "DT13": ("S0", "PASS", None, None, {}),
    "DT15": ("S1", "NOT_YET", None, None, {"finished": "true"}),
    "DT16": ("S1", "NOT_YET", None, None, {"flip": False}),
    "DT18": ("S1", "NOT_YET", None, lambda t: (t.root / RESULT).unlink(), {}),
    "DT19": ("S1", "NOT_YET", None, lambda t: t.patch_read("lanes.json"), {}),
    "DT20": ("S1", "NOT_YET", None, lambda t: t.patch_read("claim_result.json"), {}),
}


class DrillTableEngineTests(unittest.TestCase):
    """K260-3: every DRILL_TABLE row reached by a live begin/end in a temp root; the receipt only on PASS."""

    def setUp(self):
        _off_starts(self)

    def put(self, rel, obj):
        (self.root / rel).write_text(obj if isinstance(obj, str) else json.dumps(obj), encoding="utf-8")

    def edit(self, rel, fn):
        self.put(rel, fn(json.loads((self.root / rel).read_text(encoding="utf-8"))))

    def fresh(self):
        self.root = Path(os.path.realpath(tempfile.mkdtemp(prefix="n6live-")))
        self.addCleanup(shutil.rmtree, self.root, True)
        (self.root / STARTED).mkdir(parents=True)
        (self.root / "build/n6/signoff").mkdir(parents=True)
        self.put("build/conveyor/backlog.json", {"slices": [
            {"id": s, "tier": "T1", "n6": True, "depends_on": []} for s in ("S1", "S0")]})
        self.put(DEPS, {"version": 1, "backlog": [{"id": "S1", "state": "started", **DEP},
                                                  {"id": "S0", "state": "done", **DEP}]})
        for rel, obj in ((LANES, {"S1": {"id": drill.receipt_id("S1"), "status": None, "finished": False}}),
                         (CLAIM, HELD), ("build/n6/lease.json", HELD), (RESULT, RES),
                         (STARTED + marker("S1"), "S1"), ("build/n6/signoff/drill.json", SIGNED),
                         (ON, OPENED)):
            self.put(rel, obj)
        return self.root

    def patch_read(self, name):
        real, seen = drill.read_json, []

        def fake(path):
            if Path(path).name != name:
                return real(path)
            if name != "lanes.json":
                return None, "dangling"
            seen.append(path)
            v, err = real(path)
            return (dict(v, S9=v["S1"]), err) if len(seen) % 2 == 0 else (v, err)
        patcher = mock.patch.object(drill, "read_json", fake)
        patcher.start()
        return patcher

    def run_case(self, rid, **over):
        sid, verdict, begin, end, kw = CASES[rid]
        kw = {**kw, **over}
        root = self.fresh()
        if begin:
            begin(self)
        drill.live_begin(root, "S1")
        self.begun = (root / LIVE / "S1.begin.json").read_bytes()
        if kw.get("flip", True):
            (root / ON).unlink()  # the operator's flip, done by the test: the script never touches LIMITED_ON
            drill.live_flipped(root, "S1")
        self.edit(LANES, _lane(status=kw.get("status", "PASS"), finished=kw.get("finished", True)))
        stop = end(self) if end else None
        try:
            res = drill.live_end(root, "S1")
        finally:
            getattr(stop, "stop", lambda: None)()
        self.assertEqual(res["verdict"], verdict, res["rows"])
        self.assertIn(rid, res["rows"][sid])
        self.assertEqual((root / RECEIPT).is_file(), verdict == "PASS")
        return res

    def clean(self):
        res = self.run_case("DT01")
        return res["before"], res["after"]

    def test_dt01_end_done_ok(self):
        self.assertEqual(self.run_case("DT01")["rows"], {"S0": ["DT13"], "S1": ["DT01"]})

    def test_dt02_end_fail_lost(self):
        self.assertEqual(self.run_case("DT02")["lost"], 1)

    def test_dt03_absent_at_end_lost(self):
        self.assertEqual(self.run_case("DT03")["rows"]["S2"], ["DT03"])

    def test_dt04_pending_stays_pending_not_yet(self):
        self.assertEqual(self.run_case("DT04")["lost"], None)

    def test_dt05_started_stays_started_not_yet(self):
        self.assertIn("DT15", self.run_case("DT05")["rows"]["S1"])

    def test_dt06_two_epochs_doubled(self):
        self.assertEqual(self.run_case("DT06")["doubled"], 1)

    def test_dt07_second_start_doubled(self):
        self.assertEqual(self.run_case("DT07")["doubled"], 1)

    def test_dt08_lane_id_changed_doubled(self):
        self.assertEqual(self.run_case("DT08")["doubled"], 1)

    def test_dt09_marker_outside_baseline_not_yet(self):
        self.assertIn("DT09", self.run_case("DT09")["rows"]["S1"])

    def test_dt10_empty_claim_result_not_yet(self):
        self.run_case("DT10")

    def test_dt11_contradiction_not_yet(self):
        self.run_case("DT11")

    def test_dt12_unreadable_record_not_yet(self):
        self.run_case("DT12")
        os.truncate(self.root / RESULT, drill.CAP + 1)
        self.assertEqual(drill.read_json(self.root / RESULT), (None, "unreadable"))

    def test_dt13_finished_before_begin_ok(self):
        self.run_case("DT13")

    def test_dt14_empty_baseline_not_yet(self):
        b, a = self.clean()
        ids = table.classify({"sid": "S1", "drilled": False, "begin": dict(b, deps={}), "end": a})
        self.assertEqual((ids, table.overall(table.outcomes(ids))), (["DT14"], "NOT_YET"))

    def test_dt15_finished_not_bool_not_yet(self):
        self.run_case("DT15")

    def test_dt16_switch_not_flipped_not_yet(self):
        self.run_case("DT16")

    def test_dt17_drilled_not_held_refuses_begin(self):
        b, a = self.clean()
        self.assertIn("DT17", table.classify({"sid": "S1", "drilled": True, "begin": dict(b, result=None), "end": a}))
        self.fresh()
        self.edit(LANES, _lane(status="PASS", finished=True))
        with self.assertRaises(drill.DrillRefused):
            drill.live_begin(self.root, "S1")
        self.assertFalse((self.root / LIVE).exists())

    def test_dt18_outcome_unknown_not_yet(self):
        self.run_case("DT18")

    def test_dt19_lanes_two_versions_not_yet(self):
        self.run_case("DT19")

    def test_dt20_dangling_record_not_yet(self):
        self.run_case("DT20")

    def test_dt21_unmatched_state_not_yet(self):
        b, a = self.clean()
        self.assertEqual(table.classify({"sid": "S5", "drilled": False, "begin": b, "end": a}), ["DT21"])
        self.assertEqual(table.classify({"sid": "S1"}), ["DT21"])

    def test_coverage_every_row_reachable(self):
        seen = set()
        for rid in CASES:
            with self.subTest(rid=rid):
                seen.update(i for ids in self.run_case(rid)["rows"].values() for i in ids)
        b, a = self.clean()
        for rec in ({"sid": "S1", "drilled": False, "begin": dict(b, deps={}), "end": a},
                    {"sid": "S1", "drilled": True, "begin": dict(b, result=None), "end": a},
                    {"sid": "S5", "drilled": False, "begin": b, "end": a}):
            seen.update(table.classify(rec))
        self.assertEqual(seen, {r["id"] for r in table.ROWS})

    def test_neg_receipt_only_on_overall_pass(self):
        self.assertTrue(self.run_case("DT01") and (self.root / RECEIPT).is_file())
        self.run_case("DT02")
        self.assertEqual(json.loads((self.root / LIVE / "S1.failed.json").read_text(encoding="utf-8"))["lost"], 1)
        res = self.run_case("DT04")
        self.assertEqual((res["lost"], res["doubled"]), (None, None))
        self.assertTrue((self.root / LIVE / "S1.not_yet.json").is_file())

    def test_neg_live_mode_never_creates_or_removes_limited_on(self):
        root = self.fresh()
        on, names = (root / ON).read_bytes(), sorted(p.name for p in (root / "build/n6").iterdir())
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(drill.main(["--live", "--slice", "S1", "--begin"], root=root), 0)
        self.assertEqual((root / ON).read_bytes(), on)
        self.assertEqual(sorted(p.name for p in (root / "build/n6").iterdir() if p.name != "drill_live"), names)
        (root / ON).unlink()  # the operator's flip
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(drill.main(["--live", "--slice", "S1", "--flipped"], root=root), 0)
        self.assertFalse((root / ON).exists())
        self.edit(LANES, _lane(status="PASS", finished=True))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(drill.main(["--live", "--slice", "S1", "--end"], root=root), 0)
        self.assertFalse((root / ON).exists())

    def test_neg_duplicate_key_json_not_yet(self):
        self.assertIn("lanes.json", self.run_case("DT12")["after"]["unreadable"])
        self.assertEqual(drill.read_json(self.root / LANES), (None, "unreadable"))

    def test_neg_drilled_slice_blocked_is_lost(self):
        res = self.run_case("DT02", status="BLOCKED")
        self.assertEqual((res["rows"]["S1"], res["verdict"], res["lost"]), (["DT02"], "FAIL", 1))

    # N6LIVEDRILL2-PS (C13): one test per refusal guard of read_json / live_preflight / _out / live_begin / live_end
    def test_neg_read_json_link_dangling_or_unreadable(self):
        root, real = self.fresh(), os.lstat
        link = SimpleNamespace(st_mode=stat.S_IFLNK | 0o777, st_file_attributes=0)
        cases = [(root / "gone.json", link, "dangling"), (root / LANES, link, "unreadable")]
        if hasattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT"):  # Windows junction / reparse point
            rp = SimpleNamespace(st_mode=stat.S_IFREG | 0o666, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
            cases += [(root / "gone.json", rp, "dangling"), (root / LANES, rp, "unreadable")]
        for path, st, want in cases:
            with self.subTest(path=path.name, want=want), \
                    mock.patch.object(drill.os, "lstat", lambda p, path=path, st=st: st if Path(p) == path else real(p)):
                self.assertEqual(drill.read_json(path), (None, want))

    def test_neg_read_json_valid_json_over_cap_unreadable(self):
        path = self.fresh() / "big.json"
        path.write_bytes(b"{}" + b" " * drill.CAP)  # valid JSON, one byte over the cap: refused by size alone
        self.assertEqual(drill.read_json(path), (None, "unreadable"))
        path.write_bytes(b"{}" + b" " * (drill.CAP - 2))
        self.assertEqual(drill.read_json(path), ({}, None))

    def test_neg_read_json_non_finite_unreadable(self):
        path = self.fresh() / "nan.json"
        for raw in (b'{"a": NaN}', b'{"a": Infinity}', b'{"a": -Infinity}'):
            with self.subTest(raw=raw):
                path.write_bytes(raw)
                self.assertEqual(drill.read_json(path), (None, "unreadable"))

    def test_neg_begin_refuses_missing_or_unreadable_backlog_or_lanes(self):
        backlog = "build/conveyor/backlog.json"
        for rel, obj in ((backlog, None), (LANES, None), (LANES, []), (backlog, {"slices": {}}), (backlog, [])):
            with self.subTest(rel=rel, obj=obj):
                self.fresh()
                if obj is None:
                    (self.root / rel).unlink()
                else:
                    self.put(rel, obj)
                self.assert_begin_refused("S1", r"^backlog\.json or lanes\.json missing or unreadable$")

    def test_neg_begin_refuses_protected_lane_in_flight(self):
        for where in ("lane", "backlog"):
            for f in ("uv.lock", "data/jarvis.db", ".env.local"):
                with self.subTest(where=where, f=f):
                    self.fresh()
                    if where == "lane":
                        self.edit(LANES, lambda v, f=f: {"S1": {**v["S1"], "files": [f]}})
                    else:
                        self.edit("build/conveyor/backlog.json",
                                  lambda v, f=f: {"slices": [dict(s, files=[f]) for s in v["slices"]]})
                    self.assert_begin_refused("S1", r"^S1: a protected-range lane is in flight \(")

    def junction(self, target, link):
        try:
            import _winapi
            _winapi.CreateJunction(str(target), str(link))
        except (ImportError, OSError):
            try:
                os.symlink(target, link, target_is_directory=True)
            except OSError:
                self.skipTest("no junction or symlink")

    def test_neg_redirected_drill_live_refused(self):
        root = self.fresh()
        (root / "data").mkdir()
        self.junction(root / "data", root / LIVE)
        for fn in (drill.live_begin, drill.live_flipped, drill.live_end):
            with self.subTest(fn=fn.__name__), \
                    self.assertRaisesRegex(drill.DrillRefused, r"^drill_live leaves the checkout"):
                fn(root, "S1")
        self.assertEqual(list((root / "data").iterdir()), [])

    def assert_begin_refused(self, sid, pattern):
        with self.assertRaisesRegex(drill.DrillRefused, pattern):
            drill.live_begin(self.root, sid)
        self.assertFalse((self.root / LIVE).exists())

    def test_neg_begin_refuses_non_t1_lane_in_flight(self):
        self.fresh()
        self.edit(LANES, lambda v: {**v, "S7": {"id": None, "status": None, "finished": False}})
        self.assert_begin_refused("S1", r"^S7: a non-T1 lane is in flight$")
        self.fresh()
        self.edit("build/conveyor/backlog.json",
                  lambda v: {"slices": [dict(s, tier="T2") if s["id"] == "S1" else s for s in v["slices"]]})
        self.assert_begin_refused("S1", r"^S1: a T2 lane is in flight$")

    def test_neg_begin_refuses_unreadable_lane_record(self):
        for junk in ("x", None, [], 0):
            with self.subTest(junk=junk):
                self.fresh()
                self.edit(LANES, lambda v, junk=junk: {**v, "S0": junk})
                self.assert_begin_refused("S1", r"^S0: unreadable lane record$")

    def test_neg_bad_slice_id_refused(self):
        self.fresh()
        for sid in ("", "../S1", "S 1", "S1/..", "x" * 65, None, "S1\n"):
            with self.subTest(sid=sid):
                self.assert_begin_refused(sid, r"^bad slice id")
                for fn in (drill.live_flipped, drill.live_end):
                    with self.assertRaisesRegex(drill.DrillRefused, r"^bad slice id"):
                        fn(self.root, sid)

    def test_neg_second_begin_refused_record_unchanged(self):
        self.fresh()
        drill.live_begin(self.root, "S1")
        path = self.root / LIVE / "S1.begin.json"
        raw = path.read_bytes()
        with self.assertRaisesRegex(drill.DrillRefused, r"^S1\.begin\.json exists: a drill of S1 already began$"):
            drill.live_begin(self.root, "S1")
        self.assertEqual(path.read_bytes(), raw)

    def test_neg_end_without_usable_begin_record(self):
        self.fresh()
        with self.assertRaisesRegex(drill.DrillRefused, r"^no usable begin record for S1 \(missing or foreign\)$"):
            drill.live_end(self.root, "S1")
        rec = drill.live_begin(self.root, "S1")
        path = self.root / LIVE / "S1.begin.json"
        variants = [{**rec, "kind": "live"}, {**rec, "slice_id": "S0"}, {**rec, "root": str(self.root / "x")}, [rec],
                    json.dumps(rec)[:-1] + ', "kind": "live_begin"}', "﻿" + json.dumps(rec)]
        for i, bad in enumerate(variants):
            with self.subTest(i=i):
                path.write_text(bad if isinstance(bad, str) else json.dumps(bad), encoding="utf-8")
                with self.assertRaisesRegex(drill.DrillRefused, r"^no usable begin record for S1"):
                    drill.live_end(self.root, "S1")
                self.assertFalse((self.root / RECEIPT).exists())

    def test_f1_begin_accepts_the_marker_names_the_conveyor_writes(self):
        def begin(t):
            for lane in ("S0", "S1-PS", "S1.v2", "N6LIVEDRILL2-PSFIX"):
                t.put(STARTED + marker(lane, AT - 60), lane)
        self.assertRegex(marker("S1"), r"^[0-9]{8}-[0-9]{6}-S1[.]md$")
        with mock.patch.dict(CASES, {"DT01": ("S1", "PASS", begin, None, {})}):
            self.assertEqual(self.run_case("DT01")["rows"], {"S0": ["DT13"], "S1": ["DT01"]})

    def break_started(self, how):
        started = self.root / STARTED
        shutil.rmtree(started)
        if how != "missing":
            target = started.with_name("elsewhere")
            target.mkdir()
            self.junction(target, started)
            if how == "dangling":
                target.rmdir()

    def test_f2_missing_or_redirected_started_dir_not_yet(self):
        for how in ("missing", "dangling", "redirected"):
            with self.subTest(how=how, at="begin"):
                self.fresh()
                self.break_started(how)
                self.assert_begin_refused("S1", r"^not a drillable N6 state: switch N6, rows \['DT20'\]$")
            with self.subTest(how=how, at="end"), mock.patch.dict(
                    CASES, {"DT20": ("S1", "NOT_YET", None, lambda t, how=how: t.break_started(how), {})}):
                self.run_case("DT20")

    def test_f3_unmarked_begin_lane_restarted_doubled(self):
        with mock.patch.dict(CASES, {"DT07": (
                "S2", "FAIL", _s2_running, _s2_done("bbbb0002", marker("S2", LATER)), {})}):
            self.assertEqual(self.run_case("DT07")["doubled"], 1)

    def test_f3_lane_id_changed_without_a_marker_not_yet(self):
        with mock.patch.dict(CASES, {"DT09": ("S2", "NOT_YET", _s2_running, _s2_done("bbbb0002"), {})}):
            self.run_case("DT09")

    def test_f3_unmarked_new_lane_on_a_finished_slice_not_yet(self):
        for name, lane in (("running", {"id": "cccc0003", "status": "RUNNING"}),
                           ("finished", {"id": "cccc0003", "status": "PASS", "finished": True})):
            with self.subTest(name=name), mock.patch.dict(CASES, {"DT09": (
                    "S0", "NOT_YET", None,
                    lambda t, lane=lane: t.edit(LANES, lambda v: {**v, "S0": lane}), {})}):
                self.run_case("DT09")

    def test_f3_one_start_stays_one_start(self):
        def marked(t):  # begin taken between the marker write and the lane record
            _s2_running(t)
            t.edit(LANES, lambda v: {k: r for k, r in v.items() if k != "S2"})
            t.put(STARTED + marker("S2"), "S2")
        for name, begin in (("unmarked lane", _s2_running), ("marker before lane", marked)):
            with self.subTest(name=name), \
                    mock.patch.dict(CASES, {"DT01": ("S2", "PASS", begin, _s2_done("aaaa0001"), {})}):
                self.assertEqual(self.run_case("DT01")["rows"]["S2"], ["DT01"])

    def swap_after_snap(self, link):
        real = drill.live_snap

        def fake(root):
            snap = real(root)
            if link.exists():
                link.rename(link.with_name(link.name + ".old"))
            self.junction(self.root / "data", link)
            return snap
        return mock.patch.object(drill, "live_snap", fake)

    def test_f4_drill_live_swapped_after_the_first_check_refused(self):
        for rel in (LIVE, "build/n6"):
            for when in ("begin", "flipped", "PASS", "FAIL"):
                with self.subTest(rel=rel, when=when):
                    root = self.fresh()
                    (root / "data").mkdir()
                    fn = drill.live_begin
                    if when != "begin":
                        drill.live_begin(root, "S1")
                        (root / ON).unlink()
                        fn = drill.live_flipped
                    if when in ("PASS", "FAIL"):
                        fn(root, "S1")
                        self.edit(LANES, _lane(status=when, finished=True))
                        fn = drill.live_end
                    with self.swap_after_snap(root / rel), \
                            self.assertRaisesRegex(drill.DrillRefused, r"^drill_live leaves the checkout"):
                        fn(root, "S1")
                    self.assertEqual(list((root / "data").iterdir()), [])

    def test_f4_drill_live_swapped_right_after_its_mkdir_refused(self):
        root = self.fresh()
        (root / "data").mkdir()
        real = Path.mkdir

        def fake(path, *a, **kw):
            real(path, *a, **kw)
            if path == root / LIVE:
                path.rmdir()
                self.junction(root / "data", path)
        with mock.patch.object(Path, "mkdir", fake), \
                self.assertRaisesRegex(drill.DrillRefused, r"^drill_live leaves the checkout"):
            drill.live_begin(root, "S1")
        self.assertEqual(list((root / "data").iterdir()), [])

    def test_f5_concurrent_begin_never_replaces_the_baseline(self):
        root = self.fresh()
        real, other = drill.live_snap, b"another begin's record"

        def fake(r):  # a record that appears between this begin's exists check and its write
            (root / LIVE).mkdir()
            (root / LIVE / "S1.begin.json").write_bytes(other)
            return real(r)
        with mock.patch.object(drill, "live_snap", fake), \
                self.assertRaisesRegex(drill.DrillRefused, r"^S1\.begin\.json exists: a drill of S1 already began$"):
            drill.live_begin(root, "S1")
        self.assertEqual((root / LIVE / "S1.begin.json").read_bytes(), other)
        self.assertEqual(os.listdir(root / LIVE), ["S1.begin.json"])

    def test_f5_begin_succeeds_when_its_temp_dir_cannot_be_removed(self):
        root, real = self.fresh(), os.link

        def held(src, dst):  # another process holding the temp file open makes the cleanup fail on Windows
            real(src, dst)
            if Path(dst).name == "S1.begin.json":
                self.addCleanup(open(src, "rb").close)
        with mock.patch.object(drill.os, "link", held):
            drill.live_begin(root, "S1")
        self.assertEqual(drill.read_json(root / LIVE / "S1.begin.json")[0]["slice_id"], "S1")

    def test_f6_terminal_deps_stand_in_only_for_an_absent_claim_result(self):
        def gone(t):
            (t.root / RESULT).unlink()
            _dep_state(t, "S1", "done")

        def refused(t):
            t.put(RESULT, {**RES, "state": "refused"})
            _dep_state(t, "S1", "done")
        with mock.patch.dict(CASES, {"DT01": ("S1", "PASS", None, gone, {})}):
            self.assertEqual(self.run_case("DT01")["rows"]["S1"], ["DT01"])
        with mock.patch.dict(CASES, {"DT18": ("S1", "NOT_YET", None, refused, {})}):
            self.run_case("DT18")

    def test_live_clean_run_writes_receipt_phase_exit_accepts(self):
        self.run_case("DT01")
        got = json.loads((self.root / RECEIPT).read_text(encoding="utf-8"))
        self.assertEqual(set(got), {"kind", "root", "slice_id", "lost", "doubled", "rows", "before", "after",
                                    "receipt_id", "flipped_at"})
        self.assertEqual((got["lost"], got["doubled"], got["receipt_id"]), (0, 0, drill.receipt_id("S1")))
        self.assertEqual(phase_exit.drill(self.root / RECEIPT, self.root)[0], "PASS")

    # -- N6DRILLPACK1 ----------------------------------------------------------------------------------------------
    def test_conveyor_state_files_have_their_own_cap(self):
        self.assertEqual((drill.CAP, drill.CONVEYOR_CAP), (1 << 20, 64 << 20))
        for rel in ("build/conveyor/backlog.json", LANES):
            with self.subTest(rel=rel):
                path = self.fresh() / rel
                path.write_bytes(path.read_bytes() + b" " * drill.CAP)  # valid JSON just over the 1 MiB of the others
                size = path.stat().st_size
                with mock.patch.object(drill, "CONVEYOR_CAP", size - 1):
                    self.assert_begin_refused("S1", r"^backlog.json or lanes.json missing or unreadable$")
                with mock.patch.object(drill, "CONVEYOR_CAP", size):
                    drill.live_begin(self.root, "S1")
                os.truncate(path, drill.CONVEYOR_CAP + 1)  # sparse: the shipped number, no 64 MiB write
                self.assertEqual(drill.read_json(path), (None, "unreadable"))

    def test_every_other_record_keeps_the_1_mib_cap(self):
        self.fresh()
        self.put(LANES, "{}" + " " * drill.CAP)
        self.assertEqual(drill.read_json(self.root / LANES), ({}, None))
        for rel in (DEPS, CLAIM, "build/n6/lanes.json", "build/conveyor/deps.json"):
            with self.subTest(rel=rel):
                self.put(rel, "{}" + " " * drill.CAP)
                self.assertEqual(drill.read_json(self.root / rel), (None, "unreadable"))

    def test_begin_record_over_the_cap_is_refused_before_publishing(self):
        path = self.fresh() / LIVE / "S1.begin.json"
        size = len(json.dumps(drill.live_begin(self.root, "S1")))
        self.assertEqual(path.stat().st_size, size)
        shutil.rmtree(self.root / LIVE)
        with mock.patch.object(drill, "CAP", size - 1):
            self.assert_begin_refused("S1", rf"^the begin record is {size} bytes, over the {size - 1} that --end reads")
        with mock.patch.object(drill, "CAP", size):
            drill.live_begin(self.root, "S1")
            self.assertEqual(drill.read_json(path)[1], None)
        shutil.rmtree(self.root / LIVE)
        self.edit(LANES, lambda v: {**v, **{f"OLD{i:05}": {"id": f"{i:08x}", "status": "PASS", "finished": True}
                                            for i in range(20_000)}})
        self.assert_begin_refused("S1", r"^the begin record is \d{7} bytes, over the 1048576 that --end reads")

    def test_pass_then_fail_leaves_no_pass_receipt(self):
        self.passed("FAIL")
        self.assertEqual(drill.live_end(self.root, "S1")["verdict"], "FAIL")
        got = (self.root / RECEIPT).read_bytes()
        self.assertEqual((json.loads(got)["kind"], json.loads(got)["doubled"]), ("live_failed", 1))
        self.assertEqual(got, (self.root / LIVE / "S1.failed.json").read_bytes())
        self.assertNotEqual(phase_exit.drill(self.root / RECEIPT, self.root)[0], "PASS")

    # -- N6DRILLPACK1FIX2: retire, judge, publish ------------------------------------------------------------------
    NEXT_END = {"PASS": {}, "FAIL": {"id": "deadbeef"}, "NOT_YET": {"finished": False}}

    def passed(self, then):
        """An older PASS receipt (its bytes), an open drill and a lane that makes its end judge `then`."""
        self.run_case("DT01")
        (self.root / LIVE / "S1.judged.json").unlink(missing_ok=True)  # a new drill, short: only its begin record counts
        (self.root / LIVE / "S1.begin.json").write_bytes(self.begun)
        self.edit(LANES, _lane(**self.NEXT_END[then]))
        return (self.root / RECEIPT).read_bytes()

    def exit_reads(self):
        return phase_exit.drill(self.root / RECEIPT, self.root)[0]

    def end_main(self):
        """(exit code, stdout, stderr) of the command line; a traceback would fail the test."""
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            code = drill.main(["--live", "--slice", "S1", "--end"], root=self.root)
        return code, out.getvalue(), err.getvalue()

    def refuse_os(self, name, hit, error):
        """os.<name> raises error for the calls that hit(*paths) picks; the bounded retry does not really sleep."""
        real = getattr(os, name)

        def fake(*paths, **kw):
            if hit(*map(Path, paths)):
                raise error
            return real(*paths, **kw)
        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch.object(drill.os, name, fake))
        stack.enter_context(mock.patch.object(drill.time, "sleep"))
        return stack

    def no_writes_to(self, *names):
        """The final rename of lr._put into these names fails, as in a full or read-only folder."""
        return self.refuse_os("replace", lambda src, dst: dst.name in names and src.suffix == ".tmp",
                              OSError(28, "No space left on device"))

    @unittest.skipUnless(os.name == "nt", "needs the Windows sharing violation of an open file; POSIX renames it anyway")
    def test_receipt_held_open_refuses_before_judging(self):
        for then in self.NEXT_END:
            with self.subTest(then=then):
                old = self.passed(then)
                names = sorted(os.listdir(self.root / LIVE))
                with open(self.root / RECEIPT, "rb"), mock.patch.object(drill.time, "sleep") as sleep:
                    code, out, err = self.end_main()
                self.assertEqual((code, out), (2, ""))
                self.assertRegex(err, r"^REFUSED: the older receipt .* cannot be moved aside, nothing was judged: ")
                self.assertEqual(sleep.call_count, 19)
                self.assertEqual((self.root / RECEIPT).read_bytes(), old)
                self.assertEqual(sorted(os.listdir(self.root / LIVE)), names)
                self.assertFalse((self.root / LOCK).exists())

    def test_receipt_released_during_the_retry_is_judged(self):
        self.passed("FAIL")
        held = open(self.root / RECEIPT, "rb")
        self.addCleanup(held.close)
        with mock.patch.object(drill.time, "sleep", lambda _: held.close()):
            self.assertEqual(self.end_main()[0], 1)
        self.assertEqual(json.loads((self.root / RECEIPT).read_bytes())["kind"], "live_failed")

    def test_only_a_missing_receipt_counts_as_none(self):
        old = self.passed("FAIL")
        with self.refuse_os("lstat", lambda p: p == self.root / RECEIPT, PermissionError(13, "denied")):
            code, out, err = self.end_main()
        self.assertEqual((code, out), (2, ""))
        self.assertIn("nothing was judged", err)
        with self.refuse_os("replace", lambda src, dst: src == self.root / RECEIPT, FileNotFoundError(2, "no folder")):
            self.assertEqual(self.end_main()[0], 2)
        self.assertEqual((self.root / RECEIPT).read_bytes(), old)

    def test_pass_whose_receipt_cannot_be_written_is_no_pass(self):
        old = self.passed("PASS")
        with self.no_writes_to("fallback_drill.json"):
            code, out, err = self.end_main()
        self.assertEqual((code, out), (2, ""))
        self.assertRegex(err, r"^REFUSED: judged PASS, but .*S1\.superseded\.json\): .*No space left")
        self.assertNotEqual(self.exit_reads(), "PASS")
        self.assertEqual((self.root / LIVE / "S1.superseded.json").read_bytes(), old)
        code, _, err = self.end_main()
        self.assertEqual(code, 2)
        self.assertIn("S1: already judged PASS", err)
        self.assertNotEqual(self.exit_reads(), "PASS")

    def test_fail_whose_writes_fail_never_leaves_the_pass(self):
        for names in (["fallback_drill.json"], ["S1.failed.json"], ["fallback_drill.json", "S1.failed.json"]):
            with self.subTest(names=names):
                self.passed("FAIL")
                with self.no_writes_to(*names):
                    code, out, err = self.end_main()
                self.assertEqual((code, json.loads(out)["verdict"]), (1, "FAIL"))
                for path in (self.root / RECEIPT, self.root / LIVE / "S1.failed.json"):
                    self.assertEqual(path.exists(), path.name not in names)
                    self.assertEqual(f"judged FAIL, but {path} could not be written" in err, path.name in names)
                self.assertNotEqual(self.exit_reads(), "PASS")
                # a later end judges nothing, so it cannot bring the PASS back
                self.edit(LANES, _lane(**self.NEXT_END["NOT_YET"]))
                code, _, err = self.end_main()
                self.assertEqual(code, 2)
                self.assertIn("S1: already judged FAIL", err)
                self.assertNotEqual(self.exit_reads(), "PASS")

    def test_not_yet_whose_put_back_fails_names_the_file(self):
        old = self.passed("NOT_YET")
        kept = self.root / LIVE / "S1.superseded.json"
        with self.refuse_os("replace", lambda src, dst: src == kept, PermissionError(13, "denied")):
            code, out, err = self.end_main()
        self.assertEqual((code, json.loads(out)["verdict"]), (1, "NOT_YET"))
        self.assertRegex(err, r"^there is no receipt now: .*S1\.superseded\.json could not be put back as .* before the next --end")
        self.assertEqual((kept.read_bytes(), self.exit_reads()), (old, "NOT_YET"))
        self.assertTrue((self.root / LIVE / "S1.not_yet.json").is_file())

    def test_not_yet_whose_record_cannot_be_written_still_puts_the_receipt_back(self):
        old = self.passed("NOT_YET")
        with self.no_writes_to("S1.not_yet.json"):
            code, _, err = self.end_main()
        self.assertEqual(code, 1)
        self.assertRegex(err, r"^judged NOT_YET, but .*S1\.not_yet\.json could not be written: ")
        self.assertEqual((self.root / RECEIPT).read_bytes(), old)

    def test_a_closed_stderr_costs_no_write(self):
        closed = mock.Mock(write=mock.Mock(side_effect=OSError(22, "Invalid argument")),
                           fileno=mock.Mock(side_effect=OSError(9, "Bad file descriptor")))
        for then, blocked in (("FAIL", lambda src, dst: dst == self.root / RECEIPT and src.suffix == ".tmp"),
                              ("NOT_YET", lambda src, dst: src.name == "S1.superseded.json")):
            with self.subTest(then=then):
                self.passed(then)
                with self.refuse_os("replace", blocked, PermissionError(13, "denied")), \
                        contextlib.redirect_stderr(closed):
                    self.assertEqual(drill.live_end(self.root, "S1")["verdict"], then)
                closed.write.assert_called()
                self.assertTrue((self.root / LIVE / f"S1.{'failed' if then == 'FAIL' else 'not_yet'}.json").is_file())
                self.assertNotEqual(self.exit_reads(), "PASS")

    def test_put_back_checks_drill_live_again(self):
        self.passed("NOT_YET")
        (self.root / "data").mkdir()
        (self.root / "data" / "S1.superseded.json").write_text("foreign", encoding="utf-8")
        real, link = drill.table.overall, self.root / LIVE

        def swapped(states):
            link.rename(link.with_name("drill_live.old"))
            self.junction(self.root / "data", link)
            return real(states)
        with mock.patch.object(drill.table, "overall", swapped):
            code, _, err = self.end_main()
        self.assertEqual((code, (self.root / RECEIPT).exists()), (1, False))
        self.assertEqual(err.count("drill_live leaves the checkout"), 3)  # the receipt, the begin record, not_yet.json
        self.assertEqual(os.listdir(self.root / "data"), ["S1.superseded.json"])

    def test_a_crash_between_any_two_steps_never_leaves_a_pass_beside_a_fail(self):
        class Crash(Exception):
            pass

        def crash(*_a, **_kw):
            raise Crash
        real = drill._publish

        def crash_at(at):
            return lambda root, sid, path, *a, **kw: (crash() if path.name == at else real(root, sid, path, *a, **kw))
        for step, target, name, fake in (("retired", drill.table, "overall", crash), ("judged", drill, "_publish", crash),
                                         ("judged record written", drill, "_publish", crash_at("fallback_drill.json")),
                                         ("receipt written", drill, "_publish", crash_at("S1.failed.json"))):
            with self.subTest(after=step):
                old = self.passed("FAIL")
                with mock.patch.object(target, name, fake), self.assertRaises(Crash):
                    drill.live_end(self.root, "S1")
                self.assertNotEqual(self.exit_reads(), "PASS")
                self.assertEqual((self.root / LIVE / "S1.superseded.json").read_bytes(), old)
                self.assertFalse((self.root / LOCK).exists())
                self.edit(LANES, _lane(**self.NEXT_END["NOT_YET"]))
                self.assertEqual(self.end_main()[0], 2)
                self.assertNotEqual(self.exit_reads(), "PASS")

    def test_begin_write_error_is_a_message(self):
        self.fresh()
        with self.refuse_os("link", lambda src, dst: dst.name == "S1.begin.json", PermissionError(13, "denied")), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(drill.main(["--live", "--slice", "S1", "--begin"], root=self.root), 2)
        self.assertRegex(err.getvalue(), r"^REFUSED: .*denied")

    def test_pass_then_not_yet_keeps_the_receipt(self):
        old = self.passed("NOT_YET")
        self.assertEqual(drill.live_end(self.root, "S1")["verdict"], "NOT_YET")
        self.assertEqual((self.root / RECEIPT).read_bytes(), old)
        self.assertEqual(phase_exit.drill(self.root / RECEIPT, self.root)[0], "PASS")

    def test_begin_publish_passes_any_other_link_error_on(self):
        self.fresh()
        real = os.link

        def denied(src, dst):
            if Path(dst).name == "S1.begin.json":
                raise PermissionError("denied")
            real(src, dst)
        with mock.patch.object(drill.os, "link", denied), \
                self.assertRaises(PermissionError):
            drill.live_begin(self.root, "S1")
        self.assertFalse((self.root / LIVE / "S1.begin.json").exists())

    def test_two_starts_before_begin_and_none_after_are_not_doubled(self):
        def again(t):
            t.put(STARTED + marker("S1", AT - 3600), "S1")
        with mock.patch.dict(CASES, {"DT01": ("S1", "PASS", again, None, {})}):
            self.assertEqual(self.run_case("DT01")["rows"]["S1"], ["DT01"])

    def second_lanes_read(self, change, nth=1):
        """drill.read_json with the nth read of lanes.json changed, as a conveyor pass between two reads does."""
        real, seen = drill.read_json, []

        def fake(path):
            v, err = real(path)
            if Path(path).name == "lanes.json":
                seen.append(path)
                if len(seen) == nth + 1:
                    v = change(v)
            return v, err
        return mock.patch.object(drill, "read_json", fake)

    def test_a_poll_between_the_two_lanes_reads_is_no_difference(self):
        root = self.fresh()
        with self.second_lanes_read(_lane(updated_at="2026-12-22T10:00:01", state="blocked")):
            self.assertFalse(drill.live_snap(root)[0]["lanes_differ"])
        for change in (_lane(id="deadbeef"), _lane(finished=True), _lane(status="PASS")):
            with self.second_lanes_read(change):
                self.assertTrue(drill.live_snap(root)[0]["lanes_differ"])

    def test_either_lanes_read_of_a_foreign_shape_is_unreadable(self):
        root = self.fresh()
        for nth in (0, 1):
            for change in (lambda v: [], lambda v: {**v, "S1": "x"}, lambda v: {**v, "S1": {"id": 7}}):
                with self.subTest(nth=nth), self.second_lanes_read(change, nth):
                    self.assertEqual(drill.live_snap(root)[0]["unreadable"], ["lanes.json"])

    def test_begin_refuses_slices_the_end_could_never_count(self):
        ended = r"S2 \((pending|started), its lane had already finished\)$"
        odd = r"S2 \((pending|started), its lane's finished is neither true nor false\)$"
        for state, held, lane, why in (
                ("pending", True, None, r"S2 \(pending and held\)$"),
                ("pending", False, None, None),
                ("pending", False, {"finished": True, "status": "FAIL"}, ended),
                ("pending", False, {"finished": True, "window_stopped": AT}, ended),
                ("pending", False, {"finished": True, "status": "PASS"}, ended),
                ("started", False, {"finished": True, "status": "FAIL"}, ended),
                ("started", False, {"finished": True, "window_stopped": AT}, ended),
                ("started", False, {"finished": True, "status": "PASS"}, ended),
                ("pending", False, {"finished": "true", "status": "PASS"}, odd),
                ("started", False, {"finished": "true", "status": "PASS"}, odd),
                ("started", False, {"state": "working"}, None)):
            with self.subTest(state=state, held=held, lane=lane):
                self.fresh()
                _s2_running(self)
                _dep_state(self, "S2", state)
                self.edit("build/conveyor/backlog.json", lambda v: {"slices": [
                    dict(s, held=held) if s["id"] == "S2" else s for s in v["slices"]]})
                self.edit(LANES, lambda v: {**{k: x for k, x in v.items() if k != "S2"},
                                            **({"S2": {"id": "aaaa0001", **lane}} if lane else {})})
                if why:
                    self.assert_begin_refused("S1", "^release or settle these N6 slices first, .*: " + why)
                else:
                    drill.live_begin(self.root, "S1")

    def test_a_pending_slice_is_judged_by_the_lane_the_conveyor_gave_it(self):
        for lane, verdict, rid, lost in (
                ({"finished": True, "status": "PASS"}, "PASS", "DT01", 0),
                ({"finished": True, "status": "FAIL"}, "FAIL", "DT02", 1),
                ({"id": None, "finished": True, "status": "PASS"}, "NOT_YET", "DT21", None),
                ({"finished": True, "window_stopped": AT}, "NOT_YET", "DT04", None),
                ({"finished": False, "state": "working"}, "NOT_YET", "DT04", None)):
            def ran(t, lane=lane):
                t.edit(LANES, lambda v: {**v, "S2": {"id": "aaaa0001", **lane}})
                t.put(STARTED + marker("S2", LATER), "S2")
            with self.subTest(lane=lane), mock.patch.dict(CASES, {rid: ("S2", verdict, _add_s2, ran, {})}):
                res = self.run_case(rid)
                self.assertEqual((res["lost"], "DT04" in res["rows"]["S2"]), (lost, rid == "DT04"))

    def test_begin_refuses_a_contradiction_that_is_already_there(self):
        self.fresh()
        self.edit(LANES, lambda v: {**v, "S0": {"id": None, "status": "FAIL", "finished": True}})
        self.assert_begin_refused("S1", r"^not a drillable N6 state: switch N6, rows \['DT11'\]$")

    def test_a_second_begin_after_the_flip_says_it_already_began(self):
        self.fresh()
        drill.live_begin(self.root, "S1")
        (self.root / ON).unlink()
        with self.assertRaisesRegex(drill.DrillRefused, "^S1.begin.json exists: a drill of S1 already began$"):
            drill.live_begin(self.root, "S1")

    def test_begin_refuses_under_pause(self):
        self.fresh()
        self.put("build/conveyor/PAUSE", "")
        self.assert_begin_refused("S1", r"^build/conveyor/PAUSE is there: ")

    def test_a_pause_is_not_the_flip(self):
        def unflipped(t):
            t.edit(LANES, _lane(status="PASS", finished=True))
            t.put("build/conveyor/PAUSE", "")
            t.put(ON, OPENED)
        with mock.patch.dict(CASES, {"DT01": ("S1", "NOT_YET", None, unflipped, {})}):
            self.assertIn("DT16", self.run_case("DT01")["rows"]["S1"])


MANAGER = {"epoch": 3603, "owner": "conveyor", "slice_id": "manager", "expires": drill.T0 + 900, "applied": []}


def _w(rel, obj):
    return lambda t: t.put(rel, obj)


def _rm(rel):
    def change(t):
        p = t.root / rel
        shutil.rmtree(p) if p.is_dir() else p.unlink()
    return change


def _bad(rel):
    return lambda t: (t.root / rel).write_bytes(b"{")


def _s9_dep(t):
    t.edit(DEPS, lambda v: {**v, "backlog": [*v["backlog"], {"id": "S9", "state": "pending", **DEP}]})


def _s9_lane(t):
    t.edit(LANES, lambda v: {**v, "S9": {"id": "bbbb0009", "status": None, "finished": False}})


def _markers_gone(t):
    for p in (t.root / STARTED).iterdir():
        p.unlink()


def _marker_dir(t):
    (t.root / STARTED / marker("S1", LATER)).mkdir()


def _bare_deps(t):  # valid JSON, but not the entries the store writes
    t.edit(DEPS, lambda v: {**v, "backlog": [{"id": e["id"], "state": e["state"]} for e in v["backlog"]]})


def _all(*changes):
    return lambda t: [c(t) for c in changes]


BACKLOG, LEASE, SIGNOFF = "build/conveyor/backlog.json", "build/n6/lease.json", "build/n6/signoff/drill.json"
S9_HELD, S9_RES = {**HELD, "slice_id": "S9"}, {**RES, "slice_id": "S9"}
OK, S9_OPEN = {"S0": ["DT13"], "S1": ["DT01"]}, {"S0": ["DT13"], "S1": ["DT01"], "S9": ["DT21"]}
UNREAD = {"S0": ["DT12", "DT13"], "S1": ["DT01", "DT12"]}
DT09 = {"S0": ["DT09", "DT13"], "S1": ["DT01", "DT09"]}
NO_DEPS, NO_RES = {"S0": ["DT12"], "S1": ["DT12"]}, {"S0": ["DT12", "DT13"], "S1": ["DT01", "DT12", "DT18"]}
# fact, cell: (change after a good end state, verdict, rows). The flip is done, S1's lane finished PASS.
END_CELLS = {
    ("switch", "absent"): (lambda t: None, "PASS", OK),
    ("switch", "signoff gone"): (_all(_w(ON, OPENED), _rm(SIGNOFF)), "NOT_YET",
                               {"S0": ["DT13", "DT16"], "S1": ["DT01", "DT16"]}),
    ("switch", "invalid"): (_bad(ON), "NOT_YET", {"S0": ["DT12", "DT13", "DT16"], "S1": ["DT01", "DT12", "DT16"]}),
    ("switch", "still on"): (_w(ON, OPENED), "NOT_YET", {"S0": ["DT13", "DT16"], "S1": ["DT01", "DT16"]}),
    ("deps", "absent"): (_rm(DEPS), "NOT_YET", NO_DEPS),
    ("deps", "invalid"): (_bad(DEPS), "NOT_YET", NO_DEPS),
    ("deps", "wrong shape"): (_w(DEPS, []), "NOT_YET", NO_DEPS),
    ("deps", "wrong entries"): (_bare_deps, "NOT_YET", NO_DEPS),
    ("deps", "drilled slice gone"): (
        lambda t: t.edit(DEPS, lambda v: {**v, "backlog": [e for e in v["backlog"] if e["id"] != "S1"]}),
        "NOT_YET", {"S0": ["DT13"], "S1": ["DT21"]}),
    ("deps", "outside slice"): (_s9_dep, "NOT_YET", S9_OPEN),
    ("lanes", "absent"): (_rm(LANES), "NOT_YET", {"S0": ["DT12", "DT13"], "S1": ["DT05", "DT12"]}),
    ("lanes", "invalid"): (_bad(LANES), "NOT_YET", {"S0": ["DT12", "DT13"], "S1": ["DT05", "DT12"]}),
    ("lanes", "wrong shape"): (_w(LANES, []), "NOT_YET", {"S0": ["DT12", "DT13"], "S1": ["DT05", "DT12"]}),
    ("lanes", "outside slice"): (_s9_lane, "NOT_YET", {**OK, "S9": ["DT09", "DT15"]}),
    ("backlog", "absent"): (_rm(BACKLOG), "NOT_YET", UNREAD),
    ("backlog", "invalid"): (_bad(BACKLOG), "NOT_YET", UNREAD),
    ("backlog", "wrong shape"): (_w(BACKLOG, []), "NOT_YET", UNREAD),
    ("backlog", "no rows"): (_w(BACKLOG, {"slices": []}), "NOT_YET", UNREAD),
    ("backlog", "wrong rows"): (_w(BACKLOG, {"slices": [42]}), "NOT_YET", UNREAD),
    ("claim", "absent"): (_rm(CLAIM), "PASS", OK),
    ("claim", "invalid"): (_bad(CLAIM), "NOT_YET", UNREAD),
    ("claim", "wrong shape"): (_w(CLAIM, []), "NOT_YET", UNREAD),
    ("claim", "outside slice"): (_w(CLAIM, S9_HELD), "NOT_YET", S9_OPEN),
    ("lease", "absent"): (_rm(LEASE), "NOT_YET", UNREAD),
    ("lease", "invalid"): (_bad(LEASE), "NOT_YET", UNREAD),
    ("lease", "wrong shape"): (_w(LEASE, []), "NOT_YET", UNREAD),
    ("lease", "wrong field"): (_w(LEASE, {**HELD, "applied": False}), "NOT_YET", UNREAD),
    ("lease", "outside slice"): (_w(LEASE, S9_HELD), "NOT_YET", S9_OPEN),
    ("lease", "conveyor's manager"): (_w(LEASE, MANAGER), "PASS", OK),
    ("lease", "another owner's manager"): (_w(LEASE, {**MANAGER, "owner": "n6"}), "NOT_YET", {**OK, "manager": ["DT21"]}),
    ("claim and lease", "outside slice, two epochs"): (
        _all(_w(CLAIM, S9_HELD), _w(LEASE, {**S9_HELD, "epoch": 2})), "FAIL", {**OK, "S9": ["DT06"]}),
    ("claim_result", "absent"): (_rm(RESULT), "NOT_YET", {"S0": ["DT13"], "S1": ["DT01", "DT18"]}),
    ("claim_result", "absent, slice settled"): (
        _all(_rm(RESULT), _rm(CLAIM), lambda t: _dep_state(t, "S1", "done")), "PASS", OK),
    ("claim_result", "invalid"): (_bad(RESULT), "NOT_YET", NO_RES),
    ("claim_result", "wrong shape"): (_w(RESULT, []), "NOT_YET", NO_RES),
    ("claim_result", "unknown state"): (_w(RESULT, {**RES, "state": "blocked"}), "NOT_YET", NO_RES),
    ("claim_result", "outside slice"): (_w(RESULT, S9_RES), "NOT_YET", {"S0": ["DT13"], "S1": ["DT01", "DT18"], "S9": ["DT21"]}),
    ("started markers", "absent"): (_rm(STARTED), "NOT_YET",
                                    {"S0": ["DT09", "DT13", "DT20"], "S1": ["DT01", "DT09", "DT20"]}),
    ("started markers", "begin marker gone"): (_markers_gone, "NOT_YET", DT09),
    ("started markers", "not a file"): (_marker_dir, "NOT_YET", UNREAD),
    ("started markers", "malformed name"): (_w(STARTED + "S1.md", "S1"), "NOT_YET", DT09),
    ("started markers", "outside slice"): (_w(STARTED + marker("S9", LATER), "S9"), "NOT_YET", DT09),
}
STATE = "not a drillable N6 state: "
FILES = "backlog.json or lanes.json missing or unreadable"
# fact, cell: (change before begin, the whole refusal). None: begin accepts.
BEGIN_CELLS = {
    ("switch", "absent"): (_rm(ON), STATE + "switch conveyor, rows []"),
    ("switch", "signoff gone"): (_rm(SIGNOFF), STATE + "switch unknown, rows []"),
    ("switch", "invalid"): (_bad(ON), STATE + "switch unknown, rows ['DT12']"),
    ("deps", "absent"): (_rm(DEPS), STATE + "switch N6, rows ['DT12', 'DT14', 'DT17']"),
    ("deps", "invalid"): (_bad(DEPS), STATE + "switch N6, rows ['DT12', 'DT14', 'DT17']"),
    ("deps", "wrong shape"): (_w(DEPS, []), STATE + "switch N6, rows ['DT12', 'DT14', 'DT17']"),
    ("deps", "wrong entries"): (_bare_deps, STATE + "switch N6, rows ['DT12', 'DT14', 'DT17']"),
    ("deps", "empty"): (_w(DEPS, {"version": 1, "backlog": []}), STATE + "switch N6, rows ['DT14', 'DT17']"),
    ("lanes", "absent"): (_rm(LANES), FILES),
    ("lanes", "invalid"): (_bad(LANES), FILES),
    ("lanes", "wrong shape"): (_w(LANES, []), FILES),
    ("backlog", "absent"): (_rm(BACKLOG), FILES),
    ("backlog", "invalid"): (_bad(BACKLOG), FILES),
    ("backlog", "wrong shape"): (_w(BACKLOG, []), FILES),
    ("backlog", "a wrong row"): (lambda t: t.edit(BACKLOG, lambda v: {**v, "slices": [*v["slices"], 42]}),
                                 STATE + "switch N6, rows ['DT12']"),
    ("claim", "absent"): (_rm(CLAIM), STATE + "switch N6, rows ['DT17']"),
    ("claim", "invalid"): (_bad(CLAIM), STATE + "switch N6, rows ['DT12', 'DT17']"),
    ("claim", "wrong shape"): (_w(CLAIM, []), STATE + "switch N6, rows ['DT12', 'DT17']"),
    ("claim", "outside slice"): (_w(CLAIM, S9_HELD), STATE + "switch N6, rows ['DT17']"),
    ("lease", "absent"): (_rm(LEASE), STATE + "switch N6, rows ['DT12']"),
    ("lease", "invalid"): (_bad(LEASE), STATE + "switch N6, rows ['DT12']"),
    ("lease", "wrong shape"): (_w(LEASE, []), STATE + "switch N6, rows ['DT12']"),
    ("lease", "wrong field"): (_w(LEASE, {**HELD, "applied": False}), STATE + "switch N6, rows ['DT12']"),
    ("lease", "outside slice"): (_w(LEASE, S9_HELD), "release or settle these N6 slices first, the end could "
                               "never count them: S9 (held, but not in deps.json)"),
    ("lease", "conveyor's manager"): (_w(LEASE, MANAGER), None),
    ("lease", "another epoch"): (_w(LEASE, {**HELD, "epoch": 2}), STATE + "switch N6, rows ['DT06']"),
    ("claim_result", "absent"): (_rm(RESULT), STATE + "switch N6, rows ['DT17']"),
    ("claim_result", "invalid"): (_bad(RESULT), STATE + "switch N6, rows ['DT12', 'DT17']"),
    ("claim_result", "wrong shape"): (_w(RESULT, []), STATE + "switch N6, rows ['DT12', 'DT17']"),
    ("claim_result", "unknown state"): (_w(RESULT, {**RES, "state": "blocked"}),
                                        STATE + "switch N6, rows ['DT12', 'DT17']"),
    ("claim_result", "empty state"): (_w(RESULT, {**RES, "state": ""}), STATE + "switch N6, rows ['DT10', 'DT17']"),
    ("claim_result", "outside slice"): (_w(RESULT, S9_RES), STATE + "switch N6, rows ['DT17']"),
    ("started markers", "absent"): (_rm(STARTED), STATE + "switch N6, rows ['DT20']"),
    ("started markers", "malformed name"): (_w(STARTED + "S1.md", "S1"), STATE + "switch N6, rows ['DT09']"),
    ("started markers", "not a file"): (_marker_dir, STATE + "switch N6, rows ['DT12']"),
}


class DrillFactTests(unittest.TestCase):
    """N6DRILLPACK1FIX: only a proven fact counts. One case per cell of the fact table in dev/n6/DRILL_TABLE.md."""
    put, edit, fresh = DrillTableEngineTests.put, DrillTableEngineTests.edit, DrillTableEngineTests.fresh
    patch_read, assert_begin_refused = DrillTableEngineTests.patch_read, DrillTableEngineTests.assert_begin_refused
    NOW = "2026-12-22T10:00:00Z"

    def setUp(self):
        _off_starts(self)

    def flipped(self, begin=None):
        """A drill begun on S1, the flip done, S1's lane finished PASS: the next end gives PASS."""
        root = self.fresh()
        if begin:
            begin(self)
        drill.live_begin(root, "S1")
        (root / ON).unlink()
        drill.live_flipped(root, "S1")
        self.edit(LANES, _lane(status="PASS", finished=True))
        return root

    def ready(self, call):
        """A checkout on which this live call (begin, flipped, end) succeeds."""
        if call == "end":
            return self.flipped()
        root = self.fresh()
        if call == "flipped":
            drill.live_begin(root, "S1")
            (root / ON).unlink()
        return root

    def ended(self, change=None, begin=None):
        root = self.flipped(begin)
        if change:
            change(self)
        res = drill.live_end(root, "S1")
        self.assertEqual((root / RECEIPT).is_file(), res["verdict"] == "PASS")
        return res

    def test_every_fact_at_end(self):
        for (fact, cell), (change, verdict, rows) in END_CELLS.items():
            with self.subTest(fact=fact, cell=cell):
                res = self.ended(change)
                self.assertEqual((res["verdict"], res["rows"]), (verdict, rows))

    def test_every_fact_at_begin(self):
        for (fact, cell), (change, why) in BEGIN_CELLS.items():
            with self.subTest(fact=fact, cell=cell):
                self.fresh()
                change(self)
                if why is None:
                    self.assertEqual(drill.live_begin(self.root, "S1")["slice_id"], "S1")
                    continue
                with self.assertRaises(drill.DrillRefused) as got:
                    drill.live_begin(self.root, "S1")
                self.assertEqual(str(got.exception), why)
                self.assertFalse((self.root / LIVE).exists())

    def test_every_fact_of_the_begin_record(self):
        def broken(**kw):
            def change(t):
                t.edit(LIVE + "/S1.begin.json", lambda v: {**v, **kw})
            return change
        for cell, change in (("absent", _rm(LIVE + "/S1.begin.json")), ("invalid", _bad(LIVE + "/S1.begin.json")),
                             ("another slice", broken(slice_id="S9"))):
            with self.subTest(cell=cell):
                root = self.flipped()
                change(self)
                with self.assertRaisesRegex(drill.DrillRefused, r"^no usable begin record for S1 \("):
                    drill.live_end(root, "S1")
                self.assertFalse((root / RECEIPT).exists())
        for before in (None, [], {}, {"deps": {}}):
            with self.subTest(before=before):
                res = self.ended(broken(before=before))
                self.assertEqual((res["verdict"], res["rows"]), ("NOT_YET", {"S1": ["DT21"]}))

    def test_f1_a_pending_slice_needs_the_conveyor_start_path(self):
        mod = importlib.import_module("scripts.conveyor")
        none = (r"^release or settle these N6 slices first, the end could never count them: S2 \(pending, and "
                r"scripts/conveyor\.py has no N6_OFF_STARTS = True: nothing starts it after the flip\)$")
        for value in (False, 1, "True", None):
            with self.subTest(value=value), mock.patch.object(mod, "N6_OFF_STARTS", value):
                self.fresh()
                _add_s2(self)
                self.assert_begin_refused("S1", none)
        self.fresh()
        _add_s2(self)
        self.addCleanup(setattr, mod, "N6_OFF_STARTS", True)  # setUp's patch removes it again
        del mod.N6_OFF_STARTS
        self.assert_begin_refused("S1", none)
        self.fresh()
        _s2_running(self)  # every baseline slice is started: nothing is left to start
        self.assertIn("S2", drill.live_begin(self.root, "S1")["before"]["deps"])

    def test_f1_a_pending_slice_is_accepted_with_the_start_path(self):
        self.fresh()
        _add_s2(self)
        self.assertEqual(drill.live_begin(self.root, "S1")["before"]["deps"]["S2"], "pending")

    def test_f3_one_run_at_a_time_over_snapshot_judge_and_publish(self):
        runs = {"begin": drill.live_begin, "flipped": drill.live_flipped, "end": drill.live_end}
        for first in runs:
            for second in runs:
                for at in ("live_snap", "_publish"):
                    with self.subTest(first=first, second=second, at=at):
                        root = self.ready(first)
                        real, hits = getattr(drill, at), []

                        def other(*a, **kw):
                            hits.append(1)
                            with self.assertRaisesRegex(drill.DrillRefused, rf"fallback_drill\.lock exists: a drill run "
                                                        rf"holds it \(pid {os.getpid()}, since '{self.NOW}'\)"):
                                runs[second](root, "S1")
                            return real(*a, **kw)
                        with mock.patch.object(drill, at, other), mock.patch.object(drill, "_utc", lambda: self.NOW):
                            runs[first](root, "S1")
                        self.assertTrue(hits)
                        self.assertFalse((root / LOCK).exists())

    def test_f3_a_refused_run_leaves_no_lock(self):
        root = self.fresh()
        (root / ON).unlink()
        self.assert_begin_refused("S1", STATE)
        self.assertFalse((root / LOCK).exists())
        with self.assertRaisesRegex(drill.DrillRefused, "^no usable begin record"):
            drill.live_end(root, "S1")
        self.assertFalse((root / LOCK).exists())

    def test_f3_a_stale_lock_is_named_and_never_removed(self):
        stale = json.dumps({"pid": 4242, "at": "2026-12-20T00:00:00Z", "token": "x"}).encode()
        for raw, who in ((stale, r"\(pid 4242, since '2026-12-20T00:00:00Z'\)"), (b"{", r"\(pid None, since None\)")):
            with self.subTest(raw=raw):
                root = self.flipped()
                (root / LOCK).write_bytes(raw)
                before = sorted(os.listdir(root / LIVE))
                for run in (drill.live_begin, drill.live_flipped, drill.live_end):
                    with self.assertRaisesRegex(drill.DrillRefused, who + "; delete it by hand only when that process is gone$"):
                        run(root, "S1")
                self.assertEqual((root / LOCK).read_bytes(), raw)
                self.assertEqual(sorted(os.listdir(root / LIVE)), before)
                self.assertFalse((root / RECEIPT).exists())

    def test_f3_a_lock_that_cannot_be_taken_refuses_the_run(self):
        for name, run in (("begin", drill.live_begin), ("flipped", drill.live_flipped), ("end", drill.live_end)):
            with self.subTest(run=name):
                root = self.ready(name)
                with mock.patch.object(drill, "_link_new", side_effect=PermissionError("denied")), \
                        mock.patch.object(drill, "live_snap", side_effect=AssertionError("judged without the lock")), \
                        self.assertRaisesRegex(drill.DrillRefused, r"^cannot take .*fallback_drill\.lock: denied$"):
                    run(root, "S1")
                self.assertFalse((root / RECEIPT).exists())

    def test_f3_a_run_removes_only_its_own_lock(self):
        root, real, foreign = self.flipped(), drill._publish, b'{"pid":4242,"at":"x","token":"y"}'

        def swapped(*a, **kw):  # an operator deleted the lock by hand and another run took it
            (root / LOCK).write_bytes(foreign)
            return real(*a, **kw)
        with mock.patch.object(drill, "_publish", swapped), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(drill.live_end(root, "S1")["verdict"], "PASS")
        self.assertEqual((root / LOCK).read_bytes(), foreign)

    def test_f3_a_lock_that_cannot_be_removed_is_named_and_the_verdict_stands(self):
        root, real, err = self.flipped(), os.unlink, io.StringIO()

        def denied(path, *a, **kw):
            if Path(path) == root / LOCK:
                raise PermissionError("denied")
            return real(path, *a, **kw)
        with mock.patch.object(drill.os, "unlink", denied), mock.patch.object(drill.time, "sleep"), \
                contextlib.redirect_stderr(err):
            self.assertEqual(drill.live_end(root, "S1")["verdict"], "PASS")
        self.assertIn(f"{root / LOCK} could not be removed: delete it by hand", err.getvalue())

    def test_f4_preflight_judges_the_records_the_baseline_is_built_from(self):
        root, real, reads = self.fresh(), drill.read_json, []

        def fake(path):  # the conveyor starts a T2 lane right after the first read of lanes.json
            v, err = real(path)
            reads.append(Path(path).name)
            if reads.count("lanes.json") > 1 and Path(path).name == "lanes.json":
                v = {**v, "S7": {"id": "bbbb0007", "status": None, "finished": False}}
            return v, err
        with mock.patch.object(drill, "read_json", fake):
            self.assert_begin_refused("S1", STATE + r"switch N6, rows \['DT19'\]$")
        self.assertEqual([reads.count(n) for n in ("backlog.json", "lanes.json", "deps.json")], [1, 2, 1])
        reads.clear()
        with mock.patch.object(drill, "read_json", side_effect=lambda p: (reads.append(Path(p).name), real(p))[1]):
            drill.live_begin(root, "S1")
        self.assertEqual([reads.count(n) for n in ("backlog.json", "lanes.json", "deps.json")], [1, 2, 1])

    def test_f7_a_finish_the_begin_record_holds_proves_nothing(self):
        def old(state):
            def begin(t):
                _s2_running(t)
                _dep_state(t, "S2", state)
                t.edit(LANES, lambda v: {**v, "S2": {"id": "aaaa0001", "status": "PASS", "finished": True}})
            return begin

        def rerun(t):
            t.edit(LANES, lambda v: {**v, "S2": {"id": "aaaa0002", "status": "PASS", "finished": True}})
        for state in ("pending", "started"):
            with self.subTest(state=state), mock.patch.object(drill, "_never_counted", return_value=[]):
                res = self.ended(begin=old(state))  # nothing happened to S2 in the window
                self.assertEqual((res["verdict"], res["rows"]["S2"]), ("NOT_YET", ["DT21"]))
                res = self.ended(rerun, begin=old(state))  # another lane id finished it in the window
                self.assertEqual((res["verdict"], res["rows"]["S2"]), ("NOT_YET", ["DT01", "DT09"]))

    def test_f8_a_slice_named_only_by_the_begin_records_gets_a_row(self):
        with mock.patch.object(drill, "_never_counted", return_value=[]):
            res = self.ended(_w(LEASE, MANAGER), begin=_w(LEASE, S9_HELD))
        self.assertEqual((res["verdict"], res["rows"]["S9"]), ("NOT_YET", ["DT21"]))

    def test_f8_the_real_manager_lease_is_no_slice(self):
        def conveyor_takes_it(t):
            (t.root / LEASE).unlink()
            self.assertEqual(n6_lease.Manager(t.root / LEASE, conveyor.LEASE_OWNER).take(900, drill.T0), 1)
        res = self.ended(conveyor_takes_it)
        self.assertEqual((res["verdict"], res["rows"]), ("PASS", OK))

    def test_f14_begin_refuses_a_torn_or_malformed_snapshot(self):
        self.fresh()
        self.addCleanup(self.patch_read("lanes.json").stop)
        self.assert_begin_refused("S1", r"switch N6, rows \['DT19'\]$")
        real = drill.live_snap
        with mock.patch.object(drill, "live_snap", lambda r: ({**real(r)[0], "claim": "x"}, *real(r)[1:])):
            self.assert_begin_refused("S1", r"rows \['DT21'\]$")


AUTO = "build/conveyor/autopilot.json"
_ROW = {"tier": "T1", "n6": True, "depends_on": []}


def _s9_runs(t):
    """A lane in flight that is not in the begin baseline, a slice the conveyor runs without N6."""
    t.edit(BACKLOG, lambda v: {"slices": [*v["slices"], {"id": "S9", **_ROW}]})
    t.edit(LANES, lambda v: {**v, "S9": {"id": "0000aaaa", "status": None, "finished": False}})


def _s2_twice(t):
    _add_s2(t)
    t.edit(BACKLOG, lambda v: {"slices": [*v["slices"], {"id": "S2"}, {"id": "S2", **_ROW, "tier": "T2"}]})


# a second row of S1, which N6 may run instead of the row judged here
CLASHES = {
    "twice, the first row invalid": lambda t: t.edit(BACKLOG, lambda v: {"slices": [
        {"id": "S1", "tier": "T1"}, {"id": "S1", **_ROW, "tier": "T2"}, *v["slices"][1:]]}),
    "in slices": _w(AUTO, {"slices": [{"id": "S1"}], "chain_slices": []}),
    "in chain_slices": _w(AUTO, {"slices": [], "chain_slices": [{"id": "S1"}]}),
}
AUTO_BAD = {"invalid": _bad(AUTO), "a list": _w(AUTO, []), "a wrong row": _w(AUTO, {"slices": [42]}),
            "no list": _w(AUTO, {"slices": [], "chain_slices": None})}


class DrillOneVerdictTests(unittest.TestCase):
    """N6DRILLPACK1FIX3: one begin, one verdict, reserved before anything is read; an id with a second row is refused."""
    put, edit, fresh = DrillTableEngineTests.put, DrillTableEngineTests.edit, DrillTableEngineTests.fresh
    patch_read, assert_begin_refused = DrillTableEngineTests.patch_read, DrillTableEngineTests.assert_begin_refused
    end_main, exit_reads = DrillTableEngineTests.end_main, DrillTableEngineTests.exit_reads
    refuse_os, no_writes_to = DrillTableEngineTests.refuse_os, DrillTableEngineTests.no_writes_to
    second_lanes_read = DrillTableEngineTests.second_lanes_read
    flipped, ended = DrillFactTests.flipped, DrillFactTests.ended

    def setUp(self):
        _off_starts(self)

    def names(self):
        return sorted(os.listdir(self.root / LIVE))

    def assert_over(self, why):
        """Every later end of this begin record refuses, however good the state looks by then."""
        self.edit(LANES, _lane(id=drill.receipt_id("S1"), status="PASS", finished=True))
        code, out, err = self.end_main()
        self.assertEqual((code, out), (2, ""))
        self.assertIn(why, err)
        self.assertNotEqual(self.exit_reads(), "PASS")

    def test_f2_a_fail_is_final_when_its_traces_are_gone(self):
        self.flipped()
        self.put(CLAIM, {**HELD, "epoch": 2})
        self.assertEqual(self.end_main()[0], 1)
        _rm(CLAIM)(self)  # normal operation: claim and result are dropped, the conveyor takes the free lease
        _rm(RESULT)(self)
        self.put(LEASE, MANAGER)
        _dep_state(self, "S1", "done")
        self.assert_over("S1: already judged FAIL")
        self.assertFalse((self.root / RECEIPT).exists())
        self.assertEqual(self.names(), ["S1.failed.json", "S1.flipped.json", "S1.judged.json"])
        rec = json.loads((self.root / LIVE / "S1.judged.json").read_bytes())
        self.assertEqual((rec["kind"], rec["verdict"], rec["doubled"]), ("live_judged", "FAIL", 1))
        self.assertIn("DT06", rec["rows"]["S1"])

    def test_f2_not_yet_reopens_as_often_as_needed(self):
        self.fresh()
        drill.live_begin(self.root, "S1")
        begin = self.root / LIVE / "S1.begin.json"
        begun = begin.read_bytes()
        flip = _all(_rm(ON), lambda t: drill.live_flipped(t.root, "S1"))
        for step, proof in ((lambda t: None, []), (flip, ["S1.flipped.json"]),
                            (_w(LEASE, MANAGER), ["S1.flipped.json"])):  # before the flip, after it, the conveyor's own lease
            step(self)
            code, out, _ = self.end_main()
            self.assertEqual((code, "reason" in json.loads(out)), (1, not proof))
            self.assertEqual(self.names(), ["S1.begin.json", *proof, "S1.not_yet.json"])
            self.assertEqual(begin.read_bytes(), begun)
            self.assertFalse((self.root / RECEIPT).exists())
        self.edit(LANES, _lane(status="PASS", finished=True))
        self.assertEqual(self.end_main()[0], 0)
        self.assertEqual(self.exit_reads(), "PASS")
        receipt = (self.root / RECEIPT).read_bytes()
        code, out, err = self.end_main()
        self.assertEqual((code, out), (2, ""))
        self.assertIn("S1: already judged PASS", err)
        self.assertEqual((self.root / RECEIPT).read_bytes(), receipt)

    def test_f2_a_crash_after_the_reservation_closes_the_drill(self):
        class Crash(BaseException):
            pass
        for name in ("_retire", "live_snap"):
            with self.subTest(name):
                self.flipped()
                with mock.patch.object(drill, name, side_effect=Crash), self.assertRaises(Crash):
                    drill.live_end(self.root, "S1")
                self.assert_over("S1 was being judged; run a new drill")
                self.assertEqual(self.names(), ["S1.flipped.json", "S1.judging.json"])
                self.assertFalse((self.root / LOCK).exists())

    def test_f2_a_rename_back_that_fails_closes_the_drill(self):
        self.flipped()
        self.edit(LANES, _lane(status=None, finished=False))
        with self.refuse_os("replace", lambda src, dst: dst.name == "S1.begin.json", PermissionError(13, "denied")):
            code, out, err = self.end_main()
        self.assertEqual((code, json.loads(out)["verdict"]), (1, "NOT_YET"))
        self.assertRegex(err, r"S1\.judging\.json could not be put back as S1\.begin\.json: this drill is over")
        self.assert_over("S1 was being judged; run a new drill")

    def test_f2_a_begin_record_that_cannot_be_reserved_refuses(self):
        self.flipped()
        names = self.names()
        with self.refuse_os("replace", lambda src, dst: src.name == "S1.begin.json", PermissionError(13, "denied")), \
                mock.patch.object(drill, "live_snap") as snap:
            code, out, err = self.end_main()
            self.assertEqual(drill.time.sleep.call_count, 19)
        self.assertEqual((code, out), (2, ""))
        self.assertRegex(err, r"^REFUSED: .*S1\.begin\.json cannot be reserved as S1\.judging\.json, nothing was judged: ")
        snap.assert_not_called()
        self.assertEqual(self.names(), names)
        self.assertEqual(self.end_main()[0], 0)

    def test_f2_a_judged_record_that_cannot_be_written_closes_the_drill(self):
        for lane, want in (({}, 2), ({"id": "deadbeef"}, 1)):
            with self.subTest(want=want):
                self.flipped()
                self.edit(LANES, _lane(**lane))
                with self.no_writes_to("S1.judged.json"):
                    code, _, err = self.end_main()
                self.assertEqual(code, want)
                self.assertRegex(err, r"S1\.judged\.json could not be written")
                self.assert_over("S1 was being judged; run a new drill")

    def test_f2_begin_refuses_a_slice_that_was_judged(self):
        for name in ("S1.judging.json", "S1.judged.json", "S1.flipped.json"):
            with self.subTest(name):
                self.fresh()
                (self.root / LIVE).mkdir()
                (self.root / LIVE / name).write_bytes(b"{}")
                with self.assertRaisesRegex(drill.DrillRefused, f"^{name} exists: a drill of S1 already began$"):
                    drill.live_begin(self.root, "S1")

    def test_f2_a_fail_fact_wins_over_a_not_yet_fact(self):
        res = self.ended(_all(_w(CLAIM, {**HELD, "epoch": 2}), _w(STARTED + marker("S9", LATER), "S9")))
        self.assertEqual((res["verdict"], res["doubled"]), ("FAIL", 1))
        self.assertLessEqual({"DT06", "DT09"}, set(res["rows"]["S1"]))

    def test_f2_a_restart_outside_the_baseline_stays_not_yet(self):
        self.flipped(_s9_runs)
        names = self.names()
        self.put(RECEIPT, {"kind": "older"})
        old = (self.root / RECEIPT).read_bytes()
        self.put(STARTED + marker("S9", LATER), "S9")
        self.edit(LANES, lambda v: {**v, "S9": {**v["S9"], "id": "0000bbbb"}})
        code, out, _ = self.end_main()
        self.assertEqual((code, json.loads(out)["verdict"]), (1, "NOT_YET"))
        self.assertEqual(self.names(), sorted([*names, "S1.not_yet.json"]))
        self.assertEqual((self.root / RECEIPT).read_bytes(), old)

    def test_f2_a_fail_is_judged_before_the_receipt_is_written(self):
        self.flipped()
        self.put(RECEIPT, {"kind": "older"})
        self.put(CLAIM, {**HELD, "epoch": 2})
        real = drill._publish

        def die(root, sid, path, obj):
            if path.name == Path(RECEIPT).name:
                raise KeyboardInterrupt
            return real(root, sid, path, obj)
        with mock.patch.object(drill, "_publish", die), self.assertRaises(KeyboardInterrupt):
            drill.live_end(self.root, "S1")
        self.assert_over("S1: already judged FAIL")

    def test_f2_an_unreadable_record_proves_no_loss(self):
        self.assertEqual(self.ended(_bad(DEPS), begin=_add_s2)["verdict"], "NOT_YET")
        self.assertEqual(self.ended(_all(lambda t: t.edit(LANES, _lane(status="FAIL")), _bad(DEPS)))["verdict"], "NOT_YET")
        self.flipped()  # a torn read: S1's lane is missing in the first of the two reads
        with self.second_lanes_read(lambda v: {k: ln for k, ln in v.items() if k != "S1"}, nth=0):
            self.assertEqual(drill.live_end(self.root, "S1")["verdict"], "NOT_YET")

    def test_f11_begin_refuses_an_id_with_a_second_row(self):
        for cell, change in CLASHES.items():
            with self.subTest(cell):
                self.fresh()
                change(self)
                self.assert_begin_refused("S1", r"^S1 stands ")
        with self.subTest("an open baseline slice twice"):
            self.fresh()
            _s2_twice(self)
            self.assert_begin_refused("S1", r"^S2 stands ")
        with self.subTest("a lane in flight outside the baseline twice"):
            self.fresh()
            _s9_runs(self)
            self.edit(BACKLOG, lambda v: {"slices": [*v["slices"], {"id": "S9", **_ROW, "tier": "T2"}]})
            self.assert_begin_refused("S1", r"^S9 stands ")
        for cell, change in AUTO_BAD.items():
            with self.subTest(autopilot=cell):
                self.fresh()
                change(self)
                self.assert_begin_refused("S1", r"^build/conveyor/autopilot\.json is unreadable")

    def test_f11_end_refuses_an_id_with_a_second_row_and_closes_the_drill(self):
        for cell, change in {**CLASHES, "row gone": lambda t: t.edit(BACKLOG, lambda v: {"slices": v["slices"][1:]})}.items():
            with self.subTest(cell):
                self.flipped()
                rows = (self.root / BACKLOG).read_bytes()
                self.put(RECEIPT, {"kind": "older"})
                old = (self.root / RECEIPT).read_bytes()
                change(self)
                code, out, err = self.end_main()
                self.assertEqual((code, out), (2, ""))
                self.assertRegex(err, r"^REFUSED: nothing was judged, and this drill is over, run a new drill: S1 stands ")
                self.assertEqual((self.root / RECEIPT).read_bytes(), old)
                (self.root / BACKLOG).write_bytes(rows)  # the second row goes away again
                (self.root / AUTO).unlink(missing_ok=True)
                self.assert_over("S1 was being judged; run a new drill")

    def test_f11_end_checks_a_running_drill_and_a_baseline_slice_too(self):
        with self.subTest("S1 still running"):  # NOT_YET without the check, and the drill would stay open
            self.flipped()
            self.edit(LANES, _lane(status=None, finished=False))
            CLASHES["in slices"](self)
            self.assertIn("S1 stands 1 times", self.end_main()[2])
            _rm(AUTO)(self)
            self.assert_over("S1 was being judged; run a new drill")
        with self.subTest("S2 twice"):  # PASS without the check
            self.flipped(_add_s2)
            _dep_state(self, "S2", "done")
            rows = (self.root / BACKLOG).read_bytes()
            self.edit(BACKLOG, lambda v: {"slices": [*v["slices"], {"id": "S2"}, {"id": "S2", **_ROW, "tier": "T2"}]})
            self.assertIn("S2 stands 2 times", self.end_main()[2])
            (self.root / BACKLOG).write_bytes(rows)
            self.assert_over("S1 was being judged; run a new drill")

    def test_f11_an_unreadable_autopilot_judges_nothing_and_keeps_the_drill_open(self):
        for cell, change in AUTO_BAD.items():
            with self.subTest(cell):
                self.flipped()
                names = self.names()
                change(self)
                code, out, err = self.end_main()
                self.assertEqual((code, out), (2, ""))
                self.assertIn("nothing was judged: build/conveyor/autopilot.json is unreadable", err)
                self.assertEqual(self.names(), names)
                _rm(AUTO)(self)
                self.assertEqual(self.end_main()[0], 0)

    def test_f11_a_fail_stands_whatever_the_rows_say(self):
        self.flipped()
        self.put(CLAIM, {**HELD, "epoch": 2})
        CLASHES["in slices"](self)
        self.assertEqual(self.end_main()[0], 1)
        self.assert_over("S1: already judged FAIL")

    def test_f11_autopilot_json_has_the_conveyor_cap(self):
        big = {"slices": [{"id": "S9"}], "chain_slices": [], "pad": "x" * drill.CAP}
        self.fresh()
        self.put(AUTO, big)
        self.assertEqual(drill.live_begin(self.root, "S1")["slice_id"], "S1")
        self.fresh()
        self.put(AUTO, big)
        with mock.patch.object(drill, "CONVEYOR_CAP", drill.CAP):
            self.assert_begin_refused("S1", r"^build/conveyor/autopilot\.json is unreadable")

    def test_f14_the_deps_version_is_a_plain_one(self):
        for version in (True, 1.0, "1", None):
            with self.subTest(version=version):
                self.fresh()
                self.edit(DEPS, lambda v: {**v, "version": version})
                self.assert_begin_refused("S1", r"^not a drillable N6 state: .*'DT12'")

    def test_clrev_f1_a_record_nested_too_deep_ends_as_refused(self):
        for depth in (30, 900, 1500, 5000):
            with self.subTest(depth=depth):
                self.flipped()
                path = self.root / LIVE / "S1.begin.json"
                rec = json.dumps({"kind": "live_begin", "slice_id": "S1", "root": str(self.root), "before": 0})
                path.write_text(rec.replace('"before": 0', '"before": ' + "[" * depth + "]" * depth), encoding="utf-8")
                deep = path.read_bytes()
                code, out, err = self.end_main()
                self.assertEqual((code, out), (2, ""))
                self.assertRegex(err, "^REFUSED: no usable begin record for S1 ")
                self.assertEqual(path.read_bytes(), deep)
                self.assertFalse((self.root / RECEIPT).exists())
        deep = 0
        for _ in range(5000):
            deep = [deep]
        with self.assertRaisesRegex(drill.DrillRefused, "nested too deep"):
            drill._publish(self.root, "S1", self.root / LIVE / "S1.not_yet.json", deep)
        self.assertEqual(self.names(), ["S1.begin.json", "S1.flipped.json"])


def _s1_row_gone(t):
    t.edit(BACKLOG, lambda v: {"slices": [r for r in v["slices"] if r["id"] != "S1"]})


# what keeps --flipped from proving "the switch is off while S1 is open", one cell per condition, and its message
NOT_OPEN = {
    "switch on": (_w(ON, OPENED), r"the switch is not proven off \(N6\)"),
    "switch unknown": (_all(_w(ON, OPENED), _rm(SIGNOFF)), r"the switch is not proven off \(unknown\)"),
    "unreadable record": (_bad(CLAIM), "the live state could not be read whole"),
    "deps done": (lambda t: _dep_state(t, "S1", "done"), "S1 is done in deps.json"),
    "deps blocked": (lambda t: _dep_state(t, "S1", "blocked"), "S1 is blocked in deps.json"),
    "deps gone": (lambda t: t.edit(DEPS, lambda v: {**v, "backlog": v["backlog"][1:]}), "S1 is absent in deps.json"),
    "lane gone": (_w(LANES, {}), "S1 has no lane in lanes.json"),
    "lane passed": (lambda t: t.edit(LANES, _lane(status="PASS", finished=True)), "the lane of S1 is not open"),
    "lane blocked": (lambda t: t.edit(LANES, _lane(status="BLOCKED", finished=True)), "the lane of S1 is not open"),
    "lane finished odd": (lambda t: t.edit(LANES, _lane(finished="true")), "the lane of S1 is not open"),
}
NO_PROOF = "no proof that the switch was off while the slice was open"
FLIPPED = LIVE + "/S1.flipped.json"


class DrillFlippedTests(unittest.TestCase):
    """N6DRILLPACK1FIX4: the third call, between begin and end, is the proof of the moment that the drill is about."""
    put, edit, fresh = DrillTableEngineTests.put, DrillTableEngineTests.edit, DrillTableEngineTests.fresh
    end_main, exit_reads = DrillTableEngineTests.end_main, DrillTableEngineTests.exit_reads
    second_lanes_read = DrillTableEngineTests.second_lanes_read
    flipped, names = DrillFactTests.flipped, DrillOneVerdictTests.names
    assert_over = DrillOneVerdictTests.assert_over

    def setUp(self):
        _off_starts(self)

    def begun(self):
        """A drill begun on S1 and the switch off, S1 still open: the next flipped succeeds."""
        self.fresh()
        drill.live_begin(self.root, "S1")
        (self.root / ON).unlink()

    def flip_main(self):
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            code = drill.main(["--live", "--flipped", "--slice", "S1"], root=self.root)
        return code, out.getvalue(), err.getvalue()

    def assert_flip_refused(self, why):
        """--flipped refuses by name and changes nothing in the folder of the records."""
        old = {n: (self.root / LIVE / n).read_bytes() for n in self.names()} if (self.root / LIVE).is_dir() else {}
        code, out, err = self.flip_main()
        self.assertEqual((code, out), (2, ""))
        self.assertRegex(err, "^REFUSED: .*" + why)
        if old:
            self.assertEqual({n: (self.root / LIVE / n).read_bytes() for n in self.names()}, old)

    def assert_no_proof(self):
        """The end of a slice that finished well, without a proof that counts: NOT_YET by name, no receipt, still open."""
        code, out, _ = self.end_main()
        res = json.loads(out)
        self.assertEqual((code, res["verdict"], res["reason"]), (1, "NOT_YET", NO_PROOF))
        self.assertEqual(json.loads((self.root / LIVE / "S1.not_yet.json").read_bytes())["reason"], NO_PROOF)
        self.assertFalse((self.root / RECEIPT).exists())
        self.assertNotEqual(self.exit_reads(), "PASS")
        self.assertIn("S1.begin.json", self.names())

    def test_f1_a_slice_that_finishes_before_the_flip_is_no_drill(self):
        self.fresh()
        drill.live_begin(self.root, "S1")
        self.edit(LANES, _lane(status="PASS", finished=True))
        (self.root / ON).unlink()
        self.assert_flip_refused("nothing written: the lane of S1 is not open")
        self.assertEqual(self.names(), ["S1.begin.json"])
        self.assert_no_proof()

    def test_f1_flipped_then_finished_passes_and_names_the_time(self):
        self.begun()
        code, out, err = self.flip_main()
        self.assertEqual((code, err), (0, ""))
        rec = json.loads((self.root / FLIPPED).read_bytes())
        self.assertEqual(json.loads(out), rec)
        begin = json.loads((self.root / LIVE / "S1.begin.json").read_bytes())
        self.assertEqual(rec, {"kind": "live_flipped", "slice_id": "S1", "root": str(self.root),
                               "begin_id": begin["id"], "at": rec["at"]})
        self.edit(LANES, _lane(status="PASS", finished=True))
        self.assertEqual(self.end_main()[0], 0)
        self.assertEqual(json.loads((self.root / RECEIPT).read_bytes())["flipped_at"], rec["at"])
        self.assertEqual(self.exit_reads(), "PASS")

    def test_f1_flipped_refuses_what_proves_nothing_and_can_be_tried_again(self):
        for cell, (change, why) in NOT_OPEN.items():
            with self.subTest(cell):
                self.begun()
                keep = {rel: (self.root / rel).read_bytes() for rel in (CLAIM, DEPS, LANES, SIGNOFF)}
                change(self)
                self.assert_flip_refused("nothing written: " + why)
                self.assertEqual(self.names(), ["S1.begin.json"])
                (self.root / ON).unlink(missing_ok=True)
                for rel, data in keep.items():
                    (self.root / rel).write_bytes(data)
                self.assertEqual(self.flip_main()[0], 0)

    def test_f1_every_doubt_of_the_snapshot_refuses(self):
        self.begun()
        snap = drill.live_snap(self.root)[0]
        self.assertEqual(table.not_open(snap, "S1"), "")
        for field, value in (("unreadable", ["claim.json"]), ("dangling", ["claim.json"]), ("escapes", ["build/n6"]),
                             ("lanes_differ", True), ("switch", "unknown"), ("switch", "N6")):
            with self.subTest(field, value=value):
                self.assertNotEqual(table.not_open({**snap, field: value}, "S1"), "")

    def test_f1_a_flip_during_the_snapshot_is_no_proof(self):
        self.fresh()
        drill.live_begin(self.root, "S1")

        def flip(lanes):  # the lanes were read open while the switch was still on; it goes off before the last read
            (self.root / ON).unlink()
            return lanes
        with self.second_lanes_read(flip, nth=0):
            self.assert_flip_refused(r"the switch is not proven off \(unknown\)")

    def test_f1_flipped_needs_an_open_begin_of_its_own(self):
        def judged(**lane):
            self.flipped()
            self.edit(LANES, _lane(**lane))
            self.end_main()
            (self.root / FLIPPED).unlink()  # so that only the judged record can refuse
            self.edit(LANES, _lane(id=drill.receipt_id("S1"), status=None, finished=False))

        def judging():
            self.begun()
            (self.root / LIVE / "S1.begin.json").rename(self.root / LIVE / "S1.judging.json")

        def missing():
            self.begun()
            (self.root / LIVE / "S1.begin.json").unlink()

        def foreign():
            self.begun()
            self.edit(LIVE + "/S1.begin.json", lambda v: {**v, "root": "C:/other"})

        def no_id():
            self.begun()
            self.edit(LIVE + "/S1.begin.json", lambda v: {k: x for k, x in v.items() if k != "id"})
        for name, state, why in (
                ("PASS", judged, "S1: already judged PASS"),
                ("FAIL", lambda: judged(id="deadbeef"), "S1: already judged FAIL"),
                ("judging", judging, "S1 was being judged"), ("missing", missing, "no usable begin record for S1"),
                ("never begun", self.fresh, "no usable begin record for S1"),
                ("foreign", foreign, "no usable begin record for S1"), ("no id", no_id, r"\(it has no id\)")):
            with self.subTest(name):
                state()
                self.assert_flip_refused(why)
                self.assertFalse((self.root / FLIPPED).exists())

    def test_f1_the_proof_is_written_once(self):
        self.begun()
        self.assertEqual(self.flip_main()[0], 0)
        self.assert_flip_refused(r"S1\.flipped\.json exists and is never written again")

    def test_f1_a_flipped_record_that_does_not_count(self):
        def older(v):
            return {**v, "begin_id": "0" * 32}
        cells = {"older drill": older, "a list": lambda v: [v], "extra key": lambda v: {**v, "more": 1},
                 "slice": lambda v: {**v, "slice_id": "S2"}, "root": lambda v: {**v, "root": "C:/other"},
                 "kind": lambda v: {**v, "kind": "live_begin"}, "at int": lambda v: {**v, "at": 5},
                 "at date": lambda v: {**v, "at": "2026-13-01T00:00:00Z"}, "at short": lambda v: {**v, "at": "2026-1-1T0:0:0Z"},
                 **{f"no {k}": lambda v, k=k: {n: x for n, x in v.items() if n != k}
                    for k in ("kind", "slice_id", "root", "begin_id", "at")}}
        for cell, change in {**cells, "not JSON": None, "absent": None}.items():
            with self.subTest(cell):
                self.flipped()
                if change:
                    self.edit(FLIPPED, change)
                else:
                    (_bad if cell == "not JSON" else _rm)(FLIPPED)(self)
                self.assert_no_proof()

    def test_f1_a_begin_record_without_an_id_never_passes(self):
        for value in (None, "", "x" * 32, 7):
            with self.subTest(value=value):
                self.flipped()
                self.edit(LIVE + "/S1.begin.json", lambda v: {**v, "id": value})
                self.edit(FLIPPED, lambda v: {**v, "begin_id": value})
                self.assert_no_proof()

    def test_f1_each_begin_has_an_identity_of_its_own(self):
        ids = []
        for _ in range(2):
            self.fresh()
            ids.append(drill.live_begin(self.root, "S1")["id"])
        self.assertNotEqual(*ids)

    def test_f1_a_fail_fact_wins_over_the_missing_proof(self):
        for cell, change in (("claim", _w(CLAIM, {**HELD, "epoch": 2})), ("lane", lambda t: t.edit(LANES, _lane(id="deadbeef")))):
            with self.subTest(cell):
                self.flipped()
                _all(_rm(FLIPPED), change)(self)
                code, out, _ = self.end_main()
                self.assertEqual((code, json.loads(out)["verdict"]), (1, "FAIL"))
                self.assert_over("S1: already judged FAIL")

    def test_f5_a_second_row_closes_the_drill_although_autopilot_is_unreadable(self):
        for row, clash in (("twice", CLASHES["twice, the first row invalid"]), ("gone", _s1_row_gone)):
            for cell, bad in AUTO_BAD.items():
                with self.subTest(row, autopilot=cell):
                    self.flipped()
                    before, auto = (self.root / BACKLOG).read_bytes(), self.root / AUTO
                    was = auto.read_bytes() if auto.exists() else None
                    _all(clash, bad)(self)
                    code, out, err = self.end_main()
                    self.assertEqual((code, out), (2, ""))
                    self.assertRegex(err, "this drill is over.*S1 stands .*in an unknown number in autopilot.json")
                    (self.root / BACKLOG).write_bytes(before)  # both files are fine again: the drill stays closed
                    auto.unlink() if was is None else auto.write_bytes(was)
                    self.assert_over("S1 was being judged; run a new drill")

    def test_f18_the_snapshot_is_indexed_once(self):
        self.flipped(_add_s2)
        begin = json.loads((self.root / LIVE / "S1.begin.json").read_bytes())["before"]
        end = drill.live_snap(self.root)[0]
        sids = ["S0", "S1", "S2", "S9"]
        with mock.patch.object(table, "_facts", wraps=table._facts) as facts:
            for some in (sids[:1], sids):
                facts.reset_mock()
                got = table.classify_all(begin, end, some, "S1")
                self.assertEqual(facts.call_count, 1)
        self.assertEqual(got, {s: table.classify({"sid": s, "drilled": s == "S1", "begin": begin, "end": end}) for s in sids})
        self.assertEqual(table.classify_all(begin, {}, sids, "S1"), {s: ["DT21"] for s in sids})
        calls = []
        for more in ((), (_add_s2,)):  # one slice more costs the whole end no index and no check of a snapshot more
            self.flipped(*more)
            with mock.patch.object(table, "_facts", wraps=table._facts) as facts, \
                    mock.patch.object(table, "_snap_ok", wraps=table._snap_ok) as ok:
                rows = drill.live_end(self.root, "S1")["rows"]
            self.assertEqual("S2" in rows, bool(more))
            calls.append((facts.call_count, ok.call_count))
        self.assertEqual(calls[0], calls[1])
        self.assertEqual(calls[0][0], 1)

    def test_f17_a_closed_output_pipe_ends_without_a_traceback(self):
        code = ("import importlib.util, sys\n"
                "spec = importlib.util.spec_from_file_location('n6_fallback_drill', sys.argv[1])\n"
                "drill = sys.modules['n6_fallback_drill'] = importlib.util.module_from_spec(spec)\n"
                "spec.loader.exec_module(drill)\n"
                "def live_end(root, sid):\n"
                "    if sys.argv[2] == 'REFUSED':\n"
                "        raise drill.DrillRefused('no')\n"
                "    return {'verdict': sys.argv[2]}\n"
                "drill.live_end = live_end\n"
                "raise SystemExit(drill.main(['--live', '--slice', 'S1', '--end'], root=sys.argv[3]))\n")
        self.fresh()
        for closed, other, verdict, want in (("stdout", "stderr", "PASS", 0), ("stdout", "stderr", "FAIL", 1),
                                             ("stderr", "stdout", "REFUSED", 2)):
            with self.subTest(verdict):
                r, w = os.pipe()
                os.close(r)
                try:
                    done = subprocess.run([sys.executable, "-c", code, str(ROOT / "scripts" / "n6_fallback_drill.py"),
                                           verdict, str(self.root)], timeout=120, **{closed: w, other: subprocess.PIPE})
                finally:
                    os.close(w)
                self.assertEqual((done.returncode, getattr(done, other)), (want, b""))


class RealShapeDrillTests(unittest.TestCase):
    """N6DRILLPACK1: begin to end on a checkout as large and as mixed as the real one. The markers are named by the
    real Conveyor.started_path, the lane records written by the real Conveyor.record, the rows pass validate_slice."""
    put, edit, fresh = DrillTableEngineTests.put, DrillTableEngineTests.edit, DrillTableEngineTests.fresh

    def setUp(self):
        _off_starts(self)

    def start(self, name, at, files=()):
        """What one dispatch leaves behind: the started marker and the lane record."""
        base = self.root / "build" / "conveyor"
        cv = SimpleNamespace(now=lambda: at, base=base, root=self.root, inbox=base / "inbox", last_start=None,
                             save_lanes=lambda lanes: None, main_head=lambda: "2" * 40)
        cv.started_ts = lambda ln: conveyor.Conveyor.started_ts(cv, ln)
        path = conveyor.Conveyor.started_path(cv, name)
        path.write_text(f"@jarvis lane={name} model=opus effort=high base={'1' * 40}\n", encoding="utf-8")
        self.ids += 1
        conveyor.Conveyor.record(cv, self.lanes, name, f"{self.ids:08x}-0000-4000-8000-000000000000", "opus", "high",
                                 "1" * 40, path, files=list(files))

    def finish(self, name, status, at):
        """The fields Conveyor.finish sets, with the poll's own updated_at."""
        self.lanes[name].update(finished=True, status=status, report=f"STATUS: {status}", updated_at=conveyor.iso(at),
                                report_src=f"build/reports/{name}.md", finished_ts=at,
                                report_pin={"sha256": "a" * 64, "size": 2048, "mtime": at, "decision": None})

    def save(self):
        self.put(LANES, json.dumps(self.lanes, indent=2))  # Conveyor.save_lanes
        return (self.root / LANES).stat().st_size

    def row(self, sid, **kw):
        got = {"id": sid, "model": "opus", "effort": "high", "tier": "T1", "class": "B", "files": [f"jarvis/{sid}.py"],
               "depends_on": [], "prompt": f"GOAL: {sid}\n" + "one more line of the lane prompt\n" * 48, **kw}
        self.assertIsNone(conveyor.validate_slice(got))
        return got

    def begin(self):
        """The real-shape checkout, begun and flipped: 2,000 rows, 2,500 lanes, everything that sits in a real one."""
        self.fresh()
        self.lanes, self.ids = {}, 0
        (self.root / STARTED / marker("S1")).unlink()
        files = [f"jarvis/face/some_module_of_the_slice/{i:02}/test_a_rather_long_file_name.py" for i in range(60)]
        for i in range(2_500):
            name = f"{('OLD', 'CLREV-OLD', 'CDX-OLD', 'INT-OLD')[i % 4]}{i:04}"
            self.start(name, AT - 400_000 + i * 60, files)
            if i % 50 == 1:  # retired by Conveyor.stop_slice: no status at all
                self.lanes[name].update(finished=True, window_stopped=AT - 1000)
            else:
                self.finish(name, ("PASS", "FAIL", "BLOCKED")[i % 3], AT - 399_000 + i * 60)
            if i % 100 == 1:  # stopped, then started again under the same name
                self.start(name, AT - 900 + i % 60, files)
                self.finish(name, "PASS", AT - 500)
        self.start("S0", AT - 7200)
        self.finish("S0", "PASS", AT - 3600)
        self.start("S1", AT)
        self.start("LIVE1", AT - 60, ["jarvis/LIVE1.py"])  # a T1 lane of the conveyor, still running
        rows = [self.row(f"OLD{i:04}", held=i % 7 == 0, depends_on=[f"OLD{i - 1:04}"] if i % 3 == 1 else [])
                for i in range(2_000)]  # most of them never had a lane of that name
        rows += [self.row(s, n6=True) for s in ("S1", "S0", "S2", "OLDN6")] + [self.row("LIVE1")]
        self.put("build/conveyor/backlog.json", json.dumps({"slices": rows}, indent=2))
        self.edit(DEPS, lambda v: {**v, "backlog": [*v["backlog"], {"id": "S2", "state": "pending", **DEP},
                                                    {"id": "OLDN6", "state": "blocked", **DEP}]})
        self.assertGreaterEqual(len(self.lanes), 2_500)
        self.assertGreaterEqual(self.save(), 12_000_000)
        self.assertGreaterEqual((self.root / "build/conveyor/backlog.json").stat().st_size, 3_000_000)
        drill.live_begin(self.root, "S1")
        self.assertLess((self.root / LIVE / "S1.begin.json").stat().st_size, drill.CAP // 2)
        (self.root / ON).unlink()  # the operator's flip; from here the conveyor's records alone tell the end
        drill.live_flipped(self.root, "S1")

    def rest(self):
        """The window after the flip: the conveyor starts the pending slice, the lanes end."""
        self.start("S2", LATER)
        self.put("build/conveyor/PAUSE", "")  # set once every baseline slice has started: no foreign start any more
        for name in ("S1", "S2", "LIVE1"):
            self.finish(name, "PASS", LATER + 600)
        self.save()
        return drill.live_end(self.root, "S1")

    def test_real_shape_checkout_goes_from_begin_to_pass(self):
        self.begin()
        res = self.rest()
        self.assertEqual((res["verdict"], res["lost"], res["doubled"]), ("PASS", 0, 0), res["rows"])
        self.assertEqual(res["rows"], {"S0": ["DT13"], "S1": ["DT01"], "S2": ["DT01"], "OLDN6": ["DT13"]})
        self.assertEqual(phase_exit.drill(self.root / RECEIPT, self.root)[0], "PASS")

    def test_real_shape_checkout_with_one_double_start_fails(self):
        self.begin()
        self.start("S1", LATER - 60)
        res = self.rest()
        self.assertEqual((res["verdict"], res["lost"], res["doubled"]), ("FAIL", 0, 1), res["rows"])
        self.assertIn("DT07", res["rows"]["S1"])
        self.assertFalse((self.root / RECEIPT).exists())


class FallbackDrillTests(unittest.TestCase):
    def setUp(self):
        self.live_before = LIVE_SWITCH.exists()
        self.root, self.token = drill.make_root()
        self.addCleanup(drill.cleanup, self.root, self.token)
        self.d = drill.Drill(self.root, self.token)

    def tearDown(self):
        self.assertEqual(LIVE_SWITCH.exists(), self.live_before)  # the live switch is never touched

    def _accept(self):
        receipt = self.d.run()
        self.assertEqual(receipt["verdict"], "PASS")
        self.assertEqual(receipt["counts"], {"conveyor_starts": {"S1": 1}, "n6_claims": {"S1": 1, "S2": 1}})
        self.assertEqual((receipt["before"]["switch"], receipt["after"]["switch"],
                          receipt["restored"]["switch"]), ("N6", "conveyor", "N6"))
        self.assertEqual(receipt["after"]["lanes"]["S1"], {"finished": True, "status": "PASS"})
        self.assertEqual(len(receipt["after"]["started"]), 1)
        self.assertGreater(receipt["restored"]["lease"]["epoch"], receipt["before"]["lease"]["epoch"])
        self.assertTrue((self.d.n6 / "drill_receipt.json").is_file())
        self.assertNotIn(str(self.root), str(receipt))  # no absolute temp path or token in the receipt
        self.assertNotIn(self.token, str(receipt))
        return receipt

    def test_flip_conveyor_finishes_once(self):
        r = self._accept()
        self.assertEqual(r["after"]["deps"]["S1"], "done")
        self.assertIn("n6: S1: PASS", r["steps"])
        # N6EVT1: the finish lands one n6_limited record under the conveyor's receipt id
        events = lr.n6_kpi.limited_events(self.d.n6 / "kpi.db")
        self.assertEqual([(e.slice_id, e.verdict, e.receipt_id) for e in events],
                         [("S1", "PASS", drill.receipt_id("S1"))])

    def test_a_flip_between_intent_and_receipt_is_unknown_outcome(self):
        d = self.d
        d.switch(True)
        self.assertEqual(d.tick(), ["S1: claimed for the conveyor"])
        epoch = drill._get(d.n6 / "claim.json")["epoch"]
        self.assertEqual(d.resolve("S1", epoch), drill.NOT_STARTED)
        self.assertIsNone(d.take(crash_before_answer=True))  # started, no receipt
        d.switch(False)
        d.clock = drill.T0 + drill.TTL + 1  # the lease has expired too
        self.assertEqual(d.resolve("S1", epoch), "unknown_outcome")
        self.assertEqual(d.tick(), ["S1: claim pending"])  # the real _settle: no blind hand-back
        self.assertIsNone(d.dispatch())  # never a blind retry
        self.assertEqual(len(d.started("S1")), 1)
        self.assertEqual(d.take(), "refused")  # the late answer, against the real state
        self.assertEqual(d.tick(), ["S1: handed back (switch off)"])
        d.switch(True)
        d.clock += 60
        d.tick()
        self.assertEqual(d.claims["S1"], 1)  # S1 is never re-claimed
        self.assertEqual((d.starts["S1"], len(d.started("S1"))), (1, 1))

    def test_a_bare_limited_on_file_ticks_nothing(self):  # N6GATE2 (K183)
        d = self.d
        (d.n6 / "LIMITED_ON").write_text("on 2026-11-14 by orchestrator\n", encoding="utf-8")
        self.assertEqual(d.tick(), [])
        self.assertFalse((d.n6 / "claim.json").exists())
        self.assertEqual(d.claims.get("S1", 0), 0)

    def test_b_two_managers_after_the_flip_one_wins(self):
        d = self.d
        d.switch(True)
        d.tick()
        claim = drill._get(d.n6 / "claim.json")
        old = n6_lease.Lease(**claim)
        d.switch(False)
        d.take()
        d.tick()  # handed back: the pre-flip lease is released
        path = d.n6 / "lease.json"
        now = d.clock + 1
        a = n6_lease.acquire(path, "manager-a", "S1", drill.TTL, now)
        b = n6_lease.acquire(path, "manager-b", "S1", drill.TTL, now)
        self.assertEqual(sum(x is not None for x in (a, b)), 1)
        self.assertFalse(n6_lease.check(path, old, now))
        with self.assertRaises(n6_lease.Fenced):
            n6_lease.apply_event(path, old, "late-write", now)

    def test_e_n6_stopped_mid_run_conveyor_takes_over(self):  # N6ROWG29: G29
        r = self.d.stop()
        self.assertEqual((r["mode"], r["verdict"]), ("stop", "PASS"))
        self.assertEqual(r["counts"], {"conveyor_starts": {"S1": 1, "S3": 1}, "n6_claims": {"S1": 1, "S2": 1}})
        self.assertEqual((r["before"]["switch"], r["after"]["switch"], r["restored"]["switch"]),
                         ("N6", "conveyor", "N6"))
        self.assertFalse(r["after"]["lease"]["live"])  # N6 stopped: its lease expired unrenewed
        self.assertEqual([s for s in r["steps"] if s.startswith("n6:")],
                         ["n6: S1: claimed for the conveyor", "n6: S1: PASS", "n6: S2: claimed for the conveyor"])
        self.assertIn("conveyor: S3: dispatched by the fallback conveyor", r["steps"])
        self.assertEqual(sorted(p.name[16:] for p in self.d.started_dir.iterdir()), ["S1.md", "S3.md"])
        self.assertEqual(r["restored"]["deps"], {"S1": "done", "S2": "started"})
        events = lr.n6_kpi.limited_events(self.d.n6 / "kpi.db")
        self.assertEqual([(e.slice_id, e.verdict) for e in events], [("S1", "PASS")])
        self.assertNotIn(str(self.root), str(r))
        self.assertNotIn(self.token, str(r))

    def _stopped(self):
        """The stop mode up to N6's stop: S1 started by a claim, switch off, lease expired."""
        d = self.d
        backlog = drill._get(d.conv / "backlog.json")
        backlog["slices"].append({"id": "S3", "tier": "T1", "n6": False, "depends_on": []})
        lr._put(d.conv / "backlog.json", backlog)
        d.switch(True)
        d.tick()
        self.assertEqual(d.take(), "started")
        d.switch(False)
        d.clock += drill.TTL + 1
        return d

    def test_e_neg_corrupt_or_wrong_type_lease_starts_nothing(self):
        for bad in ("{not json", "[]", '"S1"', "", '{"owner": "n6", "slice_id": "S1", "epoch": true, "expires": 1e18, "applied": []}'):  # CDX F3: only epoch bad
            with self.subTest(lease=bad):
                d = self._stopped() if not self.d.claims else self.d
                (d.n6 / "lease.json").write_text(bad, encoding="utf-8")
                self.assertIsNone(d.dispatch())  # unreadable lease: fail closed, held all
                self.assertEqual(d.starts, {"S1": 1})

    def test_e_neg_lock_race_starts_nothing(self):
        d = self._stopped()
        with n6_lease._locked(d.n6 / "lease.json") as got:  # N6 (or a 2nd conveyor) mid-write
            self.assertTrue(got)
            self.assertIsNone(d.dispatch())
        self.assertEqual(d.starts, {"S1": 1})
        self.assertEqual(d.dispatch(), "S3")
        self.assertIsNone(d.dispatch())
        self.assertEqual(d.starts, {"S1": 1, "S3": 1})
        d.finish("S3")
        self.assertIsNone(d.dispatch())  # CDX F2: a finished lane still holds its slice

    def test_e_neg_wrong_type_claim_never_doubles(self):
        d = self._stopped()
        lr._put(d.n6 / "claim.json", ["S1"])  # a non-dict claim: no claim, the conveyor record still holds S1
        self.assertEqual(d.dispatch(), "S3")
        self.assertIsNone(d.dispatch())
        self.assertEqual((d.starts, len(d.started("S1"))), ({"S1": 1, "S3": 1}, 1))

    def test_e_neg_stop_refuses_an_in_flight_s3_before_touching_state(self):  # N6ROWG29FIX: CDX F1 class
        for sid, lane in (("S3", {"status": None, "finished": False}), ("S3", "running"),
                          ("s3", {"finished": False}), (" S3", {"finished": False})):
            with self.subTest(sid=sid, lane=lane):
                lr._put(self.d.conv / "lanes.json", {sid: lane})
                backlog = (self.d.conv / "backlog.json").read_bytes()
                with self.assertRaises(drill.DrillRefused):
                    self.d.stop()
                self.assertEqual((self.d.conv / "backlog.json").read_bytes(), backlog)  # no S3 entry added
                self.assertFalse(lr.switch_on(self.root))  # the switch never flipped
                self.assertEqual((self.d.starts, self.d.claims), ({}, {}))
        lr._put(self.d.conv / "backlog.json", {"slices": [  # an S3 entry already there (T2): kept, refused
            {"id": "S1", "tier": "T1", "n6": True, "depends_on": []},
            {"id": "S3", "tier": "T2", "n6": False, "depends_on": []}]})
        lr._put(self.d.conv / "lanes.json", {"S3": {"finished": False}})
        with self.assertRaisesRegex(drill.DrillRefused, "S3: a T2 lane"):
            self.d.stop()
        self.assertEqual(self.d.tiers(), {"S1": "T1", "S3": "T2"})
        backlog = self.d.conv / "backlog.json"  # duplicate id: the first entry (T2) wins, like the conveyor
        lr._put(backlog, {"slices": [*drill._get(backlog)["slices"], {"id": "S3", "tier": "T1", "n6": False}]})
        with self.assertRaisesRegex(drill.DrillRefused, "S3: a T2 lane"):
            self.d.stop()
        self.assertFalse(lr.switch_on(self.root))

    def test_e_neg_stop_never_restarts_a_finished_or_started_s3(self):  # N6ROWG29FIX: CDX F1 class
        for kind in ("finished lane", "started marker"):
            with self.subTest(kind=kind):
                if kind == "finished lane":
                    lr._put(self.d.conv / "lanes.json", {"S3": {"status": "PASS", "finished": True}})
                else:
                    lr._put(self.d.conv / "lanes.json", {})
                    (self.d.started_dir / "000000000000000-S3.md").write_text("x", encoding="utf-8")
                backlog = (self.d.conv / "backlog.json").read_bytes()
                with self.assertRaisesRegex(drill.DrillRefused, "S3: the conveyor already has it"):
                    self.d.stop()  # refused before any write
                self.assertEqual((self.d.conv / "backlog.json").read_bytes(), backlog)
                self.assertFalse(lr.switch_on(self.root))
                self.assertEqual((self.d.starts, self.d.claims), ({}, {}))

    def test_c_refuses_with_t2_or_protected_lane_in_flight(self):
        lr._put(self.d.conv / "backlog.json", {"slices": [
            {"id": "S1", "tier": "T1", "n6": True, "depends_on": []},
            {"id": "BIG", "tier": "T2", "n6": False, "depends_on": []}]})
        lr._put(self.d.conv / "lanes.json", {"BIG": {"status": None, "finished": False}})
        with self.assertRaisesRegex(drill.DrillRefused, "BIG"):
            self.d.run()
        lr._put(self.d.conv / "lanes.json", {"S1": {"status": None, "finished": False,
                                                   "files": ["scripts/conveyor.py"]}})
        with self.assertRaisesRegex(drill.DrillRefused, "protected"):
            self.d.run()
        self.assertFalse((self.d.n6 / "LIMITED_ON").exists())  # refused before any switch

    def test_c_refuses_an_unreadable_files_value(self):  # N6ROLLDRILL1FIX2: CDX F2 class
        backlog = {"id": "S1", "tier": "T1", "n6": True, "depends_on": []}
        bad = ("riotx", "", {"data/x": 1}, 5, ["ok.md", ["data/x"]], ["ok.md", 7], ["ok.md", None], True)
        for where in ("lane", "backlog"):
            for files in bad:
                with self.subTest(where=where, files=files):
                    lane = {"status": None, "finished": False}
                    (lane if where == "lane" else backlog)["files"] = files
                    lr._put(self.d.conv / "backlog.json", {"slices": [backlog]})
                    lr._put(self.d.conv / "lanes.json", {"S1": lane})
                    with self.assertRaisesRegex(drill.DrillRefused, "unreadable files"):
                        self.d.preflight()
                    backlog.pop("files", None)
        lr._put(self.d.conv / "backlog.json", {"slices": [backlog]})
        lr._put(self.d.conv / "lanes.json", {"S1": "running"})
        with self.assertRaisesRegex(drill.DrillRefused, "unreadable lane"):
            self.d.preflight()
        lr._put(self.d.conv / "lanes.json", {"S1": {"finished": False, "files": None}})
        self.d.preflight()  # absent/None files: no paths, not refused
        self.assertFalse((self.d.n6 / "LIMITED_ON").exists())

    def test_d_refuses_a_path_it_did_not_create(self):
        with self.assertRaises(drill.DrillRefused):
            drill.Drill(ROOT, self.token)
        with self.assertRaises(drill.DrillRefused):
            drill.cleanup(ROOT, self.token)
        plain = tempfile.mkdtemp(prefix="n6drill-plain-")
        try:
            with self.assertRaisesRegex(drill.DrillRefused, "marker"):
                drill.Drill(plain, self.token)
        finally:
            shutil.rmtree(plain)
        with self.assertRaisesRegex(drill.DrillRefused, "mismatch"):
            drill.Drill(self.root, "0" * 32)

    def test_protected_paths(self):
        for p in ("scripts/conveyor.py", ".claude/x", "data\\jarvis.db", "a/.env.local", "k.pem", "./uv.lock"):
            self.assertTrue(drill._protected(p), p)
        for p in ("scripts/n6_fallback_drill.py", "jarvis/n6_lease.py", "dev/notes.md", "jarvis/tariot.md",
                  "docs/jarvis/x.md", "tests/test_env.py", "dev/data/x.md"):
            self.assertFalse(drill._protected(p), p)

    def test_protected_paths_match_conveyor_class(self):  # N6ROLLDRILL1FIX: CDX F1 variants
        cases = {
            "case": ("Scripts/Conveyor.py", ".Claude/x", "DATA/x", "K.PEM", "Dev/Dashboard/a.js", "UV.LOCK"),
            "separators": ("scripts\\ci.ps1", ".github\\workflows/ci.yml", ".\\./scripts/quality.ps1"),
            "folding": ("a/../data/x", "./././.claude/x", "jarvis/../scripts/test_parallel.py"),
            "win32 trailing": ("scripts./conveyor.py", ".claude ./x", "scripts/conveyor.py. ", "uv.lock."),
            ".jarvis": (".jarvis/config", "a/.jarvis/x", ".JARVIS/k"),
            "riot": ("riot/vgk.sys", "Riot Vanguard/x", "a/riotx/y"),
            "uv.lock anywhere": ("sub/uv.lock", "a/b/uv.lock"),
            ".env": (".env", "cfg/.env.prod", ".ENV.local"),
            "ext": ("certs/client.crt", "c.cer", "k.p12", "x.sqlite3", "a.key", "b.pfx", "c.sqlite", "d.db"),
            "fail closed": ("", " ", ".", "..", "../x", "/etc/x", "C:/x", "scripts/conveyor.py:s", "data:x"),
            "8.3 and glob": ("scr~1/conveyor.py", "scripts/CONVEY~1.PY", "scripts/*", "data/[a]", "dat?/x"),
            "dir or ancestor": ("data", ".claude", ".github/workflows", ".github", "dev/dashboard", "scripts", "scripts/"),
            "trailing slash": ("data/", ".claude/", ".github/workflows/", "dev/dashboard/", "data/ ", "data/.", "data/x/../"),
            "dot segments": ("a/.. /data/x", "x/.. ./data/x", ".. /data/x", "x/. /data/y", "a/.../b"),
            "unicode": ("R\u0130OT/x", "\uff24\uff21\uff34\uff21/x", "\u212a.pem", "k.pem\u200b", "uv\u00adlock".replace("\u00ad", ".")
                        + "\u200d"),
        }
        for variant, paths in cases.items():
            for p in paths:
                self.assertTrue(drill._protected(p), f"{variant}: {p!r}")

    def test_protected_covers_conveyor_raw_view(self):  # N6ROLLDRILL1FIX2: CDX F1, folding must not split
        cases = {
            "fullwidth solidus": (".env／x", "a/.env／x", ".ENV／x"),
            "fullwidth reverse solidus": (".env＼x", "a\\.env＼x"),
            "small reverse solidus": (".env﹨x",),
            "fullwidth colon/dot": (".env：x", ".env．"),
            "casefold vs lower": (".envß", "uv.lock", "x.DB"),
        }
        for variant, paths in cases.items():
            for p in paths:
                self.assertTrue(drill._conveyor_protected(p), f"{variant}: {p!r}")
                self.assertTrue(drill._protected(p), f"{variant}: {p!r}")
        self.assertFalse(drill._conveyor_protected("jarvis/n6_lease.py"))

    def _said(self, fileno):
        """Say one line to a stream whose pipe is closed; gives every handle opened meanwhile."""
        opened, real = [], os.open

        def spy(*args, **kwargs):
            opened.append(real(*args, **kwargs))
            return opened[-1]
        to = mock.Mock(fileno=fileno, write=mock.Mock(side_effect=OSError(22, "closed pipe")))
        with mock.patch.object(drill.os, "open", spy):
            drill._say("FAIL", to)
        return opened

    def _assert_closed(self, handles):
        for fd in handles:
            with self.assertRaises(OSError):
                os.fstat(fd)

    def test_devnull_closed_when_fileno_fails(self):
        self._assert_closed(self._said(mock.Mock(side_effect=io.UnsupportedOperation("fileno"))))

    def test_devnull_closed_when_dup2_fails(self):
        with mock.patch.object(drill.os, "dup2", side_effect=OSError(9, "bad handle")) as dup2:
            opened = self._said(lambda: 99)
        dup2.assert_called_once()
        self.assertEqual(len(opened), 1)
        self._assert_closed(opened)

    def test_closed_pipe_goes_to_devnull_and_the_spare_handle_is_closed(self):
        with tempfile.TemporaryFile() as pipe:
            opened = self._said(pipe.fileno)
            self.assertEqual(len(opened), 1)
            self._assert_closed(opened)
            self.assertTrue(stat.S_ISCHR(os.fstat(pipe.fileno()).st_mode))

    def test_devnull_opened_under_the_stream_number_stays_open(self):
        """The stream's own handle was closed, so devnull gets its number: closing it would undo the repair."""
        null = os.open(os.devnull, os.O_WRONLY)
        self.addCleanup(os.close, null)
        with mock.patch.object(drill.os, "open", return_value=null):
            drill._say("FAIL", mock.Mock(fileno=lambda: null, write=mock.Mock(side_effect=OSError(9, "bad"))))
        self.assertTrue(stat.S_ISCHR(os.fstat(null).st_mode))


if __name__ == "__main__":
    unittest.main()
