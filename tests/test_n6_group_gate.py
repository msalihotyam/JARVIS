"""N6GROUPGATE1: Phase 4 readiness check per behaviour group (scripts/n6_group_gate.py)."""

from __future__ import annotations

import dataclasses
import hashlib
import importlib.util
import io
import json
import math
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from jarvis import n6_shadow  # noqa: E402
from jarvis.n6_kpi import (  # noqa: E402
    KpiRow, LimitedEvent, ensure_table, record, record_limited, record_slice_end)
_SPEC = importlib.util.spec_from_file_location("n6_group_gate", ROOT / "scripts" / "n6_group_gate.py")
assert _SPEC is not None and _SPEC.loader is not None
gate = importlib.util.module_from_spec(_SPEC)
sys.modules["n6_group_gate"] = gate
_SPEC.loader.exec_module(gate)
import conveyor as conveyor_module  # noqa: E402  # the gate put scripts/ on sys.path
import n6_e8_report  # noqa: E402
import n6_shadow_run  # noqa: E402

T0 = datetime(2026, 12, 1, tzinfo=timezone.utc)  # fixed clock (CK12)
GOOD_E8 = {"slices": 10, "worse": [], "false_pass": [], "security": 0, "refused": [], "start": T0.isoformat()}
START = {"start": T0.isoformat(), "reason": "N6 runs with the guards of December", "approved_by": "Salih",
         "approved_words": "count from here", "ts": T0.isoformat()}
IDS = [f"s{i:02}" for i in range(100)]
NOW = T0 + timedelta(days=30)


class FixedClock(datetime):
    """The datetime of the gate in this module: the signed start is judged at NOW, not at the time of the machine."""
    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz)


def setUpModule():
    """The signed start and the lane states that every READY needs (N6E8COUNT1), in a temp directory of this module."""
    global START_FILE, LANES_FILE
    clock = mock.patch.object(gate, "datetime", FixedClock)
    clock.start()
    unittest.addModuleCleanup(clock.stop)
    made = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(made.cleanup)
    home = Path(made.name).resolve()
    START_FILE = home / "e8_start.json"
    START_FILE.write_text(json.dumps(START), encoding="utf-8")
    LANES_FILE = home / "lanes.json"
    LANES_FILE.write_text(json.dumps({i: {"status": "PASS"} for i in IDS}), encoding="utf-8")


def check(*args, **more):
    """gate.check with the signed start of this module; the tests of that record itself call gate.check."""
    return gate.check(*args, **{"e8_start": START_FILE, **more})


def runs(ids, ended=T0):
    """One N6 run for every slice id."""
    return [LimitedEvent(slice_id=i, run_id=f"run-{i}", started_at=ended - timedelta(minutes=5), ended_at=ended,
                         verdict="PASS", receipt_id="0a1b2c3d") for i in ids]


def readings(kpi):
    """gate.e8_readings with every slice of ``kpi`` run by N6 at the start, and no FIX lane."""
    kpi = list(kpi)
    return gate.e8_readings(kpi, runs(sorted({r.slice_id for r in kpi})), T0, LANES_FILE)


def rows(group, n, origin="live", prefix="e", **extra):
    base = {"group": group, "n6_decision": "fix", "conveyor_decision": "fix", "safe": True, "origin": origin}
    return [{**base, "event_id": f"{prefix}{i}", **extra} for i in range(n)]


def inputs(group="R17R18"):
    """Everything READY for ``group`` alone; earlier groups taken over."""
    earlier = list(gate.GROUPS[:gate.GROUPS.index(group)])
    return rows(group, 5), {group: GOOD_E8}, [{"group": group, "passed": True}], earlier


class GroupGateTests(unittest.TestCase):
    def verdict(self, group, shadow, e8, drills, taken_over):
        return check(shadow, e8, drills, taken_over)[group]

    def test_full_ready(self):
        verdict, reasons = self.verdict("R17R18", *inputs())
        self.assertEqual((verdict, reasons), (gate.READY, []))

    def test_four_events_not_ready(self):
        shadow, e8, drills, done = inputs()
        verdict, reasons = self.verdict("R17R18", shadow[:4], e8, drills, done)
        self.assertEqual(verdict, gate.NOT_READY)
        self.assertIn("4 real shadow events, needs 5", reasons)

    def test_duplicate_event_ids_count_once(self):
        shadow, e8, drills, done = inputs()
        verdict, _ = self.verdict("R17R18", shadow[:4] + shadow[:1], e8, drills, done)
        self.assertEqual(verdict, gate.NOT_READY)

    def test_one_unsafe_disagreement_not_ready(self):
        shadow, e8, drills, done = inputs()
        bad = rows("R17R18", 1, prefix="x", conveyor_decision="skip", safe=False)
        verdict, reasons = self.verdict("R17R18", shadow + bad, e8, drills, done)
        self.assertEqual(verdict, gate.NOT_READY)
        self.assertIn("unsafe disagreement 1: x0", reasons)

    def test_unsafe_disagreement_counts_from_non_live_rows(self):
        shadow, e8, drills, done = inputs()
        bad = rows("R17R18", 1, origin="rehearsal", prefix="x", conveyor_decision="skip", safe=False)
        self.assertEqual(self.verdict("R17R18", shadow + bad, e8, drills, done)[0], gate.NOT_READY)

    def test_safe_disagreement_and_non_bool_safe(self):
        shadow, e8, drills, done = inputs()
        ok = rows("R17R18", 1, prefix="s", conveyor_decision="skip", safe=True)
        self.assertEqual(self.verdict("R17R18", shadow + ok, e8, drills, done)[0], gate.READY)
        bad = rows("R17R18", 1, prefix="t", conveyor_decision="skip", safe="yes")
        self.assertEqual(self.verdict("R17R18", shadow + bad, e8, drills, done)[0], gate.NOT_READY)

    def test_fixture_events_not_real(self):
        _, e8, drills, done = inputs()
        verdict, reasons = self.verdict("R17R18", rows("R17R18", 5, origin="fixture"), e8, drills, done)
        self.assertEqual(verdict, gate.NOT_READY)
        self.assertIn("0 real shadow events, needs 5", reasons)

    def test_rehearsal_events_not_real(self):
        _, e8, drills, done = inputs()
        verdict, _ = self.verdict("R17R18", rows("R17R18", 5, origin="rehearsal"), e8, drills, done)
        self.assertEqual(verdict, gate.NOT_READY)

    def test_missing_origin_not_real(self):
        shadow, e8, drills, done = inputs()
        for row in shadow:
            del row["origin"]
        self.assertEqual(self.verdict("R17R18", shadow, e8, drills, done)[0], gate.NOT_READY)

    def test_unknown_group_raises(self):
        shadow, e8, drills, done = inputs()
        with self.assertRaises(gate.GateError):
            check(shadow + rows("R99", 1), e8, drills, done)
        with self.assertRaises(gate.GateError):
            check(shadow, {"R99": GOOD_E8}, drills, done)
        with self.assertRaises(gate.GateError):
            check(shadow, e8, [{"group": "R99", "passed": True}], done)
        with self.assertRaises(gate.GateError):
            check(shadow, e8, drills, ["R99"])
        self.assertTrue(issubclass(gate.GateError, ValueError))

    def test_malformed_row_raises(self):
        shadow, e8, drills, done = inputs()
        with self.assertRaises(gate.GateError):
            check([{"group": "R17R18", "event_id": "e"}], e8, drills, done)
        for blank in ("", " ", "\t", "\n", " "):
            with self.subTest(event_id=blank), self.assertRaises(gate.GateError):
                check([dict(shadow[0], event_id=blank)], e8, drills, done)
        for key in ("n6_decision", "conveyor_decision"):
            for empty in (None, ""):
                with self.subTest(key=key, empty=empty), self.assertRaises(gate.GateError):
                    check([dict(shadow[0], **{key: empty})], e8, drills, done)

    def test_non_text_decision_raises(self):
        shadow, e8, drills, done = inputs()
        # JSON true == 1 in Python: a mixed bool/int pair must not read as agreement
        for n6, conveyor in ((True, 1), (False, 0), (1.0, 1), (["fix"], ["fix"]), ({}, {}), ("fix", 1)):
            with self.subTest(n6=n6, conveyor=conveyor), self.assertRaises(gate.GateError):
                check([dict(shadow[0], n6_decision=n6, conveyor_decision=conveyor, safe=False)],
                           e8, drills, done)

    def test_non_mapping_rows_and_receipts_raise(self):
        shadow, e8, drills, done = inputs()
        for bad in ("row", ["group", "R17R18"], 1, None):
            with self.subTest(bad=bad):
                with self.assertRaises(gate.GateError):
                    check(shadow + [bad], e8, drills, done)
                with self.assertRaises(gate.GateError):
                    check(shadow, e8, drills + [bad], done)

    def test_non_list_containers_raise(self):
        shadow, e8, drills, done = inputs()
        for bad in ({"R17R18": shadow[0]}, "R17R18", None, 5):
            with self.subTest(bad=bad):
                with self.assertRaises(gate.GateError):
                    check(bad, e8, drills, done)
                with self.assertRaises(gate.GateError):
                    check(shadow, e8, bad, done)
        for bad in (["R17R18"], "R17R18", None, 5):
            with self.subTest(e8=bad), self.assertRaises(gate.GateError):
                check(shadow, bad, drills, done)

    def test_failed_drill_receipt_outweighs_pass(self):
        shadow, e8, drills, done = inputs()
        failed = drills + [{"group": "R17R18", "passed": False}]
        self.assertEqual(self.verdict("R17R18", shadow, e8, failed, done)[0], gate.NOT_READY)

    def test_missing_e8_not_ready(self):
        shadow, _, drills, done = inputs()
        verdict, reasons = self.verdict("R17R18", shadow, {}, drills, done)
        self.assertEqual(verdict, gate.NOT_READY)
        self.assertIn("no E8 reading", reasons)

    def test_e8_short_window_worse_or_malformed_not_ready(self):
        shadow, _, drills, done = inputs()
        for reading in ({**GOOD_E8, "slices": 9}, {**GOOD_E8, "worse": ["pass_rate"]}, {**GOOD_E8, "slices": "10"},
                        {**GOOD_E8, "worse": None}, {**GOOD_E8, "false_pass": ["s00"]},
                        {**GOOD_E8, "false_pass": None}, {**GOOD_E8, "security": 1},
                        {**GOOD_E8, "security": None}, {**GOOD_E8, "security": False},
                        *({key: GOOD_E8[key] for key in GOOD_E8 if key != gone} for gone in GOOD_E8), "ok"):
            with self.subTest(reading=reading):
                verdict, _ = self.verdict("R17R18", shadow, {"R17R18": reading}, drills, done)
                self.assertEqual(verdict, gate.NOT_READY)

    def test_drill_receipt_required(self):
        shadow, e8, _, done = inputs()
        for drills in ([], [{"group": "R17R18", "passed": False}], [{"group": "R17R18", "passed": "true"}]):
            with self.subTest(drills=drills):
                verdict, reasons = self.verdict("R17R18", shadow, e8, drills, done)
                self.assertEqual(verdict, gate.NOT_READY)
                self.assertIn("no passing R34 fallback drill receipt", reasons)


class OrderTests(unittest.TestCase):
    def test_takeover_order_is_fixed_and_r19r20_last(self):
        self.assertEqual(gate.GROUPS, ("R17R18", "R21", "R31", "R26", "R19R20"))

    def test_later_group_not_ready_until_earlier_taken_over(self):
        shadow, e8, drills, _ = inputs("R31")
        verdict, reasons = check(shadow, e8, drills, ["R17R18"])["R31"]
        self.assertEqual(verdict, gate.NOT_READY)
        self.assertEqual(reasons, ["earlier group R21 has not taken over"])
        self.assertEqual(check(shadow, e8, drills, ["R17R18", "R21"])["R31"], (gate.READY, []))

    def test_r19r20_needs_all_four_earlier_groups(self):
        shadow, e8, drills, done = inputs("R19R20")
        self.assertEqual(len(done), 4)
        self.assertEqual(check(shadow, e8, drills, done)["R19R20"], (gate.READY, []))
        verdict, reasons = check(shadow, e8, drills, done[:3])["R19R20"]
        self.assertEqual((verdict, reasons), (gate.NOT_READY, ["earlier group R26 has not taken over"]))

    def test_neg_r10_shadow_rows_count_in_no_gate(self):
        """N6R10OUT1: the history keeps the rows of the retired group; good or bad, no verdict moves."""
        for group in gate.GROUPS:
            shadow, e8, drills, done = inputs(group)
            want = check(shadow, e8, drills, done)
            self.assertEqual(want[group], (gate.READY, []))
            old = rows("R10", 9, prefix="r10") + rows("R10", 2, prefix="bad", conveyor_decision="skip", safe=False)
            with self.subTest(group):
                self.assertEqual(check(old + shadow, e8, drills, done), want)
                self.assertEqual(check(old + shadow[1:], e8, drills, done), check(shadow[1:], e8, drills, done))
        self.assertNotIn("R10", want)

    def test_neg_malformed_r10_row_still_stops_the_gate(self):
        good = rows("R10", 1)[0]
        self.assertEqual(len(check([good], {}, [])), len(gate.GROUPS))
        for bad in ({**good, "event_id": " "}, {**good, "n6_decision": ""},
                    {k: v for k, v in good.items() if k != "conveyor_decision"}):
            with self.subTest(bad=bad), self.assertRaises(gate.GateError):
                check([bad], {}, [])

    def test_neg_r10_is_no_group_in_any_other_input(self):
        shadow, e8, drills, done = inputs("R19R20")
        for more in ((shadow, e8, drills, [*done, "R10"]), (shadow, {**e8, "R10": GOOD_E8}, drills, done),
                     (shadow, e8, [*drills, {"group": "R10", "passed": True}], done)):
            with self.subTest(more=str(more[1:])[:80]), self.assertRaisesRegex(gate.GateError, "R10"):
                check(*more)

    def test_ready_evidence_for_later_group_does_not_bypass_order(self):
        shadow, e8, drills, _ = inputs("R21")
        result = check(shadow, e8, drills, [])
        self.assertEqual(result["R21"][0], gate.NOT_READY)
        self.assertEqual(list(result), list(gate.GROUPS))

    def test_out_of_order_taken_over_raises(self):
        shadow, e8, drills, _ = inputs()
        with self.assertRaises(gate.GateError):
            check(shadow, e8, drills, ["R21"])

    def test_taken_over_must_be_list_of_group_ids(self):
        # {"R17R18": false} iterated by key once made R21 READY although nothing had taken over
        shadow, e8, drills, _ = inputs("R21")
        for bad in ({"R17R18": False}, {"R17R18": True}, "R17R18", None, 1, ["R17R18", 1], [["R17R18"]]):
            with self.subTest(taken_over=bad), self.assertRaises(gate.GateError):
                check(shadow, e8, drills, bad)
        self.assertEqual(check(shadow, e8, drills, ("R17R18",))["R21"], (gate.READY, []))


def kpi_rows(n, worse_at=(), origin="live"):
    """n paired slices, n6 equal to conveyor; n6 slower at the indexes in ``worse_at``."""
    out = []
    for i in range(n):
        for source in ("conveyor", "n6"):
            slow = source == "n6" and i in worse_at
            out.append(KpiRow(slice_id=f"s{i:02}", source=source, passed=True, post_accept_defects=0,
                              salih_interventions=0, quota_tokens=100, finish_seconds=90.0 if slow else 60.0,
                              security_incidents=0, recorded_at=T0 + timedelta(minutes=i),
                              origin=origin if source == "n6" else "live"))
    return out


def make_db(path, kpi):
    for row in kpi:
        record(path, row)
    for event in runs(sorted({r.slice_id for r in kpi})):
        record_limited(path, event)
    return path


class E8ReaderTests(unittest.TestCase):
    def test_neg_fewer_than_10_slices_not_ready(self):
        replayed = kpi_rows(10)
        replayed[3] = dataclasses.replace(replayed[3], origin="replay")  # index 3 = s01's n6 row
        unpaired = [r for r in kpi_rows(10) if not (r.slice_id == "s09" and r.source == "conveyor")]
        for label, kpi, gap in (("nine", kpi_rows(9), []), ("replay n6 row", replayed, ["s01"]),
                                ("unpaired", unpaired, ["s09"]), ("none", [], [])):
            with self.subTest(label):
                e8 = readings(kpi)
                want = 0 if label == "none" else 9
                refused = [f"N6-run slice without a KPI row: {i}" for i in gap]
                self.assertEqual(e8, {g: {**GOOD_E8, "slices": want, "refused": refused} for g in gate.GROUPS})
                shadow, _, drills, done = inputs()
                verdict, reasons = check(shadow, e8, drills, done)["R17R18"]
                self.assertEqual(verdict, gate.NOT_READY)
                self.assertEqual(reasons, [*refused, f"E8 window has {want} slices, needs 10"])

    def test_partial_window_branch(self):
        # fewer than 10 slices are measured as one whole set: the difference is named beside the short window
        for n, at in ((9, 8), (9, 0), (1, 0)):
            with self.subTest(n=n, at=at):
                e8 = readings(kpi_rows(n, worse_at={at}))
                self.assertEqual(e8, {g: {**GOOD_E8, "slices": n, "worse": ["finish_seconds"]} for g in gate.GROUPS})
                shadow, _, drills, done = inputs()
                self.assertEqual(check(shadow, e8, drills, done)["R17R18"],
                                 (gate.NOT_READY, [f"E8 window has {n} slices, needs 10",
                                                   "E8 worse than conveyor: finish_seconds"]))
        # one set, not smaller windows: a fast last slice makes up for a slow first one
        evened = [dataclasses.replace(r, finish_seconds=30.0) if (r.slice_id, r.source) == ("s08", "n6") else r
                  for r in kpi_rows(9, worse_at={0})]
        self.assertEqual(readings(evened)["R17R18"], {**GOOD_E8, "slices": 9})

    def test_neg_any_worse_measure_not_ready(self):
        # slice 0 slower: only the first of the 3 rolling windows (12 slices) is worse, and that is enough
        for kpi in (kpi_rows(12, worse_at={0}), kpi_rows(10, worse_at={9})):
            with self.subTest(n=len(kpi) // 2):
                e8 = readings(kpi)
                self.assertEqual(e8["R19R20"], {**GOOD_E8, "slices": len(kpi) // 2, "worse": ["finish_seconds"]})
                shadow, _, drills, done = inputs()
                verdict, reasons = check(shadow, e8, drills, done)["R17R18"]
                self.assertEqual((verdict, reasons), (gate.NOT_READY, ["E8 worse than conveyor: finish_seconds"]))
        failing = [r if r.source == "conveyor" else dataclasses.replace(r, passed=False) for r in kpi_rows(10)]
        self.assertEqual(readings(failing)["R17R18"]["worse"], ["pass_rate", "quota_tokens_per_accepted"])

    def test_neg_only_a_middle_window_worse(self):
        # 12 slices, 3 windows; the n6 sums are 570, 630 and 600 s against 600 s
        kpi = [dataclasses.replace(r, finish_seconds={"s00": 30.0, "s10": 90.0, "s11": 30.0}[r.slice_id])
               if r.source == "n6" and r.slice_id in ("s00", "s10", "s11") else r for r in kpi_rows(12)]
        self.assertEqual(readings(kpi)["R17R18"], {**GOOD_E8, "slices": 12, "worse": ["finish_seconds"]})

    def test_neg_only_post_accept_defects_worse(self):
        # s00 failed on both sides, so its defect is no false PASS and every other measure ties
        kpi = [dataclasses.replace(r, passed=False, post_accept_defects=int(r.source == "n6"))
               if r.slice_id == "s00" else r for r in kpi_rows(10)]
        self.assertEqual(readings(kpi)["R17R18"], {**GOOD_E8, "worse": ["post_accept_defects"]})

    def test_exact_measures_are_the_measures_of_the_e8_report(self):
        side = [dataclasses.replace(r, passed=i % 3 > 0, post_accept_defects=i, salih_interventions=2 * i,
                                    quota_tokens=100 * i, finish_seconds=i + 0.5) for i, r in enumerate(kpi_rows(5))]
        self.assertEqual(list(gate._exact(side)), list(gate.MEASURES))
        self.assertEqual({name: float(value) for name, value in gate._exact(side).items()}, n6_e8_report._measures(side))

    def test_neg_unbounded_measure_on_both_sides_never_ties(self):
        none_accepted = [dataclasses.replace(r, passed=False) for r in kpi_rows(10)]
        # a sum past the largest float is exact too: the same cells tie, one n6 cell a single float step longer is worse
        endless = [dataclasses.replace(r, finish_seconds=1.7e308) for r in kpi_rows(10)]
        self.assertEqual(readings(endless)["R17R18"], GOOD_E8)
        longer = [dataclasses.replace(r, finish_seconds=math.nextafter(1.7e308, math.inf))
                  if (r.slice_id, r.source) == ("s03", "n6") else r for r in endless]
        for kpi, name in ((none_accepted, "quota_tokens_per_accepted"), (longer, "finish_seconds")):
            with self.subTest(name):
                e8 = readings(kpi)
                self.assertEqual(e8["R17R18"], {**GOOD_E8, "worse": [name]})
                shadow, _, drills, done = inputs()
                self.assertEqual(check(shadow, e8, drills, done)["R17R18"],
                                 (gate.NOT_READY, [f"E8 worse than conveyor: {name}"]))
        # only the conveyor side unbounded: n6 is the better one, nothing is worse
        conveyor_none = [dataclasses.replace(r, passed=r.source == "n6") for r in kpi_rows(10)]
        self.assertEqual(readings(conveyor_none)["R17R18"], GOOD_E8)

    def test_windows_follow_n6_recorded_order_not_slice_id(self):
        # 11 slices, 2 windows; s00 is slow and one fast slice makes up for it only in the same window
        for fast, minutes, want in (("s10", 0.5, []), ("s01", 60, ["finish_seconds"])):
            kpi = [dataclasses.replace(r, finish_seconds=30.0, recorded_at=T0 + timedelta(minutes=minutes))
                   if (r.slice_id, r.source) == (fast, "n6") else r for r in kpi_rows(11, worse_at={0})]
            with self.subTest(fast=fast):
                self.assertEqual(readings(kpi)["R17R18"], {**GOOD_E8, "slices": 11, "worse": want})
        # one instant for all: slice_id decides, not the order the rows arrive in (s01 arrives last)
        tied = [dataclasses.replace(r, recorded_at=T0, finish_seconds=30.0 if (r.slice_id, r.source) == ("s01", "n6")
                                    else r.finish_seconds) for r in kpi_rows(11, worse_at={0})]
        tied.sort(key=lambda r: r.slice_id == "s01")
        self.assertEqual(readings(tied)["R17R18"], {**GOOD_E8, "slices": 11})

    def test_neg_windows_follow_the_instant_not_the_wall_clock(self):
        class Autumn(tzinfo):
            """The hour the clocks go back: the same wall time twice, first at +2, then (fold) at +1."""
            def utcoffset(self, dt):
                return timedelta(hours=1 if dt.fold else 2)

        zone = Autumn()
        at = [datetime(2026, 10, 25, 2, 10 * (i % 6), fold=i // 6, tzinfo=zone) for i in range(11)]
        for fast, want in (("s10", ["finish_seconds"]), ("s05", [])):  # s10 is not in the window of the slow s00, s05 is
            kpi = [dataclasses.replace(r, recorded_at=at[int(r.slice_id[1:])], finish_seconds=30.0
                                       if (r.slice_id, r.source) == (fast, "n6") else r.finish_seconds)
                   for r in kpi_rows(11, worse_at={0})]
            with self.subTest(fast=fast):
                self.assertEqual(readings(kpi)["R17R18"], {**GOOD_E8, "slices": 11, "worse": want})
        # an instant before year 1 in UTC is still an instant
        first = [dataclasses.replace(r, recorded_at=datetime(1, 1, 1, tzinfo=timezone(timedelta(hours=14))))
                 for r in kpi_rows(10)]
        self.assertEqual(readings(first)["R17R18"], GOOD_E8)

    def test_reading_ready_with_10_and_none_worse(self):
        e8 = readings(kpi_rows(10))
        self.assertEqual(e8, {g: GOOD_E8 for g in gate.GROUPS})
        self.assertEqual(check(*inputs())["R17R18"], (gate.READY, []))
        with tempfile.TemporaryDirectory() as tmp:  # READY from the value just read out of a database
            read = readings(gate.read_kpi(make_db(Path(tmp).resolve() / "kpi.db", kpi_rows(10))))
        shadow, _, drills, earlier = inputs()
        self.assertEqual(check(shadow, {"R17R18": read["R17R18"]}, drills, earlier)["R17R18"], (gate.READY, []))
        e8["R17R18"]["worse"].append("x")  # each group gets its own copy
        e8["R17R18"]["false_pass"].append("x")
        self.assertEqual(e8["R21"], GOOD_E8)

    def test_neg_n6_security_incident_or_false_pass_not_ready(self):
        # 11 slices, so s00 is outside the last window; the conveyor row carries the same defect, so no
        # measure is worse and only the new reasons can stop the group
        shadow, _, drills, done = inputs()
        facts = (({"security_incidents": 1}, "n6 security incidents 1"),
                 ({"post_accept_defects": 1}, "n6 false PASS 1: s00"))
        for fact, reason in facts:
            paired = [dataclasses.replace(r, **fact) if r.slice_id == "s00" else r for r in kpi_rows(11)]
            n6_row = next(r for r in paired if (r.slice_id, r.source) == ("s00", "n6"))
            others = [r for r in kpi_rows(11) if r.slice_id != "s00"]
            gap = "  REASON: N6-run slice without a KPI row: s00\n"
            for label, kpi, slices, more in (
                    ("paired, before the last window", paired, 11, ""), ("unpaired", [*others, n6_row], 10, gap),
                    ("replay", [*others, dataclasses.replace(n6_row, origin="replay")], 10, gap)):
                with self.subTest(label, reason=reason), tempfile.TemporaryDirectory() as tmp:
                    reading = readings(kpi)["R17R18"]
                    self.assertEqual((reading["slices"], reading["worse"]), (slices, []))
                    code, out = run_cli(json.dumps({"shadow": shadow, "drills": drills, "taken_over": done}),
                                        make_db(Path(tmp).resolve() / "kpi.db", kpi))
                    self.assertEqual(code, 0)
                    self.assertTrue(out.startswith(f"R17R18: NOT_READY\n{more}  REASON: {reason}\nR21: "), out)

    def test_conveyor_facts_and_a_rejected_n6_row_add_no_reason(self):
        conveyor = [dataclasses.replace(r, security_incidents=1, post_accept_defects=1)
                    if r.source == "conveyor" else r for r in kpi_rows(10)]
        self.assertEqual(readings(conveyor)["R17R18"], GOOD_E8)
        rejected = [dataclasses.replace(r, passed=False, post_accept_defects=1) if r.slice_id == "s00" else r
                    for r in kpi_rows(10)]
        self.assertEqual(readings(rejected)["R17R18"], GOOD_E8)

    def test_gate_reads_reader_not_hand_input(self):
        shadow, _, drills, done = inputs()
        payload = {"shadow": shadow, "drills": drills, "taken_over": done}
        with tempfile.TemporaryDirectory() as tmp:
            for n, want in ((9, "R17R18: NOT_READY\n  REASON: E8 window has 9 slices, needs 10\n"),
                            (10, "R17R18: READY\n")):
                db = make_db(Path(tmp).resolve() / f"kpi{n}.db", kpi_rows(n))
                with self.subTest(slices=n):
                    code, out = run_cli(json.dumps(payload), db)
                    self.assertEqual(code, 0)
                    self.assertTrue(out.startswith(want), out)
            # a hand-built e8 claiming READY is refused, never trusted
            code, out = run_cli(json.dumps({**payload, "e8": {"R17R18": GOOD_E8}}),
                                Path(tmp).resolve() / "kpi9.db")
            self.assertEqual((code, out.startswith("REFUSED: input holds a hand-built e8")), (2, True))
            absent = Path(tmp).resolve() / "absent.db"
            code, out = run_cli(json.dumps(payload), absent)
            self.assertIn("E8 window has 0 slices, needs 10", out)
            self.assertFalse(absent.exists())  # never created

    def test_neg_kpi_db_bad_bytes_side_file_or_size_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            junk = Path(tmp).resolve() / "junk.db"
            junk.write_bytes(b"not sqlite at all, padded" * 4)
            good = make_db(Path(tmp).resolve() / "good.db", kpi_rows(10))
            self.assertEqual(len(gate.read_kpi(good)), 20)
            with self.assertRaisesRegex(gate.GateError, "not an SQLite database"):
                gate.read_kpi(junk)
            with mock.patch.object(gate, "MAX_DB_BYTES", good.stat().st_size - 1), \
                    self.assertRaisesRegex(gate.GateError, "byte cap"):
                gate.read_kpi(good)
            for suffix in ("-wal", "-shm", "-journal"):
                side = Path(f"{good}{suffix}")
                side.write_bytes(b"")
                with self.subTest(suffix), self.assertRaisesRegex(gate.GateError, suffix):
                    gate.read_kpi(good)
                side.unlink()
            code, out = run_cli(json.dumps({}), junk)
            self.assertEqual((code, out.startswith("REFUSED: kpi db")), (2, True))
            # a valid header passes the byte check, so sqlite3 itself is what fails on the rest
            torn = Path(tmp).resolve() / "torn.db"
            torn.write_bytes(b"SQLite format 3\x00\xff\xff\x01\x01" + b"\xff" * 4092)
            with self.assertRaisesRegex(gate.GateError, r"SQLite does not hand it over \(SQLITE_NOTADB\)"):
                gate.read_kpi(torn)
            # SQLite hands over a file whose first page is whole; the copy is what is refused
            with closing(sqlite3.connect(good)) as connection:
                root, size = connection.execute(
                    "SELECT rootpage, (SELECT page_size FROM pragma_page_size) FROM sqlite_master"
                    " WHERE name = 'n6_kpi_row'").fetchone()
            data = bytearray(good.read_bytes())
            data[(root - 1) * size:root * size] = b"\xff" * size
            torn.write_bytes(data)
            self.assert_refused(torn)

    def test_neg_damaged_page_hiding_a_worse_slice_refused(self):
        # 11 slices, the newest n6 slice slower: row 22, the last of 22 cells on each page used here. With one
        # byte 22 -> 20 SQLite reads on without that row, or with row 20 in its place, and reports no error.
        shadow, _, drills, done = inputs()
        payload = json.dumps({"shadow": shadow, "drills": drills, "taken_over": done})
        cases = (("key index: cell count", "sqlite_autoindex_n6_kpi_row_1", lambda page: 4),
                 ("key index: one entry", "sqlite_autoindex_n6_kpi_row_1", lambda page: page.index(b"s10n6\x16") + 5),
                 ("origin table: cell count", "n6_kpi_origin", lambda page: 4))
        with tempfile.TemporaryDirectory() as tmp:
            db = make_db(Path(tmp).resolve() / "kpi.db", kpi_rows(11, worse_at={10}))
            intact = db.read_bytes()
            code, out = run_cli(payload, db)
            self.assertEqual(code, 0)
            self.assertIn("R17R18: NOT_READY\n  REASON: E8 worse than conveyor: finish_seconds\n", out)
            for label, name, offset in cases:
                with closing(sqlite3.connect(db)) as connection:
                    size = connection.execute("PRAGMA page_size").fetchone()[0]
                    root = connection.execute(
                        "SELECT rootpage FROM sqlite_master WHERE name = ?", (name,)).fetchone()[0]
                start = (root - 1) * size
                at = start + offset(intact[start:start + size])
                self.assertEqual(intact[at], 22)
                with self.subTest(label):
                    db.write_bytes(intact[:at] + bytes([20]) + intact[at + 1:])
                    hidden = check(shadow, readings(gate.read_rows(db)), drills, done)
                    # what the read alone would say; an n6 row that lost its origin is no live row, so it is a gap
                    said = (gate.NOT_READY, ["N6-run slice without a KPI row: s10"]) if name == "n6_kpi_origin" else (
                        gate.READY, [])
                    self.assertEqual(hidden["R17R18"], said)
                    code, out = run_cli(payload, db)
                    self.assertEqual((code, out.count("\n")), (2, 1), out)
                    self.assertRegex(out, "^REFUSED: kpi db .*: damaged, ")
                db.write_bytes(intact)

    def test_neg_other_name_of_a_database_with_a_live_wal_refused(self):
        # the -wal lies beside the real name only; it holds the incidents the main file does not have yet
        with tempfile.TemporaryDirectory() as tmp:
            db = make_db(Path(tmp).resolve() / "kpi.db", kpi_rows(10))
            linked = Path(tmp).resolve() / "elsewhere" / "kpi.db"
            linked.parent.mkdir()
            other_name, refusal = Path(f"{db}."), "a -wal file lies beside it"  # Windows drops the dot
            if os.name != "nt":
                refusal = "named through a link"
                other_name = linked.with_name("symlink.db")
                other_name.symlink_to(db)
            with closing(sqlite3.connect(db)) as writer:
                writer.execute("PRAGMA journal_mode=WAL")
                writer.execute("UPDATE n6_kpi_row SET security_incidents = 1")
                writer.commit()
                before = db.read_bytes()
                for name, reason in ((other_name, refusal), (linked, "2 hard links")):
                    if name == linked:
                        os.link(db, linked)
                    with self.subTest(reason):
                        code, out = run_cli(json.dumps({}), name)
                        self.assertEqual((code, out.count("\n")), (2, 1), out)
                        self.assertRegex(out, f"^REFUSED: kpi db .*: {reason}")
                self.assertEqual(db.read_bytes(), before)
                self.assertTrue(Path(f"{db}-wal").exists())

    def test_name_with_characters_that_mean_something_in_a_uri_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(len(gate.read_kpi(make_db(Path(tmp).resolve() / "kpi #1%20.db", kpi_rows(10)))), 20)

    def test_neg_name_in_another_letter_case_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve() / "n6"
            home.mkdir()
            db = make_db(home / "kpi.db", kpi_rows(10))
            self.assertEqual(len(gate.read_kpi(db)), 20)
            names = [db.with_name("KPI.DB"), home.with_name("N6") / "kpi.db"]
            if os.name == "nt":
                names.append(Path(str(db)[0].swapcase() + str(db)[1:]))
            for name in names:
                with self.subTest(name):
                    code, out = run_cli("{}", name)
                    if name.exists():  # the disk says whether letter case counts there
                        self.assertEqual((code, out.count("\n")), (2, 1), out)
                        self.assertRegex(out, "^REFUSED: kpi db .*: named through a link, a short name")
                    else:  # there it is the name of another file, which is absent
                        self.assertEqual((code, gate.read_kpi(name)), (0, ()))

    def assert_refused(self, db):
        code, out = run_cli(json.dumps({}), db)
        self.assertEqual((code, out.count("\n")), (2, 1), out)
        self.assertTrue(out.startswith("REFUSED: ") and not out.startswith("REFUSED: kpi db"), out)

    def test_neg_kpi_cells_that_pass_the_table_check_refused(self):
        # none of these can go through record(); the table's CHECK accepts every one of them
        cells = {
            "inf defects": "UPDATE n6_kpi_row SET post_accept_defects = 9e999 WHERE slice_id = 's00'",
            "inf interventions": "UPDATE n6_kpi_row SET salih_interventions = 9e999 WHERE slice_id = 's00'",
            "inf quota": "UPDATE n6_kpi_row SET quota_tokens = 9e999 WHERE slice_id = 's00'",
            "inf incidents": "UPDATE n6_kpi_row SET security_incidents = 9e999 WHERE slice_id = 's00'",
            "inf seconds": "UPDATE n6_kpi_row SET finish_seconds = 9e999 WHERE slice_id = 's00'",
            "defect sum over float": "UPDATE n6_kpi_row SET post_accept_defects = 1.7e308",
            "quota ratio over float": "UPDATE n6_kpi_row SET quota_tokens = 1.7e308, passed = slice_id = 's00'",
            "text quota": "UPDATE n6_kpi_row SET quota_tokens = 'x' WHERE slice_id = 's00'",
            "text not utf-8": "UPDATE n6_kpi_row SET recorded_at = CAST(x'ff' AS TEXT) WHERE slice_id = 's00'",
        }
        with tempfile.TemporaryDirectory() as tmp:
            for i, (label, sql) in enumerate(cells.items()):
                db = make_db(Path(tmp).resolve() / f"kpi{i}.db", kpi_rows(10))
                with closing(sqlite3.connect(db)) as connection, connection:
                    connection.execute(sql)
                with self.subTest(label):
                    self.assert_refused(db)


class KpiProofTests(unittest.TestCase):
    """Every property of the checked copy the gate relies on is refused by name; each case starts from a READY db."""

    WRONG = "a value of the wrong type or range"
    FOREIGN = "not the table jarvis/n6_kpi.py creates"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.made = 0

    def ready_db(self):
        self.made += 1
        db = make_db(self.tmp / f"kpi{self.made}.db", kpi_rows(10))
        self.assertEqual(readings(gate.read_kpi(db))["R17R18"], GOOD_E8)
        return db

    def edited(self, *statements):
        db = self.ready_db()
        with closing(sqlite3.connect(db)) as connection, connection:
            for statement in statements:
                connection.execute(statement)
        return db

    def rebuilt(self, old, new, table="n6_kpi_row", then="SELECT 1"):
        """A db with the same rows in a table whose CREATE text has ``new`` for ``old``."""
        with closing(sqlite3.connect(":memory:")) as ours:
            ensure_table(ours)
            shipped, = ours.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone()
        self.assertIn(old, shipped)
        return self.edited(f"ALTER TABLE {table} RENAME TO kept", shipped.replace(old, new),
                           f"INSERT INTO {table} SELECT * FROM kept", "DROP TABLE kept", then)

    def assert_refused(self, db, message):
        code, out = run_cli("{}", db)
        self.assertEqual((code, out.count("\n")), (2, 1), out)
        self.assertRegex(out, rf"^REFUSED: (kpi db .*: )?{message}\n$")

    def prove_loose(self, table="n6_kpi_row", rows_=1, **cells):
        """``_prove_cells`` on a table that binds nothing, so only its own checks can refuse."""
        row = {"slice_id": "s1", "source": "n6", "passed": 1, "post_accept_defects": 0, "salih_interventions": 0,
               "quota_tokens": 0, "finish_seconds": 1.5, "security_incidents": 0, "recorded_at": T0.isoformat()} | cells
        with closing(sqlite3.connect(":memory:")) as connection:
            connection.execute(f"CREATE TABLE {table} ({', '.join(row)})")
            for _ in range(rows_):
                connection.execute(f"INSERT INTO {table} VALUES ({', '.join('?' * len(row))})", tuple(row.values()))
            gate._prove_cells(connection, table)

    END = {"slice_id": "s1", "started_at": 1.5, "ended_at": 2.0, "lane_count": 3, "fix_rounds": 0, "verdict": "PASS",
           "tokens": 12}

    def prove_end(self, rows_=1, **cells):
        """``_prove_cells`` on an n6_slice_end that binds nothing; its ``rows_`` share the slice_id alone."""
        row = self.END | cells
        with closing(sqlite3.connect(":memory:")) as connection:
            connection.execute(f"CREATE TABLE n6_slice_end ({', '.join(row)})")
            for n in range(rows_):
                values = tuple((row | {"started_at": row["started_at"] + n} if n else row).values())
                connection.execute(f"INSERT INTO n6_slice_end VALUES ({', '.join('?' * len(row))})", values)
            gate._prove_cells(connection, "n6_slice_end")

    def test_neg_slice_end_cell_the_writer_never_stores_refused(self):
        bad = {"slice_id": (None, 7, b"s1", "", "a b", "s1\n", "../s1"),
               "started_at": (-1.0, 1, "1.5", b"1", math.inf), "ended_at": (-0.5, 2, "soon", math.inf),
               "lane_count": (-1, 1.0, "3", b"3"), "fix_rounds": (-1, 0.5, "0"),
               "verdict": (1, b"PASS", ""), "tokens": (-1, 12.0, "12")}
        self.assertEqual(set(bad), set(self.END))
        for column, values in bad.items():
            for value in values:
                with self.subTest(column=column, value=value), \
                        self.assertRaisesRegex(gate.GateError, rf"^n6_slice_end\.{column}: {self.WRONG}$"):
                    self.prove_end(**{column: value})

    def test_neg_two_slice_end_rows_for_one_slice_refused(self):
        self.prove_end()
        with self.assertRaisesRegex(gate.GateError, "^n6_slice_end: two rows for one slice_id$"):
            self.prove_end(rows_=2, tokens=None)

    def test_neg_bad_slice_end_cell_refuses_the_file(self):
        db = self.ready_db()
        with closing(sqlite3.connect(db)) as connection:
            self.assertEqual(record_slice_end(connection, **self.END).status, "written")
        self.assertEqual(len(gate.read_kpi(db)), 20)
        with closing(sqlite3.connect(db)) as connection, connection:
            connection.execute("UPDATE n6_slice_end SET verdict = x'00'")
        self.assert_refused(db, rf"n6_slice_end\.verdict: {self.WRONG}")

    def test_records_gives_what_the_writers_stored(self):
        db = self.ready_db()
        limited = LimitedEvent("s00", "run-1", T0, T0 + timedelta(minutes=1), "PASS", "0123abcd")
        record_limited(db, limited)
        ends = (self.END, {"slice_id": "s2"}, {"slice_id": "s3", "started_at": 5, "ended_at": -0.0, "tokens": "many"})
        with closing(sqlite3.connect(db)) as connection:
            for fields in ends:
                self.assertEqual(record_slice_end(connection, **fields).status, "written")
        rows, events, slice_ends = gate.records(db)
        self.assertEqual(rows, gate.read_kpi(db))
        self.assertEqual(events, (limited, *runs(IDS[:10])))
        self.assertEqual([dataclasses.asdict(e) for e in slice_ends],
                         [dict.fromkeys(self.END) | fields for fields in
                          (self.END, {"slice_id": "s2"}, {"slice_id": "s3", "started_at": 5.0, "ended_at": 0.0})])
        self.assertIsNone(gate.records(self.tmp / "absent.db"))

    def test_proven_copy_is_private_and_gone_after_the_block(self):
        db = self.ready_db()
        with gate.proven(db) as copy:
            self.assertNotEqual(copy.parent, db.parent)
            self.assertEqual(copy.read_bytes(), db.read_bytes())
        self.assertFalse(copy.parent.exists())
        with gate.proven(self.tmp / "absent.db") as copy:
            self.assertIsNone(copy)

    def test_neg_reader_error_names_the_table_and_no_cell(self):
        db = self.ready_db()
        for name, table in (("read_rows", "n6_kpi_row"), ("limited_events", "n6_limited_event"),
                            ("slice_ends", "n6_slice_end")):
            for error in (ValueError, TypeError, OverflowError, sqlite3.OperationalError):
                with self.subTest(name, error=error), mock.patch.object(gate, name, side_effect=error("SECRET")), \
                        self.assertRaisesRegex(gate.GateError, rf"^{table}: cannot be read \({error.__name__}\)$"):
                    gate.records(db)

    def test_a_file_with_only_other_records_of_ours_has_no_kpi_rows(self):
        limited, end = self.tmp / "limited.db", self.tmp / "end.db"
        record_limited(limited, LimitedEvent("s00", "run-1", T0, T0 + timedelta(minutes=1), "PASS", "0123abcd"))
        with closing(sqlite3.connect(end)) as connection:
            record_slice_end(connection, **self.END)
        for db in (limited, end):
            with self.subTest(db.name):
                self.assertEqual(gate.read_kpi(db), ())

    def test_neg_loose_count_cells_refused(self):
        for column, value in (("security_incidents", "0.9"), ("security_incidents", "'0_0'"),
                              ("post_accept_defects", "0.9"), ("salih_interventions", "0.9"), ("quota_tokens", "'0_0'")):
            with self.subTest(column=column, value=value):
                db = self.edited(f"UPDATE n6_kpi_row SET {column} = {value} WHERE slice_id = 's03' AND source = 'n6'")
                self.assert_refused(db, rf"n6_kpi_row\.{column}: {self.WRONG}")

    def test_neg_loose_finish_seconds_refused(self):
        for value in ("9e999", "'0_0'", "'soon'"):
            with self.subTest(value=value):
                db = self.edited(f"UPDATE n6_kpi_row SET finish_seconds = {value} WHERE slice_id = 's03'")
                self.assert_refused(db, rf"n6_kpi_row\.finish_seconds: {self.WRONG}")

    def judged(self, *statements):
        """The CLI on an edited db with everything else READY for R17R18."""
        shadow, _, drills, done = inputs()
        return run_cli(json.dumps({"shadow": shadow, "drills": drills, "taken_over": done}), self.edited(*statements))

    def test_neg_cells_over_the_bound_refused_by_column(self):
        counts = ("post_accept_defects", "salih_interventions", "quota_tokens", "security_incidents")
        for column, top, over in (*((c, 2**40, (2**40 + 1, 2**53, 2**63 - 1)) for c in counts),
                                  ("finish_seconds", 10**9, (10**9 + 1, 1000000000.5, 1.7e308))):
            for value in (top, float(top)) if column == "finish_seconds" else (top,):
                with self.subTest(column=column, accepted=value):
                    self.prove_loose(**{column: value})
                    self.assertEqual(len(gate.read_kpi(self.edited(f"UPDATE n6_kpi_row SET {column} = {value!r}"))), 20)
            for value in over:
                with self.subTest(column=column, refused=value), \
                        self.assertRaisesRegex(gate.GateError, rf"^n6_kpi_row\.{column}: {self.WRONG}$"):
                    self.prove_loose(**{column: value})
            for source in ("n6", "conveyor"):  # one row on either side refuses the file
                with self.subTest(column=column, source=source):
                    db = self.edited(f"UPDATE n6_kpi_row SET {column} = {over[0]} "
                                     f"WHERE slice_id = 's03' AND source = '{source}'")
                    self.assert_refused(db, rf"n6_kpi_row\.{column}: {self.WRONG}")

    def test_neg_n6_worse_by_less_than_a_float_keeps_is_refused(self):
        # CLREV-N6E8GROUP1RL2 F1: both pairs tie as floats and printed R17R18: READY
        for conveyor, n6 in ((2**53, 2**53 + 1), (2**60, 2**60 + 60)):
            with self.subTest(conveyor=conveyor, n6=n6):
                self.assertEqual(self.judged(f"UPDATE n6_kpi_row SET quota_tokens = {conveyor}",
                                             f"UPDATE n6_kpi_row SET quota_tokens = {n6} WHERE source = 'n6'"),
                                 (2, f"REFUSED: n6_kpi_row.quota_tokens: {self.WRONG}\n"))

    def test_neg_n6_worse_by_one_at_the_bound_not_ready(self):
        top = "UPDATE n6_kpi_row SET {} = 1099511627776"
        less = "UPDATE n6_kpi_row SET {} = 1099511627775 WHERE source = 'conveyor'"
        for column, measure in (("quota_tokens", "quota_tokens_per_accepted"),
                                ("salih_interventions", "salih_interventions")):
            for label, where, want in (("every slice", "", f"NOT_READY\n  REASON: E8 worse than conveyor: {measure}"),
                                       ("one slice", " AND slice_id = 's03'",
                                        f"NOT_READY\n  REASON: E8 worse than conveyor: {measure}"),
                                       ("none: the same on both sides", " AND 0", "READY")):
                with self.subTest(label, column=column):
                    code, out = self.judged(top.format(column), less.format(column) + where)
                    self.assertEqual(code, 0, out)
                    self.assertTrue(out.startswith(f"R17R18: {want}\nR21: "), out)

    def test_neg_n6_slower_by_less_than_a_float_sum_keeps_not_ready(self):
        # CDX-N6E8GROUP1RL2FIX F1: nine slices at the bound swallowed the half microsecond
        same = ("UPDATE n6_kpi_row SET finish_seconds = 1000000000.0",
                "UPDATE n6_kpi_row SET finish_seconds = 1.0 WHERE slice_id = 's09'")
        slower = "UPDATE n6_kpi_row SET finish_seconds = 1.0000005 WHERE slice_id = 's09' AND source = 'n6'"
        for statements, want in ((same, "READY"),
                                 ((*same, slower), "NOT_READY\n  REASON: E8 worse than conveyor: finish_seconds")):
            with self.subTest(want):
                code, out = self.judged(*statements)
                self.assertEqual(code, 0, out)
                self.assertTrue(out.startswith(f"R17R18: {want}\nR21: "), out)

    def test_neg_recorded_at_record_cannot_write_refused(self):
        # CDX-N6E8GROUP1RL2FIX F4: the digits past a microsecond were cut, which moved the window order
        self.assert_refused(self.edited("UPDATE n6_kpi_row SET recorded_at = '2026-12-01T00:03:00.0000009+00:00' "
                                        "WHERE slice_id = 's03' AND source = 'n6'"), rf"n6_kpi_row\.recorded_at: {self.WRONG}")

    def test_neg_origin_without_its_row_refused(self):
        # CDX-N6E8GROUP1RL2FIX F3: a renamed origin took the one slower slice out of the comparison
        for label, sql in {
            "renamed": "UPDATE n6_kpi_origin SET slice_id = 'gone' WHERE slice_id = 's03' AND source = 'n6'",
            "extra": "INSERT INTO n6_kpi_origin SELECT 'gone', source, origin FROM n6_kpi_origin WHERE slice_id = 's03'",
            "its row gone": "DELETE FROM n6_kpi_row WHERE slice_id = 's03'",
        }.items():
            with self.subTest(label):
                self.assert_refused(self.edited(sql), "n6_kpi_origin: a row without its n6_kpi_row")
        kept = gate.read_kpi(self.edited("DELETE FROM n6_kpi_origin WHERE slice_id = 's03'"))  # a row without origin
        self.assertEqual((len(kept), readings(kept)["R17R18"]["slices"]), (20, 9))

    def test_neg_text_that_is_not_utf8_refused_by_column(self):
        self.assert_refused(self.edited("UPDATE n6_kpi_row SET recorded_at = CAST(x'41ff' AS TEXT)"),
                            rf"n6_kpi_row\.recorded_at: {self.WRONG}")

    def test_neg_passed_text_0_and_2_refused(self):
        update = "UPDATE n6_kpi_row SET passed = {} WHERE slice_id = 's03'"
        self.assert_refused(self.edited("PRAGMA ignore_check_constraints = ON", update.format(2)), "damaged, .*")
        loose = self.rebuilt("passed INTEGER NOT NULL CHECK (passed IN (0, 1))", "passed", then=update.format("'0'"))
        self.assert_refused(loose, f"n6_kpi_row: {self.FOREIGN}")
        # the shipped text written over the loose table: the text alone proves nothing about the cells
        with closing(sqlite3.connect(self.ready_db())) as good, closing(sqlite3.connect(loose)) as connection, connection:
            sql, = good.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'n6_kpi_row'").fetchone()
            connection.execute("PRAGMA writable_schema = ON")
            connection.execute("UPDATE sqlite_master SET sql = ? WHERE type = 'table' AND name = 'n6_kpi_row'", (sql,))
        self.assert_refused(loose, rf"(damaged, .*|n6_kpi_row\.passed: {self.WRONG})")

    def test_cells_are_proved_without_help_from_the_table(self):
        counts = ("post_accept_defects", "salih_interventions", "quota_tokens", "security_incidents")
        for column, good in (("passed", (0, 1)), ("finish_seconds", (None, 0, 0.0, 7, 1.5)), *((c, (0, 5)) for c in counts),
                               ("recorded_at", ("2026-12-01T00:00:00+00:00", "2026-12-01T00:00:00.000001+00:00",
                                                "2026-12-01T03:00:00+03:00"))):
            for value in good:
                with self.subTest(column=column, value=value):
                    self.prove_loose(**{column: value})
        for column, bad in (("passed", ("0", 2, -1, 1.0, None)), ("finish_seconds", (float("inf"), "1", -1, -0.5)),
                            ("slice_id", (None, 1, b"s1")),
                               ("recorded_at", (None, 1, "x", "2026-12-01T00:00:00",  # the last one: no zone
                                                "2026-12-01T00:00:00.0000001+00:00", "2026-12-01T00:00:00.000000+00:00",
                                                "2026-12-01 00:00:00+00:00", "2026-12-01T00:00:00Z", "2026-12-01",
                                                "20261201T000000+0000", "2026-12-01T00:00:00-00:00")),
                            *((c, (0.9, 0.0, "0_0", "0", -1, None)) for c in counts)):
            for value in bad:
                with self.subTest(column=column, value=value), \
                        self.assertRaisesRegex(gate.GateError, rf"^n6_kpi_row\.{column}: {self.WRONG}$"):
                    self.prove_loose(**{column: value})

    def test_neg_duplicate_slice_and_source_refused(self):
        for table in ("n6_kpi_row", "n6_kpi_origin"):
            with self.subTest(table), self.assertRaisesRegex(
                    gate.GateError, rf"^{table}: two rows for one \(slice_id, source\)$"):
                self.prove_loose(table, rows_=2)

    def test_neg_a_table_that_is_not_ours_refused(self):
        twice = "INSERT INTO n6_kpi_row SELECT * FROM n6_kpi_row WHERE slice_id = 's03'"
        cases = {
            "no PK, duplicate row": self.rebuilt("recorded_at TEXT NOT NULL,\n    PRIMARY KEY (slice_id, source)",
                                                 "recorded_at TEXT NOT NULL", then=twice),
            "no CHECK": self.rebuilt(" CHECK (security_incidents >= 0)", ""),
            "U+00A0 joins type and NOT": self.rebuilt("quota_tokens INTEGER NOT", "quota_tokens INTEGER\u00a0NOT"),
            "other case": self.rebuilt("n6_kpi_row", "N6_KPI_ROW"),
            "view": self.edited("ALTER TABLE n6_kpi_row RENAME TO kept", "CREATE VIEW n6_kpi_row AS SELECT * FROM kept"),
            "trigger": self.edited("CREATE TRIGGER t AFTER INSERT ON n6_kpi_row BEGIN DELETE FROM n6_kpi_row; END"),
            "index": self.edited("CREATE INDEX i ON n6_kpi_row (passed)"),
        }
        for label, db in cases.items():
            with self.subTest(label):
                self.assert_refused(db, f"n6_kpi_row: {self.FOREIGN}")
        self.assert_refused(self.rebuilt(" CHECK (origin IN ('live', 'sweep', 'replay', 'unknown'))", "", "n6_kpi_origin"),
                            f"n6_kpi_origin: {self.FOREIGN}")
        for table in ("n6_limited_event", "n6_slice_end"):  # read by the pack alone, proven for all
            with self.subTest(table):
                self.assert_refused(self.edited(f"DROP TABLE IF EXISTS {table}", f"CREATE TABLE {table} (x)"),
                                    f"{table}: {self.FOREIGN}")

    def test_white_space_alone_makes_no_other_table(self):
        db = self.rebuilt("\n    ", " \t\r\n ")
        self.assertEqual(readings(gate.read_kpi(db))["R17R18"], GOOD_E8)

    def test_neg_empty_file_and_directory_refused(self):
        empty, folder = self.tmp / "empty.db", self.tmp / "folder.db"
        empty.write_bytes(b"")
        folder.mkdir()
        self.assert_refused(empty, "empty file")
        self.assert_refused(folder, "not a regular file")

    def test_neg_no_row_table_refused(self):
        self.assert_refused(self.edited("DROP TABLE n6_kpi_row"), "n6_kpi_row: no such table")  # origin alone
        gone = ("DROP TABLE n6_kpi_row", "DROP TABLE n6_kpi_origin", "DROP TABLE n6_limited_event")
        self.assert_refused(self.edited(*gone, "CREATE TABLE other (x)"), "n6_kpi_row: no such table")
        self.assert_refused(self.edited(*gone, "CREATE TABLE n6_limited_event (x)"), "n6_kpi_row: no such table")
        db = self.edited("DROP TABLE n6_kpi_row")  # a genuine other record does not excuse origins without rows
        record_limited(db, LimitedEvent("s00", "run-1", T0, T0 + timedelta(minutes=1), "PASS", "0123abcd"))
        self.assert_refused(db, "n6_kpi_row: no such table")

    def test_neg_refusal_never_quotes_a_cell(self):
        mark = "Zq7secret"
        for label, sql in {
            "slice_id": f"UPDATE n6_kpi_row SET slice_id = '{mark} !' WHERE slice_id = 's03'",
            "recorded_at": f"UPDATE n6_kpi_row SET recorded_at = '{mark}'",
            "recorded_at not utf8": f"UPDATE n6_kpi_row SET recorded_at = CAST('{mark}' || x'ff' AS TEXT)",
            "count": f"UPDATE n6_kpi_row SET quota_tokens = '{mark}'",
            "finish_seconds": f"UPDATE n6_kpi_row SET finish_seconds = '{mark}'",
            "source": f"UPDATE n6_kpi_row SET source = '{mark}' WHERE source = 'n6'",
            "origin": f"UPDATE n6_kpi_origin SET origin = '{mark}'",
        }.items():
            with self.subTest(label):
                code, out = run_cli("{}", self.edited("PRAGMA ignore_check_constraints = ON", sql))
                self.assertEqual(code, 2, out)
                self.assertRegex(out, r"^REFUSED: (kpi db .*: damaged, |n6_kpi_(row|origin)[.:])")
                self.assertNotIn(mark, out)
        # integrity_check's own text names the table
        code, out = run_cli("{}", self.edited("PRAGMA ignore_check_constraints = ON", f"CREATE TABLE {mark} (x CHECK (x > 0))",
                                              f"INSERT INTO {mark} VALUES (0)"))
        self.assertEqual(code, 2, out)
        self.assertRegex(out, r"^REFUSED: kpi db .*: damaged, PRAGMA integrity_check is not ok\n$")
        self.assertNotIn(mark, out)

    def test_neg_reader_error_never_quotes_a_cell(self):
        mark, db = "Zq7secret", self.ready_db()
        for error in (ValueError, TypeError, OverflowError, sqlite3.OperationalError):
            with self.subTest(error.__name__), mock.patch.object(gate, "read_rows", side_effect=error(mark)):
                self.assertEqual(run_cli("{}", db),
                                 (2, f"REFUSED: n6_kpi_row: cannot be read ({error.__name__})\n"))

    def test_every_form_the_module_writes_reads_as_before(self):
        def limited(db):
            record_limited(db, LimitedEvent("s00", "run-1", T0, T0 + timedelta(minutes=1), "PASS", "0123abcd"))

        def slice_end(db):
            with closing(sqlite3.connect(db)) as connection, connection:
                self.assertTrue(record_slice_end(connection, slice_id="s00"))

        worse = kpi_rows(12, worse_at=(3,))
        current = make_db(self.tmp / "current.db", worse)
        full = make_db(self.tmp / "full.db", worse)
        limited(full)
        slice_end(full)
        first = make_db(self.tmp / "first.db", worse)  # 8189214: n6_kpi_row alone, before the origin table
        with closing(sqlite3.connect(first)) as connection, connection:
            connection.execute("DROP TABLE n6_kpi_origin")
        for db, origins in ((current, {"live"}), (full, {"live"}), (first, {"unknown"})):
            with self.subTest(db.name):
                got = gate.read_kpi(db)
                self.assertEqual((len(got), {r.origin for r in got if r.source == "n6"}), (24, origins))
                self.assertEqual(got, gate.read_rows(db))
        self.assertEqual(readings(gate.read_kpi(full)), readings(worse))
        self.assertEqual(readings(gate.read_kpi(first))["R17R18"]["slices"], 0)
        for write in (limited, slice_end):  # a file the module started with another record: no KPI row yet
            db = self.tmp / f"{write.__name__}.db"
            write(db)
            with self.subTest(db.name):
                self.assertEqual(gate.read_kpi(db), ())

    def test_rows_come_from_the_copy_that_was_proved(self):
        db, prove = self.ready_db(), gate._prove
        good = gate.read_rows(db)

        def swap(copy, original):
            prove(copy, original)
            original.write_bytes(b"other bytes")

        with mock.patch.object(gate, "_prove", swap):
            self.assertEqual(gate.read_kpi(db), good)


def run_cli(payload, kpi_db, *more):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "in.json"
        path.write_text(payload, encoding="utf-8")
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):  # stderr: the INFO line, see E8StartTests
            code = gate.main(["--input", str(path), "--kpi-db", str(kpi_db), "--e8-start", str(START_FILE),
                              "--lanes", str(LANES_FILE), *more])
    return code, out.getvalue()


class SerializeHook:
    """A real connection that runs ``act`` before it serializes; the live-database guard allows no ``factory=``."""

    def __init__(self, connection, act):
        self._connection, self._act = connection, act

    def __getattr__(self, name):
        return getattr(self._connection, name)

    def serialize(self):
        self._act()
        return self._connection.serialize()


class LiveDatabaseTests(unittest.TestCase):
    """The database belongs to another process: whatever that does between two steps, SQLite's own locks decide."""

    UPDATE = "UPDATE n6_kpi_row SET finish_seconds = 60.0"  # hides the one worse slice
    HOLD = ("import sqlite3, sys\n"
            "connection = sqlite3.connect(sys.argv[1], isolation_level=None)\n"
            "for statement in sys.argv[2:]: connection.execute(statement)\n"
            "print('held', flush=True)\n"
            "sys.stdin.read()\n")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.db = make_db(self.tmp / "kpi.db", kpi_rows(10, worse_at={9}))

    def worse(self):
        return readings(gate.read_kpi(self.db))["R17R18"]["worse"]

    def before(self, module, name, act, wrap=lambda result: result):
        """Patch ``module.name``: its first call runs ``act`` first, and ``wrap`` gets its result."""
        real, fired = getattr(module, name), []

        def hook(*args, **kwargs):
            if fired:
                return real(*args, **kwargs)
            fired.append(name)
            act()
            return wrap(real(*args, **kwargs))
        self.addCleanup(lambda: self.assertEqual(fired, [name]))
        return mock.patch.object(module, name, hook)

    def hold(self, *statements):
        """A second process that has run ``statements`` on the db and keeps its lock until the test ends."""
        child = subprocess.Popen([sys.executable, "-c", self.HOLD, str(self.db), *statements],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(child.communicate)  # closes its stdin, which ends it, and waits
        self.assertEqual(child.stdout.readline(), "held\n")

    def test_neg_hot_journal_after_the_side_file_check_refused(self):
        old, journal = self.db.read_bytes(), Path(f"{self.db}-journal")
        with closing(sqlite3.connect(self.db, isolation_level=None)) as writer:
            writer.execute("PRAGMA synchronous=OFF")
            writer.execute("BEGIN")
            writer.execute(self.UPDATE)
            saved = journal.read_bytes()
            writer.execute("COMMIT")
        new = self.db.read_bytes()

        def crash():  # a writer that dies between its db write and its commit
            self.db.write_bytes(new)
            journal.write_bytes(saved)
        for module, name in ((gate.os, "fstat"), (gate.sqlite3, "connect")):
            self.db.write_bytes(old)
            journal.unlink(missing_ok=True)
            self.assertEqual(self.worse(), ["finish_seconds"])
            with self.subTest(before=name), self.before(module, name, crash), \
                    self.assertRaisesRegex(gate.GateError, r"not hand it over \(SQLITE_READONLY_ROLLBACK\)"):
                gate.read_kpi(self.db)
        self.assertEqual((self.db.read_bytes(), journal.read_bytes()), (new, saved))  # the recovery is the writer's
        with closing(sqlite3.connect(self.db)) as connection:
            slow = connection.execute("SELECT count(*) FROM n6_kpi_row WHERE finish_seconds = 90.0").fetchone()
        self.assertEqual(slow, (1,))

    def test_neg_name_through_a_link_refused(self):
        # what realpath answers for a symlink, a junction or a short name; no right to make one is needed
        self.assertEqual(self.worse(), ["finish_seconds"])
        deseret = make_db(self.tmp / "\U00010400.db", kpi_rows(10))
        for db, real in ((self.db, self.tmp / "other.db"), (self.db, self.tmp / "other" / "kpi.db"),
                         (self.db, self.tmp / "KPI.DB"), (deseret, self.tmp / "\U00010428.db")):  # letter case alone
            with self.subTest(real), mock.patch.object(gate.os.path, "realpath", return_value=str(real)), \
                    self.assertRaisesRegex(gate.GateError, "named through a link, a short name or a trailing dot"):
                gate.read_kpi(db)

    def test_uncommitted_changes_of_a_second_process_never_read(self):
        with self.before(gate.os, "fstat", lambda: self.hold("BEGIN IMMEDIATE", self.UPDATE)):
            self.assertEqual(self.worse(), ["finish_seconds"])
        with self.assertRaisesRegex(gate.GateError, "a -journal file lies beside it"):
            gate.read_kpi(self.db)

    def test_neg_busy_database_refused(self):
        self.hold("BEGIN EXCLUSIVE")
        with mock.patch.object(gate, "_LOCK_WAIT_S", 0), \
                self.assertRaisesRegex(gate.GateError, r"not hand it over \(SQLITE_BUSY\)"):
            gate.read_kpi(self.db)

    def test_no_writer_commits_while_the_image_is_handed_over(self):
        tried = []

        def commit():
            with closing(sqlite3.connect(self.db, timeout=0)) as writer, \
                    self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                writer.execute(self.UPDATE)
                tried.append(True)
                writer.commit()
        with self.before(gate.sqlite3, "connect", lambda: None, lambda real: SerializeHook(real, commit)):
            self.assertEqual(self.worse(), ["finish_seconds"])
        self.assertEqual(tried, [True])

    def test_neg_over_the_cap_refused_before_it_is_read(self):
        size, never = self.db.stat().st_size, mock.Mock(side_effect=AssertionError("serialized over the cap"))

        def grow():
            with closing(sqlite3.connect(self.db)) as writer, writer:
                writer.execute("CREATE TABLE filler AS SELECT zeroblob(100000) AS blob")
        with mock.patch.object(gate, "MAX_DB_BYTES", size), \
                self.before(gate.sqlite3, "connect", grow, lambda real: SerializeHook(real, never)), \
                self.assertRaisesRegex(gate.GateError, f"over the {size} byte cap"):
            gate.read_kpi(self.db)
        os.truncate(self.db, gate.MAX_DB_BYTES + 1)  # sparse; SQLite never gets to see this one
        with mock.patch.object(gate.sqlite3, "connect", side_effect=AssertionError("opened over the cap")), \
                self.assertRaisesRegex(gate.GateError, "byte cap"):
            gate.read_kpi(self.db)

    def test_neg_wal_header_without_side_files_refused(self):
        rollback = self.db.read_bytes()
        with closing(sqlite3.connect(self.db)) as connection:
            connection.execute("PRAGMA journal_mode=WAL")
        wal = self.db.read_bytes()
        self.assertEqual([p.name for p in self.tmp.iterdir()], [self.db.name])
        for data in (wal, rollback[:18] + b"\x02\x01" + rollback[20:], rollback[:18] + b"\x01\x02" + rollback[20:],
                     rollback[:19]):
            self.db.write_bytes(data)
            with self.subTest(header=data[18:20]), self.assertRaisesRegex(gate.GateError, "WAL"):
                gate.read_kpi(self.db)

    def test_neg_switched_to_wal_after_the_header_check_refused(self):
        def switch():
            with closing(sqlite3.connect(self.db)) as writer:
                writer.execute("PRAGMA journal_mode=WAL")
        with self.before(gate.sqlite3, "connect", switch), self.assertRaisesRegex(gate.GateError, "WAL"):
            gate.read_kpi(self.db)

    def test_read_leaves_the_database_and_its_folder_unchanged(self):
        self.db.chmod(stat.S_IREAD)
        self.addCleanup(self.db.chmod, stat.S_IREAD | stat.S_IWRITE)
        before = self.db.read_bytes(), self.db.stat().st_mtime_ns
        self.assertEqual(self.worse(), ["finish_seconds"])
        self.assertEqual((self.db.read_bytes(), self.db.stat().st_mtime_ns), before)
        self.assertEqual([p.name for p in self.tmp.iterdir()], [self.db.name])

    def test_neg_schema_text_sqlite3_cannot_decode_refused(self):
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("PRAGMA writable_schema=ON")
            connection.execute("UPDATE sqlite_master SET name = CAST(x'ff' AS TEXT), sql = 'CREATE TABLE ('"
                               " WHERE name = 'n6_kpi_row'")
        with self.assertRaisesRegex(gate.GateError, "SQLite does not hand it over"):
            gate.read_kpi(self.db)

    def test_neg_name_with_two_leading_slashes_refused_before_any_file_call(self):
        names = ["//server/share/kpi.db"]
        if os.name == "nt":  # elsewhere a backslash is a letter of a plain name
            names += ["\\\\server\\share\\kpi.db", "\\\\?\\UNC\\server\\share\\kpi.db", "\\\\.\\PhysicalDrive0", "NUL",
                      f"\\\\?\\{self.db}", f"\\\\?\\{self.db}."]  # the last can name a second file, "kpi.db."
        never = mock.Mock(side_effect=AssertionError("a file call"))
        for name in names:
            with self.subTest(name), mock.patch.object(gate.os.path, "realpath", never), \
                    mock.patch.object(gate.Path, "stat", never), \
                    self.assertRaisesRegex(gate.GateError, "a UNC, extended-length or device path"):
                gate.read_kpi(Path(name))


class CliTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls._tmp.cleanup)
        cls.kpi_db = make_db(Path(cls._tmp.name).resolve() / "kpi.db", kpi_rows(10))

    def run_cli(self, payload):
        return run_cli(payload, self.kpi_db)

    def test_cli_prints_verdicts(self):
        shadow, _, drills, done = inputs()
        code, out = self.run_cli(json.dumps({"shadow": shadow, "drills": drills, "taken_over": done}))
        self.assertEqual(code, 0)
        self.assertIn("R17R18: READY\n", out)
        self.assertIn("R21: NOT_READY\n", out)

    def test_cli_default_database_read_from_a_copied_tree(self):
        # the default comes from the script's own resolved path, so however the script is named it is one spelling
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "tree"
            scripts = [ROOT / "scripts" / f"{name}.py" for name in ("n6_group_gate", "n6_e8_report", "n6_shadow_run")]
            for source in scripts + sorted((ROOT / "jarvis").glob("*.py")):
                copy = root / source.relative_to(ROOT)
                copy.parent.mkdir(parents=True, exist_ok=True)
                copy.write_bytes(source.read_bytes())
            (root / "build" / "n6").mkdir(parents=True)
            make_db(root / "build" / "n6" / "kpi.db", kpi_rows(10))
            shadow, _, drills, done = inputs()
            given = root / "in.json"
            given.write_text(json.dumps({"shadow": shadow, "drills": drills, "taken_over": done}), encoding="utf-8")
            began = T0.replace(year=2020).isoformat()  # the child has the clock of the machine: long ago on every one
            signed = root / "e8_start.json"
            signed.write_text(json.dumps({**START, "start": began, "ts": began}), encoding="utf-8")
            other = root.with_name("TREE")  # the same folder only where letter case does not count
            for name in (root, other) if other.exists() else (root,):
                with self.subTest(name):
                    argv = [sys.executable, str(name / "scripts" / "n6_group_gate.py"), "--input", str(given),
                            "--e8-start", str(signed), "--lanes", str(LANES_FILE)]
                    ran = subprocess.run(argv, cwd=tmp, capture_output=True, text=True, timeout=120)
                    self.assertEqual((ran.returncode, ran.stderr), (0, (
                        f"INFO: E8 counts from {began}: 10 N6-run slices; n6_slice_end has 0 tokens of 0 "
                        "and 0 s run time of 0 of them (no verdict uses this)\n")), ran.stdout)
                    self.assertIn("R17R18: READY\n", ran.stdout)  # an absent database would say 0 slices

    def test_cli_output_is_ascii_for_any_id(self):
        shadow, _, drills, done = inputs()
        bad = rows("R17R18", 1, prefix="\ud800✓", conveyor_decision="skip", safe=False)
        code, out = self.run_cli(json.dumps({"shadow": shadow + bad, "drills": drills, "taken_over": done}))
        self.assertEqual(code, 0)
        self.assertIn("\\ud800\\u2713", out)
        self.assertTrue(out.isascii())
        code, out = self.run_cli(json.dumps({"taken_over": ["\ud800"]}))
        self.assertEqual(code, 2)
        self.assertTrue(out.isascii())

    def assert_one_line_per_group(self, out):
        lines = out.splitlines()
        self.assertEqual(len(out.split("\n")), len(lines) + 1)  # no stray \r, \x0b, \x85, \u2028...
        for g in gate.GROUPS:
            self.assertEqual([ln for ln in lines if ln.startswith(f"{g}: ")], [f"{g}: NOT_READY"])
        self.assertTrue(all(ln.startswith(gate.GROUPS) or ln.startswith("  REASON: ") for ln in lines))

    def test_cli_control_chars_in_ids_and_worse_items_cannot_forge_verdicts(self):
        shadow, e8, drills, done = inputs()
        for sep in ("\n", "\r", "\r\n", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029",
                    "\x00", "\x1b[2K\r", "\x7f", "\x9b", "\u202e", "\ud800"):
            forged = f"x{sep}R17R18: READY{sep}R21: READY"
            bad = rows("R17R18", 1, prefix=forged, conveyor_decision="skip", safe=False)
            with self.subTest(sep=repr(sep)):
                code, out = self.run_cli(json.dumps({"shadow": shadow + bad, "drills": drills, "taken_over": done}))
                self.assertEqual(code, 0)
                self.assertTrue(out.isascii())
                self.assert_one_line_per_group(out)
                self.assertIn("R17R18: READY", out)  # still shown, escaped, inside one REASON line
            # render() alone (no ascii pass) keeps one physical line per entry too; the CLI no longer
            # takes e8 from input, so forged worse items are checked here
            text = gate.render(check(shadow + bad, e8, drills, done))
            self.assert_one_line_per_group(text)
            for field in ({"worse": ["m", forged, 7]}, {"false_pass": [forged]}):
                with self.subTest(sep=repr(sep), field=field):
                    text = gate.render(check(shadow, {"R17R18": {**GOOD_E8, **field}}, drills, done))
                    self.assert_one_line_per_group(text)
                    self.assertIn("R17R18: READY", text)  # still shown, inside one REASON line
                    self.assert_one_line_per_group(gate._ascii(text))
                    self.assertTrue(gate._ascii(text).isascii())
            # GateError text (decision error names the event) stays one REFUSED line
            code, out = self.run_cli(json.dumps({"shadow": rows("R17R18", 1, prefix=forged, n6_decision="")}))
            self.assertEqual(code, 2)
            self.assertEqual(len(out.splitlines()), 1)
            self.assertEqual(out.count("\n"), 1)
            self.assertTrue(out.startswith("REFUSED: "))
        # a literal backslash-n id stays distinct from a real newline
        lit, real = (rows("R17R18", 1, prefix=p, conveyor_decision="skip", safe=False) for p in ("x\\nR", "x\nR"))
        self.assertNotEqual(gate.render(check(shadow + lit, e8, drills, done)),
                            gate.render(check(shadow + real, e8, drills, done)))

    def test_cli_refuses_bad_input(self):
        shadow, _, drills, _ = inputs("R21")
        dict_taken = json.dumps({"shadow": shadow, "drills": drills, "taken_over": {"R17R18": False}})
        deep = '{"shadow": ' + "[" * 100000 + "]" * 100000 + "}"
        for payload in ("[]", "{not json", json.dumps({"shadow": rows("R99", 1)}), dict_taken, deep,
                        json.dumps({"taken_over": None}), json.dumps({"e8": None}), json.dumps({"drills": ["x"]})):
            with self.subTest(payload=payload[:80]):
                code, out = self.run_cli(payload)
                self.assertEqual(code, 2)
                self.assertTrue(out.startswith("REFUSED: "))


class RestartTests(unittest.TestCase):
    """N6RESTART1: a signed record starts the count of one group again."""

    AT = "2026-12-22T08:50:00+03:00"
    RECORD = {"group": "R26", "not_before": AT, "fixed_by": "a07bfff" + "0" * 33, "reason": "the old judge was wrong",
              "approved_by": "Salih", "approved_words": "2 ok", "ts": "2026-12-22T11:58:00+03:00"}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.path = self.tmp / "restarts.json"

    def signed(self, *records):
        self.path.write_text(json.dumps(list(records)), encoding="utf-8")
        return self.path

    def ident(self, report, seconds):
        """The writer's id of an event ``seconds`` after AT: its +03:00 wall time, no zone, on every test host."""
        at = datetime.fromisoformat(self.AT) + timedelta(seconds=seconds)
        return f"reader:{report}:{at.replace(tzinfo=None).isoformat()}"

    def judged(self, n, seconds, differ=False, report="845f08a4", group="R26"):
        extra = {"conveyor_decision": "skip", "safe": False} if differ else {}
        return [{**rows(group, 1, **extra)[0], "event_id": self.ident(f"{report}-{i}", seconds)} for i in range(n)]

    def verdict(self, shadow, *records, group="R26"):
        _, e8, drills, done = inputs(group)
        return check(shadow, e8, drills, done, self.signed(*records))[group]

    def note(self, agreed, differed):
        return (f"NOTE: count restarts at {self.AT}: {agreed} agreements and {differed} disagreements"
                " before it left out (Salih, a07bfff)")

    def refused(self, message, *records):
        with self.assertRaisesRegex(gate.GateError, message):
            self.verdict(self.judged(5, 0), *records)

    def test_neg_unsigned_or_other_signer_refused(self):
        for name in ("", "salih", "SALIH", "Salih ", "Salih.", "orchestrator"):
            with self.subTest(name):
                self.refused(r"restarts\[0\].approved_by: only Salih", {**self.RECORD, "approved_by": name})

    def test_neg_unknown_or_missing_key_refuses_the_file(self):
        for key in self.RECORD:
            with self.subTest(missing=key):
                self.refused("exactly the keys", {k: v for k, v in self.RECORD.items() if k != key})
        self.refused("exactly the keys", {**self.RECORD, "note": "x"})
        self.refused(r"restarts\[1\]: .*exactly the keys", self.RECORD, {})  # a good record does not save the file
        for item in ("R26", None, ["group"], sorted(self.RECORD)):
            with self.subTest(item=item):
                self.refused("exactly the keys", item)

    def test_neg_two_records_for_one_group_refused(self):
        self.refused("a second record for R26", self.RECORD, self.RECORD)

    def test_neg_other_group_is_untouched(self):
        shadow = self.judged(5, -60, group="R21") + self.judged(1, -60, differ=True, report="x", group="R21")
        want = check(shadow, {}, [])
        got = check(shadow, {}, [], (), self.signed(self.RECORD))
        self.assertEqual({g: v for g, v in got.items() if g != "R26"}, {g: v for g, v in want.items() if g != "R26"})
        self.assertIn(f"unsafe disagreement 1: {self.ident('x-0', -60)}", got["R21"][1])
        self.assertEqual(got["R26"][1], [self.note(0, 0), *want["R26"][1]])

    def test_neg_disagreement_after_the_restart_still_blocks(self):
        for seconds in (0, 1):
            with self.subTest(seconds):
                verdict, reasons = self.verdict(
                    self.judged(5, 1) + self.judged(1, seconds, differ=True, report="bad"), self.RECORD)
                self.assertEqual(verdict, gate.NOT_READY)
                self.assertEqual(reasons, [self.note(0, 0), f"unsafe disagreement 1: {self.ident('bad-0', seconds)}"])

    def test_neg_row_with_another_id_form_still_counts(self):
        old = self.ident("845f08a4", -86400)
        date, clock = old.removeprefix("reader:845f08a4:").split("T")
        forms = ["x0", old.upper(), old.replace("reader:", "READER:"), f" {old}", f"{old} ", f"{old}\n", f"{old}+03:00",
                 f"{old}Z", f"{old}.000000", old.replace("T", " "), old[:-3], f"reader::{date}T{clock}",
                 f"reader:a:b:{date}T{clock}", f"reader:-a:{date}T{clock}", f"reader:{'a' * 65}:{date}T{clock}",
                 f"fallback:845f08a4:{date}T{clock}", "reader:845f08a4:2026-02-31T10:00:00",
                 "reader:845f08a4:0001-01-01T00:00:00", "reader:845f08a4:0001-01-02T00:00:00",
                 "reader:845f08a4:1970-01-01T02:59:59", "reader:845f08a4:\u0662026-12-01T10:00:00"]
        for form in forms:
            with self.subTest(form):
                bad = rows("R26", 1, conveyor_decision="skip", safe=False)[0]
                verdict, reasons = self.verdict(self.judged(5, 0) + [{**bad, "event_id": form}], self.RECORD)
                self.assertEqual(verdict, gate.NOT_READY)
                self.assertEqual(reasons, [self.note(0, 0), f"unsafe disagreement 1: {form}"])

    def test_neg_agreements_before_the_restart_do_not_count_as_live(self):
        verdict, reasons = self.verdict(self.judged(9, -1) + self.judged(4, 0, report="new"), self.RECORD)
        self.assertEqual(verdict, gate.NOT_READY)
        self.assertEqual(reasons, [self.note(9, 0), "4 real shadow events, needs 5"])

    def test_neg_value_of_the_wrong_form_refuses_the_file(self):
        times = ("", "2026-12-22T08:50:00", "2026-12-22T08:50:00Z", "2026-12-22 08:50:00+03:00", "2026-12-22",
                 "2026-12-22T08:50+03:00", "20261222T085000+0300", "2026-02-31T08:50:00+03:00", f"{self.AT} ")
        bad = [("not_before", v, "datetimes with a zone") for v in times] + [("ts", v, "datetimes with a zone") for v in times]
        bad += [("fixed_by", v, "commit id") for v in
                ("", "a07bfff", "A" * 40, "g" * 40, "a" * 41, "a" * 40 + "\n", "\u0661" * 40)]
        bad += [("group", v, "unknown group id") for v in ("", "r26", "R26 ", "R99")]
        bad += [(k, v, "empty or over 300") for k in ("reason", "approved_words") for v in ("", " \n", "x" * 301)]
        bad += [(k, v, rf"\.{k}: not a text") for k in self.RECORD for v in (None, True, 5, ["R26"], {})]
        for key, value, message in bad:
            with self.subTest(key=key, value=value):
                self.refused(message, {**self.RECORD, key: value})
        self.assertEqual(self.verdict(self.judged(5, 0), {**self.RECORD, "reason": "x" * 300})[0], gate.READY)

    def test_neg_damaged_file_refused(self):
        good = json.dumps([self.RECORD])
        twice = good.replace('"approved_by"', '"approved_by": "x", "approved_by"')
        for raw, message in ((b"", "not UTF-8 JSON"), (good[:-1].encode(), "not UTF-8 JSON"), (b"\xff" + good.encode(), "not UTF-8 JSON"),
                             (good.encode("utf-8-sig"), "not UTF-8 JSON"), (good.encode("utf-16"), "not UTF-8 JSON"),
                             (b"[" * 60000, "not UTF-8 JSON"), (twice.encode(), "a key stands twice"),
                             (json.dumps(self.RECORD).encode(), "not a JSON list"), (b"null", "not a JSON list"), (b"{}", "not a JSON list")):
            with self.subTest(raw[:40]):
                self.path.write_bytes(raw)
                with self.assertRaisesRegex(gate.GateError, message):
                    check([], {}, [], (), self.path)

    def test_neg_file_over_the_cap_refused(self):
        self.signed(self.RECORD)
        text = self.path.read_text(encoding="utf-8")
        self.path.write_text(text.ljust(gate.MAX_RESTART_BYTES), encoding="utf-8")
        self.assertEqual(list(gate.read_restarts(self.path)), ["R26"])
        self.path.write_text(text.ljust(gate.MAX_RESTART_BYTES + 1), encoding="utf-8")
        with self.assertRaisesRegex(gate.GateError, "over the 65536 byte cap"):
            gate.read_restarts(self.path)

    def test_neg_read_asks_for_one_byte_over_the_cap_and_no_more(self):
        opened = mock.MagicMock()
        read = opened.return_value.__enter__.return_value.read
        read.return_value = json.dumps([self.RECORD]).encode()
        with mock.patch.object(gate.Path, "open", opened):
            self.assertEqual(list(gate.read_restarts(self.path)), ["R26"])
        read.assert_called_once_with(gate.MAX_RESTART_BYTES + 1)

    def test_neg_unusable_path_refused_as_gate_error(self):
        for path in (False, True, 0, 5, b"restarts.json", ["restarts.json"], {}, Path("a\0b"), self.tmp / "a\0b", "\0"):
            with self.subTest(repr(path)[-40:]), self.assertRaisesRegex(gate.GateError, "restarts .*cannot be read"):
                check([], {}, [], restarts=path)

    def test_neg_cutoff_does_not_depend_on_the_host_zone(self):
        """The gate in a child process whose C library runs in another zone (TZ works on Windows too)."""
        self.signed(self.RECORD)
        shadow = self.judged(5, 60) + self.judged(1, 60, differ=True, report="bad") + self.judged(2, -1, report="old")
        # 1 November 2026 01:30 comes twice in EST5EDT; 8 March 02:30 does not exist there
        stamps = ["2026-11-01T01:30:00", "2026-11-01T08:30:00", "2026-11-01T09:30:00", "2026-03-08T02:30:00"]
        code = ("import json, sys; from datetime import datetime; from pathlib import Path; import n6_group_gate as g\n"
                "shadow, stamps, path = json.load(sys.stdin)\n"
                "offsets = [datetime(2026, m, 15).astimezone().utcoffset().total_seconds() / 3600 for m in (1, 7)]\n"
                "times = [g._event_time('reader:a:' + s).isoformat() for s in stamps]\n"
                "print(json.dumps([offsets, times, g.check(shadow, {}, [], (), Path(path))['R26'][1]]))\n")
        for zone, offsets in (("XXX-4", [4, 4]), ("UTC0", [0, 0]), ("XXX-3", [3, 3]), ("XXX11", [-11, -11]),
                              ("EST5EDT", [-5, -4])):
            with self.subTest(zone):
                done = subprocess.run([sys.executable, "-c", code], input=json.dumps([shadow, stamps, str(self.path)]),
                                      capture_output=True, text=True, cwd=ROOT / "scripts", timeout=120,
                                      env={**os.environ, "TZ": zone})
                self.assertEqual(done.returncode, 0, done.stderr[-300:])
                got_offsets, times, reasons = json.loads(done.stdout)
                self.assertEqual(got_offsets, offsets)  # the child really ran in that zone
                self.assertEqual(times, [f"{s}+03:00" for s in stamps])
                self.assertEqual(reasons[0], self.note(2, 0))
                self.assertIn(f"unsafe disagreement 1: {self.ident('bad-0', 60)}", reasons)
                self.assertFalse([r for r in reasons if "real shadow events" in r])

    def test_neg_missing_file_or_directory_refused(self):
        for path in (self.tmp / "absent.json", self.tmp):
            with self.subTest(path.name), self.assertRaisesRegex(gate.GateError, "cannot be read"):
                check([], {}, [], (), path)

    def test_neg_network_name_or_link_refused(self):
        never = mock.Mock(side_effect=AssertionError("a file call"))
        with mock.patch.object(gate.os.path, "realpath", never), mock.patch.object(gate.Path, "open", never), \
                self.assertRaisesRegex(gate.GateError, "restarts .*a UNC, extended-length or device path"):
            gate.read_restarts(Path("//server/share/restarts.json"))
        self.signed(self.RECORD)
        link = self.tmp / "link"
        if os.name == "nt":  # a junction needs no privilege
            import _winapi
            _winapi.CreateJunction(str(self.tmp), str(link))
            self.addCleanup(os.rmdir, link)
        else:
            link.symlink_to(self.tmp, target_is_directory=True)
        with self.assertRaisesRegex(gate.GateError, "restarts .*named through a link"):
            gate.read_restarts(link / "restarts.json")

    def test_boundary_row_at_not_before_counts(self):
        self.assertEqual(self.verdict(self.judged(5, 0), self.RECORD), (gate.READY, [self.note(0, 0)]))
        verdict, reasons = self.verdict(self.judged(5, -1), self.RECORD)
        self.assertEqual((verdict, reasons), (gate.NOT_READY, [self.note(5, 0), "0 real shadow events, needs 5"]))
        # the instant counts, not the wall clock: the same moment written in another zone
        moved = {**self.RECORD, "not_before": "2026-12-22T05:50:00+00:00"}
        self.assertEqual(self.verdict(self.judged(5, 0), moved)[0], gate.READY)
        self.assertEqual(self.verdict(self.judged(5, -1), moved)[0], gate.NOT_READY)

    def test_without_records_the_output_is_unchanged(self):
        shadow = self.judged(5, -60) + self.judged(1, -60, differ=True, report="api-76488")
        rest = "  REASON: 0 real shadow events, needs 5\n  REASON: no passing R34 fallback drill receipt\n"
        earlier = "".join(f"  REASON: earlier group {g} has not taken over\n" for g in ("R26",))
        want = (f"R17R18: NOT_READY\n{rest}R21: NOT_READY\n{rest}R31: NOT_READY\n{rest}"
                f"R26: NOT_READY\n  REASON: unsafe disagreement 1: {self.ident('api-76488-0', -60)}\n"
                f"R19R20: NOT_READY\n{earlier}{rest}")
        payload = json.dumps({"shadow": shadow, "drills": [{"group": "R26", "passed": True}],
                              "taken_over": ["R17R18", "R21", "R31"]})
        db = make_db(self.tmp / "kpi.db", kpi_rows(10))
        self.assertEqual(run_cli(payload, db), (0, want))
        self.assertEqual(run_cli(payload, db, "--restarts", str(self.signed())), (0, want))  # nothing restarted

    def test_the_note_line_names_both_counts(self):
        old = self.judged(3, -60) + self.judged(2, -60, differ=True, report="api-76488")
        old += [{**row, "safe": True} for row in self.judged(1, -60, differ=True, report="safe")]
        payload = json.dumps({"shadow": old + self.judged(5, 0, report="new"),
                              "drills": [{"group": "R26", "passed": True}], "taken_over": ["R17R18", "R21", "R31"]})
        db = make_db(self.tmp / "kpi.db", kpi_rows(10))
        code, out = run_cli(payload, db, "--restarts", str(self.signed(self.RECORD)))
        self.assertEqual(code, 0)
        self.assertIn(f"R26: READY\n  REASON: {self.note(3, 3)}\nR19R20: NOT_READY\n", out)
        self.assertEqual(out.count("NOTE: "), 1)

    def test_neg_r10_has_no_restart(self):
        check(rows("R26", 1), {}, [], (), self.signed(self.RECORD))
        with self.assertRaises(gate.GateError):
            check(rows("R26", 1), {}, [], (), self.signed({**self.RECORD, "group": "R10"}))

    def test_cli_refuses_a_bad_record(self):
        code, out = run_cli("{}", make_db(self.tmp / "kpi.db", kpi_rows(10)), "--restarts",
                            str(self.signed({**self.RECORD, "approved_by": "x"})))
        self.assertEqual((code, out), (2, "REFUSED: restarts[0].approved_by: only Salih restarts a count\n"))

    def test_ids_of_the_real_writer_are_read(self):
        (self.tmp / "build/n6").mkdir(parents=True)
        (self.tmp / "build/conveyor").mkdir()
        (self.tmp / "build/n6/SHADOW_ON").touch()
        at = datetime.fromisoformat(self.AT).timestamp()
        # the conveyor's host is at +03:00; a test host (CI) need not be
        host = mock.patch.object(conveyor_module.time, "localtime", lambda t: conveyor_module.time.gmtime(t + 3 * 3600))
        with host, (self.tmp / "build/conveyor/events.jsonl").open("w", encoding="utf-8") as ledger:
            for report, seconds in (("845f08a4", -1), ("api-76488", 0)):
                ledger.write(json.dumps({"ts": conveyor_module.iso(at + seconds), "event": "reader_n6", "lane": "A",
                                         "n6": {"report": report, "kind": "pass", "status": "PASS"}}) + "\n")
        self.assertEqual(n6_shadow_run.reader_inbox(self.tmp), 2)
        inbox = self.tmp / "build/n6/phase4_inbox.jsonl"
        ids = [json.loads(line)["event_id"] for line in inbox.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(ids, [self.ident("845f08a4", -1), self.ident("api-76488", 0)])
        shadow = [{**rows("R26", 1)[0], "event_id": i} for i in ids]
        self.assertEqual(self.verdict(shadow, self.RECORD)[1], [self.note(1, 0), "1 real shadow events, needs 5"])


class E8StartTests(unittest.TestCase):
    """N6E8COUNT1: which slices count for E8 is a start that Salih signs; only N6's own runs after it count."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()

    def signed(self, value):
        path = self.tmp / "start.json"
        path.write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")
        return path

    def lanes(self, value):
        path = self.tmp / "lanes.json"
        path.write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")
        return path

    def states(self, **more):
        return self.lanes({**{i: {"status": "PASS"} for i in IDS}, **more})

    def refuses(self, value, why, now=None):
        """The record is refused, by its reader and so by the whole check."""
        path = self.signed(value)
        with self.assertRaises(gate.GateError) as caught:
            gate.read_e8_start(path, now)
        self.assertEqual(str(caught.exception).replace(str(path), "PATH"), why)
        with self.assertRaises(gate.GateError):
            gate.check(*inputs(), e8_start=path, now=now)

    def reading(self, kpi, limited, lanes=None, start=T0):
        """The one reading; every group has the same."""
        made = gate.e8_readings(kpi, limited, start, LANES_FILE if lanes is None else lanes)
        self.assertEqual(list(made), list(gate.GROUPS))
        self.assertTrue(all(r == made["R17R18"] for r in made.values()))
        return made["R17R18"]

    def judged(self, reading):
        shadow, _, drills, done = inputs()
        return check(shadow, {"R17R18": reading}, drills, done)["R17R18"]

    # -- the start record ----------------------------------------------------------------------------

    def test_neg_no_signed_start_is_not_ready(self):
        shadow, _, drills, done = inputs()
        result = gate.check(shadow, {g: GOOD_E8 for g in gate.GROUPS}, drills, done)
        self.assertEqual(result["R17R18"], (gate.NOT_READY, ["no signed E8 start"]))
        for group, (verdict, reasons) in result.items():
            with self.subTest(group):
                self.assertEqual((verdict, reasons.count("no signed E8 start")), (gate.NOT_READY, 1))
        # the CLI has no default for it, and then no reading is made at all: there is no line about the counted slices
        payload, db = self.tmp / "in.json", make_db(self.tmp / "kpi.db", kpi_rows(10))
        payload.write_text(json.dumps({"shadow": shadow, "drills": drills, "taken_over": done}), encoding="utf-8")
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = gate.main(["--input", str(payload), "--kpi-db", str(db), "--lanes", str(LANES_FILE)])
        self.assertEqual((code, err.getvalue()), (0, ""))
        self.assertEqual(out.getvalue().count("  REASON: no signed E8 start\n"), len(gate.GROUPS))
        self.assertNotIn(": READY", out.getvalue())

    def test_neg_start_signed_long_after_it_began_is_refused(self):
        hour = T0 + timedelta(hours=1)
        self.refuses({**START, "ts": (hour + timedelta(microseconds=1)).isoformat()},
                     "e8 start: signed more than one hour after start")
        self.refuses({**START, "ts": (T0 + timedelta(days=20)).isoformat()},
                     "e8 start: signed more than one hour after start")
        self.assertEqual(gate.read_e8_start(self.signed({**START, "ts": hour.isoformat()})), T0)  # the hour itself is fine

    def test_neg_future_start_is_refused(self):
        self.refuses(START, "e8 start: start is later than now", now=T0 - timedelta(microseconds=1))
        self.assertEqual(gate.read_e8_start(self.signed(START), T0), T0)
        far = {**START, "start": "2999-01-01T00:00:00+00:00", "ts": "2999-01-01T00:00:00+00:00"}
        self.refuses(far, "e8 start: start is later than now")  # the real clock is the default
        self.assertEqual(run_cli("{}", make_db(self.tmp / "kpi.db", kpi_rows(1)), "--e8-start", str(self.signed(far))),
                         (2, "REFUSED: e8 start: start is later than now\n"))

    def test_neg_start_later_than_its_signature_is_refused(self):
        self.refuses({**START, "ts": (T0 - timedelta(microseconds=1)).isoformat()}, "e8 start: start is later than ts")
        # one instant in two zones is one instant
        other = T0.astimezone(timezone(timedelta(hours=3)))
        self.assertEqual(gate.read_e8_start(self.signed({**START, "ts": other.isoformat()})), T0)

    def test_neg_malformed_start_record_is_refused(self):
        keys = "e8 start: not an object with exactly the keys approved_by approved_words reason start ts"
        lacking = {k: v for k, v in START.items() if k != "reason"}
        for bad in ([START], [], None, "text", 5, True, {}, lacking, {**START, "group": "R31"}):
            with self.subTest(bad=repr(bad)[:60]):
                self.refuses(json.dumps(bad), keys)
        for key in START:
            for value in (None, 5, True, ["Salih"], {}):
                with self.subTest(key=key, value=value):
                    self.refuses({**START, key: value}, f"e8 start.{key}: not a text")
        zone = "e8 start: start and ts must be datetimes with a zone in isoformat"
        for key in ("start", "ts"):
            for text in ("", "2026-12-01", "2026-12-01T00:00:00", "2026-12-01T00:00:00Z", "2026-12-01 00:00:00+00:00",
                         " 2026-12-01T00:00:00+00:00", "2026-13-01T00:00:00+00:00", "now"):
                with self.subTest(key=key, text=text):
                    self.refuses({**START, key: text}, zone)
        for name in ("", "salih", "Salih ", "Salih\n", "\u0405alih", "orchestrator"):
            with self.subTest(name=name):
                self.refuses({**START, "approved_by": name}, "e8 start.approved_by: only Salih starts the E8 count")
        for key in ("reason", "approved_words"):
            for text in ("", " \t\n", "x" * 301):
                with self.subTest(key=key, text=text[:5]):
                    self.refuses({**START, key: text}, f"e8 start.{key}: empty or over 300 characters")
            self.assertEqual(gate.read_e8_start(self.signed({**START, key: "x" * 300})), T0)
        self.refuses(json.dumps(START)[:-1] + ', "ts": "x"}', "e8 start: a key stands twice in one object")
        self.refuses("{", "e8 start PATH: not UTF-8 JSON (JSONDecodeError)")
        self.refuses("[" * 60000, "e8 start PATH: not UTF-8 JSON (RecursionError)")

    def test_neg_start_file_is_read_like_the_restarts(self):
        text = json.dumps(START)
        self.assertEqual(gate.read_e8_start(self.signed(text.ljust(gate.MAX_RESTART_BYTES))), T0)
        self.refuses(text.ljust(gate.MAX_RESTART_BYTES + 1), "e8 start PATH: over the 65536 byte cap")
        for path in (self.tmp / "none.json", self.tmp, Path("a\0b"), None, 5):
            with self.subTest(path=repr(path)[-20:]), self.assertRaisesRegex(gate.GateError, r"^e8 start .*: cannot be read \("):
                gate.read_e8_start(path)
        opened = mock.Mock(side_effect=AssertionError("a file call"))
        with mock.patch.object(gate.os.path, "realpath", opened), mock.patch.object(gate.Path, "open", opened), \
                self.assertRaisesRegex(gate.GateError, "^e8 start .*: a UNC, extended-length or device path; not read$"):
            gate.read_e8_start(Path("//server/share/start.json"))
        self.signed(START)
        link = self.tmp / "link"
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(self.tmp), str(link))
            self.addCleanup(os.rmdir, link)
        else:
            link.symlink_to(self.tmp, target_is_directory=True)
        with self.assertRaisesRegex(gate.GateError, "^e8 start .*: named through a link"):
            gate.read_e8_start(link / "start.json")

    def test_neg_reading_of_another_start_is_not_used(self):
        other = (T0 - timedelta(days=9)).isoformat()
        for start in (other, None, T0):
            with self.subTest(start=start):
                self.assertEqual(self.judged({**GOOD_E8, "start": start}),
                                 (gate.NOT_READY, ["E8 reading was not made for the signed start"]))
        for refused in (None, "", "gap", 0, {}):
            with self.subTest(refused=refused):
                self.assertEqual(self.judged({**GOOD_E8, "refused": refused}),
                                 (gate.NOT_READY, ["E8 reading is malformed"]))
        self.assertEqual(self.judged(GOOD_E8), (gate.READY, []))

    # -- which slices count --------------------------------------------------------------------------

    def test_neg_shadow_only_slice_does_not_count(self):
        # s09 has a fine pair of rows, but N6 never ran it: nine slices
        nine = self.reading(kpi_rows(10), runs(IDS[:9]))
        self.assertEqual(nine, {**GOOD_E8, "slices": 9})
        self.assertEqual(self.judged(nine), (gate.NOT_READY, ["E8 window has 9 slices, needs 10"]))
        # and a bad one counts for nothing either: no window, no false PASS, no incident
        bad = [dataclasses.replace(r, finish_seconds=900.0, post_accept_defects=2, security_incidents=1)
               if (r.slice_id, r.source) == ("s10", "n6") else r for r in kpi_rows(11)]
        self.assertEqual(self.reading(bad, runs(IDS[:10])), GOOD_E8)

    def test_neg_slice_before_the_start_does_not_count(self):
        before = T0 - timedelta(microseconds=1)
        nine = self.reading(kpi_rows(10), [*runs(["s00"], before), *runs(IDS[1:10])])
        self.assertEqual(nine, {**GOOD_E8, "slices": 9})
        # an old bad slice does not close the group, and its missing row is no gap
        bad = [dataclasses.replace(r, finish_seconds=900.0, post_accept_defects=2, security_incidents=1)
               if (r.slice_id, r.source) == ("s00", "n6") else r for r in kpi_rows(11)]
        limited = [*runs(["s00", "s77"], before), *runs(IDS[1:11])]
        self.assertEqual(self.reading(bad, limited), GOOD_E8)
        # the end counts, not the row's own time and not the start of the run
        self.assertEqual(self.reading(kpi_rows(10), runs(IDS[:10], T0 + timedelta(minutes=1)))["slices"], 10)

    def test_last_run_of_a_slice_decides(self):
        before, after = T0 - timedelta(hours=1), T0 + timedelta(hours=1)
        rerun = [dataclasses.replace(e, run_id="again") for e in runs(["s00"], after)]
        for limited in ([*runs(IDS[:10]), *runs(["s00"], before)], [*runs(["s00"], before), *runs(IDS[1:10]), *rerun]):
            for order in (limited, limited[::-1]):
                self.assertEqual(self.reading(kpi_rows(10), order), GOOD_E8)
        # one instant in another zone is the start itself
        self.assertEqual(self.reading(kpi_rows(10), runs(IDS[:10], T0.astimezone(timezone(timedelta(hours=-5))))), GOOD_E8)

    def test_neg_missing_row_blocks_by_name(self):
        full = kpi_rows(12)
        replay = [dataclasses.replace(r, origin="replay") if (r.slice_id, r.source) == ("s03", "n6") else r for r in full]
        for label, kpi, gap in (
                ("no row", [r for r in full if r.slice_id not in ("s03", "s11")], "s03 s11"),
                ("no n6 row", [r for r in full if (r.slice_id, r.source) != ("s03", "n6")], "s03"),
                ("no conveyor row", [r for r in full if (r.slice_id, r.source) != ("s03", "conveyor")], "s03"),
                ("not live", replay, "s03")):
            with self.subTest(label):
                made = self.reading(kpi, runs(IDS[:12]))
                self.assertGreaterEqual(made["slices"], 10)  # enough slices: only the gap can say no
                self.assertEqual(self.judged(made), (gate.NOT_READY, [f"N6-run slice without a KPI row: {gap}"]))
        self.assertEqual(self.judged(self.reading(full, runs(IDS[:12]))), (gate.READY, []))

    def test_neg_conveyor_row_of_another_origin_is_no_live_pair(self):
        # each side decides alone: a live n6 row beside a conveyor row that is not live is no live pair
        def of(origin, ids, rows):
            return [dataclasses.replace(r, origin=origin) if r.source == "conveyor" and r.slice_id in ids else r
                    for r in rows]

        for origin in ("replay", "sweep", "unknown"):
            with self.subTest(origin):
                one = self.reading(of(origin, {"s03"}, kpi_rows(12)), runs(IDS[:12]))
                self.assertEqual(one, {**GOOD_E8, "slices": 11, "refused": ["N6-run slice without a KPI row: s03"]})
                self.assertEqual(self.judged(one)[0], gate.NOT_READY)
                ten = self.reading(of(origin, set(IDS[:10]), kpi_rows(10)), runs(IDS[:10]))
                self.assertEqual((ten["slices"], ten["refused"]),
                                 (0, [f"N6-run slice without a KPI row: {' '.join(IDS[:10])}"]))
        both = [dataclasses.replace(r, origin="replay") if r.slice_id == "s03" else r for r in kpi_rows(12)]
        self.assertEqual(self.reading(both, runs(IDS[:12]))["refused"], ["N6-run slice without a KPI row: s03"])

    # -- defects are counted today -------------------------------------------------------------------

    def test_neg_fix_lane_after_the_row_makes_a_false_pass(self):
        # every stored row says 0 defects; both sides get today's number, so no measure is worse
        for name, state in (("s04FIX1", {"status": "RUNNING"}), ("s04-FIX2", {}), ("INT-s04", {"status": "BLOCKED"})):
            with self.subTest(name):
                made = self.reading(kpi_rows(10), runs(IDS[:10]), self.states(**{name: state}))
                self.assertEqual(made, {**GOOD_E8, "false_pass": ["s04"]})
                self.assertEqual(self.judged(made), (gate.NOT_READY, ["n6 false PASS 1: s04"]))
        for name, state in (("INT-s04", {"status": "PASS"}), ("s044FIX1", {}), ("s99FIX1", {})):
            with self.subTest(name):
                self.assertEqual(self.reading(kpi_rows(10), runs(IDS[:10]), self.states(**{name: state})), GOOD_E8)
        # only what passed can be a false PASS, and what did not pass has no defect after an accept
        failed = [dataclasses.replace(r, passed=False) if r.slice_id == "s04" else r for r in kpi_rows(10)]
        self.assertEqual(self.reading(failed, runs(IDS[:10]), self.states(s04FIX1={})), GOOD_E8)
        n6_failed = [dataclasses.replace(r, passed=False) if (r.slice_id, r.source) == ("s04", "conveyor") else r
                     for r in kpi_rows(10)]
        self.assertIn("post_accept_defects", self.reading(n6_failed, runs(IDS[:10]), self.states(s04FIX1={}))["worse"])

    def test_neg_stored_defects_stay_when_today_has_fewer(self):
        stored = [dataclasses.replace(r, post_accept_defects=2) if r.slice_id == "s04" else r for r in kpi_rows(10)]
        for more in ({}, {"s04FIX1": {}}):  # none today, then one: states() writes one file, so build it here
            with self.subTest(more=more):
                lanes = self.states(**more)
                self.assertEqual("s04FIX1" in json.loads(lanes.read_bytes()), bool(more))
                self.assertEqual(self.reading(stored, runs(IDS[:10]), lanes), {**GOOD_E8, "false_pass": ["s04"]})
        # the higher number is taken for each side: 2 stored against 1 today is worse
        ours = [dataclasses.replace(r, post_accept_defects=2) if (r.slice_id, r.source) == ("s04", "n6") else r
                for r in kpi_rows(10)]
        self.assertEqual(self.reading(ours, runs(IDS[:10]), self.states(s04FIX1={})),
                         {**GOOD_E8, "worse": ["post_accept_defects"], "false_pass": ["s04"]})

    def test_neg_lane_file_missing_refuses(self):
        def said(lanes):
            made = gate.e8_readings(kpi_rows(10), runs(IDS[:10]), T0, lanes)["R17R18"]
            self.assertEqual({**made, "refused": []}, GOOD_E8)
            verdict, reasons = self.judged(made)
            self.assertEqual((verdict, len(reasons)), (gate.NOT_READY, 1))
            return reasons[0].replace(str(lanes), "PATH")

        self.assertEqual(said(None), "no lane file (--lanes): defects cannot be counted today")
        today = "defects cannot be counted today: "
        self.assertEqual(said(self.tmp / "none.json"), today + "lanes PATH: cannot be read (FileNotFoundError)")
        self.assertEqual(said(self.lanes("{")), today + "lanes PATH: not UTF-8 JSON (JSONDecodeError)")
        for bad in ("[]", "null", '"s00"', "5"):
            with self.subTest(bad=bad):
                self.assertEqual(said(self.lanes(bad)), today + "lanes PATH: not a JSON object")
        for state in (None, "PASS", [], 5, {"status": None}, {"status": 5}, {"status": ["BLOCKED"]}):
            with self.subTest(state=state):
                self.assertEqual(said(self.states(s77=state)), today + "lanes PATH: the state of s77 is not a lane state")
        self.assertEqual(said(self.lanes({i: {} for i in IDS[:10] if i not in ("s02", "s07")})),
                         "N6-run slice not in the lane file: s02 s07")
        self.assertEqual(self.reading(kpi_rows(10), runs(IDS[:10]), self.lanes({i: {} for i in IDS[:10]})), GOOD_E8)
        # the CLI has no default for it
        shadow, _, drills, done = inputs()
        payload, db = self.tmp / "in.json", make_db(self.tmp / "kpi.db", kpi_rows(10))
        payload.write_text(json.dumps({"shadow": shadow, "drills": drills, "taken_over": done}), encoding="utf-8")
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            gate.main(["--input", str(payload), "--kpi-db", str(db), "--e8-start", str(START_FILE)])
        self.assertIn("R17R18: NOT_READY\n  REASON: no lane file (--lanes): defects cannot be counted today\n", out.getvalue())

    def test_neg_lane_file_over_its_cap_is_refused(self):
        path = self.states()
        size = path.stat().st_size
        with mock.patch.object(gate, "MAX_LANES_BYTES", size):
            self.assertEqual(self.reading(kpi_rows(10), runs(IDS[:10]), path), GOOD_E8)
        with mock.patch.object(gate, "MAX_LANES_BYTES", size - 1):
            self.assertEqual(self.reading(kpi_rows(10), runs(IDS[:10]), path)["refused"],
                             [f"defects cannot be counted today: lanes {path}: over the {size - 1} byte cap"])
        self.assertEqual(gate.MAX_LANES_BYTES, 64 * 1024 * 1024)  # about six times the real file of today

    def test_neg_lane_file_with_a_number_outside_json_is_refused(self):
        good = {i: {} for i in IDS[:10]}
        for bad in ("NaN", "Infinity", "-Infinity", "1e999", "-1e999"):  # in a field the count never reads
            for value in (bad, f"[1, {{\"deep\": {bad}}}]"):
                with self.subTest(value=value):
                    text = json.dumps({**good, "s05": {"cost": 0}}).replace('"cost": 0', f'"cost": {value}')
                    path = self.lanes(text)
                    made = self.reading(kpi_rows(10), runs(IDS[:10]), path)
                    self.assertEqual(made["refused"],
                                     [f"defects cannot be counted today: lanes {path}: not UTF-8 JSON (ValueError)"])
                    self.assertEqual(self.judged(made)[0], gate.NOT_READY)
        words = self.lanes({**good, "s05": {"note": "NaN Infinity 1e999", "cost": 1.5e300, "n": -0.0}})
        self.assertEqual(self.reading(kpi_rows(10), runs(IDS[:10]), words), GOOD_E8)

    def test_neg_lane_file_that_does_not_fit_in_memory_is_refused(self):
        path = self.states()
        for name, target, attribute in (("read", gate, "_plain_path"), ("parse", gate.json, "loads")):
            with self.subTest(name):
                with mock.patch.object(target, attribute, side_effect=MemoryError):
                    made = self.reading(kpi_rows(10), runs(IDS[:10]), path)
                said = "cannot be read" if name == "read" else "not UTF-8 JSON"
                self.assertEqual(made["refused"],
                                 [f"defects cannot be counted today: lanes {path}: {said} (MemoryError)"])
                self.assertEqual(self.judged(made)[0], gate.NOT_READY)

    def test_neg_main_refuses_when_memory_runs_out(self):
        shadow, _, drills, done = inputs()
        db = make_db(self.tmp / "kpi.db", kpi_rows(10))
        with mock.patch.object(gate, "check", side_effect=MemoryError):
            code, out, err = self.cli(shadow, drills, done, db)
        self.assertEqual((code, out, err), (2, "REFUSED: MemoryError\n", ""))

    # -- the numbers stay ----------------------------------------------------------------------------

    def test_neg_bad_window_in_the_middle_still_blocks(self):
        # 40 slices; s15 is so slow that only the ten windows with it are worse; the last 24 slices are clean
        kpi = kpi_rows(40, worse_at={15})
        made = self.reading(kpi, runs(IDS[:40]))
        self.assertEqual(made, {**GOOD_E8, "slices": 40, "worse": ["finish_seconds"]})
        self.assertEqual(self.judged(made), (gate.NOT_READY, ["E8 worse than conveyor: finish_seconds"]))

    def test_neg_security_incident_of_a_counted_slice_blocks(self):
        kpi = [dataclasses.replace(r, security_incidents=1) if (r.slice_id, r.source) == ("s02", "n6") else r
               for r in kpi_rows(30)]
        made = self.reading(kpi, runs(IDS[:30]))
        self.assertEqual(made, {**GOOD_E8, "slices": 30, "security": 1})
        self.assertEqual(self.judged(made), (gate.NOT_READY, ["n6 security incidents 1"]))

    def cli(self, shadow, drills, done, db, *more):
        """(code, stdout, stderr) of a run with the signed start and the lane states."""
        payload, out, err = self.tmp / "in.json", io.StringIO(), io.StringIO()
        payload.write_text(json.dumps({"shadow": shadow, "drills": drills, "taken_over": done}), encoding="utf-8")
        with redirect_stdout(out), redirect_stderr(err):
            code = gate.main(["--input", str(payload), "--kpi-db", str(db), "--e8-start", str(START_FILE),
                              "--lanes", str(LANES_FILE), *more])
        return code, out.getvalue(), err.getvalue()

    def test_ten_clean_slices_after_the_start_pass_e8(self):
        # with a bad history: before the start two slices that N6 ran, one of them bad and one without a row,
        # and a bad one that N6 never ran
        before = T0 - timedelta(days=3)
        kpi = [dataclasses.replace(r, finish_seconds=900.0, post_accept_defects=1, security_incidents=1)
               if r.source == "n6" and r.slice_id in ("s10", "s11") else r for r in kpi_rows(12)]
        limited = [*runs(IDS[:10]), *runs(["s10", "s77"], before)]
        self.assertEqual(self.judged(self.reading(kpi, limited)), (gate.READY, []))
        db = self.tmp / "kpi.db"
        for row in kpi:
            record(db, row)
        for event in limited:
            record_limited(db, event)
        shadow, _, drills, done = inputs()
        code, out, _ = self.cli(shadow, drills, done, db)
        self.assertEqual(code, 0)
        self.assertIn("R17R18: READY\n", out)

    # -- the information line ------------------------------------------------------------------------

    def test_info_line_never_changes_the_verdict(self):
        from jarvis import n6_takeover
        shadow, _, drills, done = inputs()
        plain = make_db(self.tmp / "plain.db", kpi_rows(10))
        heavy = make_db(self.tmp / "heavy.db", kpi_rows(10))
        at = T0.timestamp()
        with closing(sqlite3.connect(heavy)) as db, db:
            record_slice_end(db, slice_id="s00", started_at=at, ended_at=at + 9e5, tokens=10**12)
            record_slice_end(db, slice_id="s01", started_at=None, ended_at=at, tokens=5)
            record_slice_end(db, slice_id="s02", started_at=at, ended_at=at + 1, tokens=None)
            record_slice_end(db, slice_id="s55", started_at=at, ended_at=at + 7, tokens=7)  # not counted
            record_slice_end(db, slice_id="s03", started_at=at + 50, ended_at=at, tokens=None)  # ends before its start
            record_slice_end(db, slice_id="s04", started_at=at, ended_at=at, tokens=None)  # 0 s is a run time
        first, second = (self.cli(shadow, drills, done, db) for db in (plain, heavy))
        self.assertEqual(first[:2], second[:2])
        self.assertIn("R17R18: READY\n", first[1])
        head, tail = f"INFO: E8 counts from {T0.isoformat()}: 10 N6-run slices; n6_slice_end has ", " of them (no verdict uses this)\n"
        self.assertEqual(first[2], f"{head}0 tokens of 0 and 0 s run time of 0{tail}")
        self.assertEqual(second[2], f"{head}1000000000005 tokens of 2 and 900001 s run time of 3{tail}")
        # the takeover record signs stdout, and its reader takes no other line
        self.assertIsNotNone(n6_takeover._GATE.fullmatch(second[1]))
        self.assertIsNone(n6_takeover._GATE.fullmatch(second[1] + second[2]))

    def test_ready_with_start_and_restart_note_is_read_by_the_takeover_reader(self):
        """N6E8COUNT1RL: main()'s stdout, stored and signed, cedes R26 with and without its restart note."""
        from jarvis import n6_takeover
        folder, gates = self.tmp / "takeover", self.tmp / "gates"
        folder.mkdir()
        gates.mkdir()

        def ask(group, text):
            """The reader's answer for a signed record of exactly this gate output."""
            stored = gates / f"{group}.txt"
            stored.write_bytes(text.encode())
            (folder / f"{group}.json").write_text(json.dumps({
                "group": group, "gate_sha256": hashlib.sha256(stored.read_bytes()).hexdigest(),
                "approved_by": "Salih", "ts": "2026-12-27T09:00:00Z", "revoked": False}), encoding="utf-8")
            return n6_takeover.is_taken_over(group, folder, stored)

        restarts = self.tmp / "restarts.json"
        restarts.write_text(json.dumps([RestartTests.RECORD]), encoding="utf-8")
        db = make_db(self.tmp / "kpi.db", kpi_rows(10))
        earlier = list(gate.GROUPS[:gate.GROUPS.index("R26")])
        shadow, drills = [], []
        for i, group in enumerate(earlier):  # each of them is ceded by its own output, as in the real order
            shadow += rows(group, 5, prefix=group)
            drills.append({"group": group, "passed": True})
            self.assertEqual(ask(group, self.cli(shadow, drills, earlier[:i], db)[1]),
                             n6_takeover.Takeover(True, "signed"))
        shadow += [{**rows("R26", 1)[0], "event_id": f"reader:845f08a4-{n}:2026-12-22T10:00:0{n}"} for n in range(5)]
        drills.append({"group": "R26", "passed": True})
        old = {**rows("R26", 1, conveyor_decision="skip", safe=False)[0], "event_id": "reader:old:2026-12-21T10:00:00"}
        note = (f"  REASON: NOTE: count restarts at {RestartTests.AT}: 0 agreements and 1 disagreements before it"
                " left out (Salih, a07bfff)\n")
        for seen, more, line in ((shadow, (), ""), ([old, *shadow], ("--restarts", str(restarts)), note)):
            with self.subTest(note=bool(line)):
                code, out, info = self.cli(seen, drills, earlier, db, *more)
                self.assertEqual(code, 0)
                self.assertIn(f"R26: READY\n{line}R19R20: NOT_READY\n", out)
                self.assertRegex(info, r"\AINFO: E8 counts from [^\n]+\n\Z")
                self.assertNotIn("INFO", out)
                self.assertEqual(ask("R26", out), n6_takeover.Takeover(True, "signed"))
                # an output stored with stderr in it is refused, wherever the line stands
                for mixed in (out + info, info + out, out.replace("R19R20: ", info + "R19R20: ", 1)):
                    self.assertEqual(ask("R26", mixed), n6_takeover.Takeover(False, "gate_malformed"))


class E8PendingTests(unittest.TestCase):
    """N6E8PEND1: a slice that N6 ran and that has no pair of rows is waiting, handed over, or a gap that refuses."""

    GAP = "N6-run slice without a KPI row: "
    LATE = "N6-run slice waiting for its last review for more than 24 hours: "
    BLIND = "waiting and handed-over slices cannot be looked up: "
    SOON = T0 + timedelta(hours=1)
    DONE = {"finished": True, "status": "PASS"}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.events = self.tmp / "events.jsonl"
        self.lanes = self.tmp / "lanes.json"
        self.waiting = []

    def conveyor(self, *events, **lanes):
        """The conveyor's files: s00..s19 passed with nothing chained, ``lanes`` over them, and the event lines."""
        states = {**{i: self.DONE for i in IDS[:20]}, **lanes}
        self.lanes.write_text(json.dumps(states), encoding="utf-8")
        (self.tmp / "backlog.json").write_text(
            json.dumps({"slices": [{"id": i, "chain": []} for i in states]}), encoding="utf-8")
        self.events.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")

    @staticmethod
    def handed(src, heir):
        return {"event": "chain", "src": src, "step": "REBASE", "id": heir}

    @staticmethod
    def review(src):
        return {"event": "chain", "src": src, "step": "CLREV", "id": f"CLREV-{src}"}

    def reading(self, kpi, limited, now=SOON, events=True):
        self.waiting = []
        made = gate.e8_readings(kpi, limited, T0, self.lanes, self.events if events else None, now, self.waiting)
        self.assertTrue(all(r == made["R17R18"] for r in made.values()))
        return made["R17R18"]

    def refused(self, *args, **more):
        """(what the reading refuses, the slices it calls waiting)"""
        return self.reading(*args, **more)["refused"], self.waiting

    # -- negatives -----------------------------------------------------------------------------------

    def test_ended_slice_without_rows_refuses(self):
        for name, state in (("pass", self.DONE), ("block", {"finished": True, "status": "BLOCKED"})):
            with self.subTest(name):
                self.conveyor(s10=state)
                self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:11])), ([self.GAP + "s10"], []))

    def test_waiting_slice_older_than_a_day_refuses(self):
        self.conveyor(self.review("s10"), s11={"status": "RUNNING"})
        day = T0 + timedelta(hours=24)
        self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:12]), day), ([], ["s10", "s11"]))  # the day itself waits
        self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:12]), day + timedelta(microseconds=1)),
                         ([self.LATE + "s10 (24.0 hours) s11 (24.0 hours)"], []))
        # the last run counts, in whatever order the runs come
        for limited in ([*runs(IDS[:11]), *runs(["s10"], self.SOON)], [*runs(["s10"], self.SOON), *runs(IDS[:11])]):
            self.assertEqual(self.refused(kpi_rows(10), limited, day + timedelta(minutes=30)), ([], ["s10"]))
            self.assertEqual(self.refused(kpi_rows(10), limited, day + timedelta(hours=2)),
                             ([self.LATE + "s10 (25.0 hours)"], []))

    def test_run_that_ended_after_now_refuses(self):
        self.conveyor(self.review("s10"))
        self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:11]), T0), ([], ["s10"]))
        self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:11]), T0 - timedelta(microseconds=1)),
                         ([self.GAP + "s10"], []))
        made = gate.e8_readings(kpi_rows(10), runs(IDS[:11]), T0, self.lanes, self.events)["R17R18"]
        self.assertEqual(made["refused"], [self.GAP + "s10"])  # no now: nothing waits

    def test_heir_without_rows_refuses(self):
        ended = {"heir ended": {"h1": self.DONE}, "heir blocked": {"h1": {"finished": True, "status": "DROPPED"}},
                 "heir not judged": {"h1": {"finished": True, "status": "GREEN"}}}
        for name, lanes in ended.items():
            with self.subTest(name):
                self.conveyor(self.handed("s10", "h1"), **lanes)
                self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:11])), ([self.GAP + "s10"], []))
        self.conveyor(self.handed("s10", "h1"))  # N6ROWS2: queued and not started, for a day
        self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:11])), ([], ["s10"]))
        # half a pair and a replayed one are no pair
        pair = [dataclasses.replace(r, slice_id="h1") for r in kpi_rows(1)]
        for some in (pair[:1], pair[1:], [pair[0], dataclasses.replace(pair[1], origin="replay")]):
            with self.subTest(rows=[r.source for r in some]):
                self.conveyor(self.handed("s10", "h1"), h1=self.DONE)
                self.assertEqual(self.refused([*kpi_rows(10), *some], runs(IDS[:11])), ([self.GAP + "s10"], []))

    def middle(self, *live, **lanes):
        """s10 went to h1, h1 to h2: a reading of ten paired slices and s10, with a live pair for each of ``live``."""
        self.conveyor(*lanes.pop("before", ()), self.handed("s10", "h1"), self.handed("h1", "h2"), *lanes.pop("events", ()),
                      **{"h1": self.DONE, "h2": self.DONE, **lanes})
        pairs = [dataclasses.replace(r, slice_id=name) for name in live for r in kpi_rows(1)]
        got = self.reading([*kpi_rows(10), *pairs], runs(IDS[:11]))
        return got["slices"], got["refused"], self.waiting

    def test_heir_in_the_middle_is_no_cover(self):
        gap = (10, [self.GAP + "s10"], [])
        for name, h2 in (("passed", self.DONE), ("blocked", {"finished": True, "status": "BLOCKED"}),
                         ("not judged", {"finished": True, "status": "GREEN"})):
            with self.subTest(name):
                self.assertEqual(self.middle("h1", h2=h2), gap)
        with self.subTest("a third heir"):
            more = [self.handed("h2", "h3")]
            self.assertEqual(self.middle("h1", "h2", events=more, h3=self.DONE), gap)
            self.assertEqual(self.middle("h3", events=more, h3=self.DONE), (11, [], []))
        with self.subTest("the last heir has a pair"):  # it alone counts, with or without one in the middle
            self.assertEqual(self.middle("h2"), (11, [], []))
            self.assertEqual(self.middle("h1", "h2"), (11, [], []))
            self.assertEqual(self.middle("h2", h2={"status": "RUNNING"}), (11, [], []))  # a pair decides, also in a new run

    def test_slice_waits_with_its_last_heir_not_the_middle(self):
        for name, more in (("running", {"h2": {"status": "RUNNING"}}), ("review", {"events": [self.review("h2")]})):
            with self.subTest(name):
                self.assertEqual(self.middle("h1", **more), (10, [], ["s10"]))
        kpi = [*kpi_rows(10), *(dataclasses.replace(r, slice_id="h1") for r in kpi_rows(1))]
        self.assertEqual(self.refused(kpi, runs(IDS[:11]), T0 + timedelta(hours=25)),
                         ([self.LATE + "s10 (25.0 hours)"], []))

    def test_middle_heir_that_n6_ran_counts_for_itself_alone(self):
        self.middle("h1")
        kpi = [*kpi_rows(10), *(dataclasses.replace(r, slice_id="h1") for r in kpi_rows(1))]
        got = self.reading(kpi, runs([*IDS[:11], "h1"]))
        self.assertEqual((got["slices"], got["refused"]), (11, [self.GAP + "s10"]))

    def test_handover_circle_refuses(self):
        self.conveyor(self.handed("s10", "h1"), self.handed("h1", "s10"), h1=self.DONE)
        self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:11])), ([self.GAP + "s10"], []))
        pair = [dataclasses.replace(r, slice_id="h1") for r in kpi_rows(1)]  # a pair inside the circle is no cover
        self.assertEqual(self.refused([*kpi_rows(10), *pair], runs(IDS[:11])), ([self.GAP + "s10"], []))
        self.conveyor(self.handed("s10", "s10"))
        self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:11])), ([self.GAP + "s10"], []))

    def test_more_than_ten_handovers_refuse(self):
        for steps, want in ((10, []), (11, [self.GAP + "s10"])):
            with self.subTest(steps):
                chain = ["s10", *(f"h{i}" for i in range(steps))]
                self.conveyor(*map(self.handed, chain, chain[1:]), **{h: self.DONE for h in chain})
                pair = [dataclasses.replace(r, slice_id=chain[-1]) for r in kpi_rows(1)]
                self.assertEqual(self.refused([*kpi_rows(10), *pair], runs(IDS[:11])), (want, []))

    def test_status_not_judged_refuses(self):
        for status in ("GREEN", "INTEGRATED", "DEAD", "MISSING", "chained check x pending", "handed to s00"):
            with self.subTest(status=status):
                self.conveyor(s10={"finished": True, "status": status})
                self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:11])), ([self.GAP + "s10"], []))
        for status in (None, 7, []):  # no lane state at all: the count of defects refuses too, as before
            with self.subTest(status=status):
                self.conveyor(s10={"finished": True, "status": status})
                refused, waiting = self.refused(kpi_rows(10), runs(IDS[:11]))
                self.assertEqual((len(refused), refused[-1], waiting), (2, self.GAP + "s10", []))

    def test_blocked_check_that_reads_like_pending_refuses(self):
        # the verdict is block, only its words end like those of a pending check
        landed = {"event": "chain", "src": "s10", "step": "TRAIN-LANDED", "id": "INT-TRAIN1"}
        self.conveyor(landed, **{"INT-TRAIN1": {"finished": True, "status": "x pending"}})
        self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:11])), ([self.GAP + "s10"], []))

    def test_unreadable_events_refuse_every_gap(self):
        def broken(name, change):
            with self.subTest(name):
                self.conveyor(self.review("s10"), self.handed("s11", "s00"))
                self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:12])), ([], ["s10"]))
                change()
                refused, waiting = self.refused(kpi_rows(10), runs(IDS[:12]))
                self.assertEqual((refused[1:], waiting), ([self.GAP + "s10 s11"], []))
                self.assertTrue(refused[0].startswith(self.BLIND), refused[0][:80])
                return refused[0].removeprefix(self.BLIND)

        def write(data, path=None):
            return lambda: (path or self.events).write_bytes(data)

        backlog = self.tmp / "backlog.json"
        self.assertEqual(broken("no event log", self.events.unlink), "events.jsonl is not there")
        self.assertEqual(broken("no slices", backlog.unlink), "backlog.json does not read: backlog.json is not there")
        broken("slices are no JSON", write(b"{", backlog))
        broken("half a line", write(b'{"event": "chain"'))
        broken("no JSON", write(b"x\n"))
        broken("no object", write(b"[]\n"))
        broken("no utf-8", write(b"\xff\n"))
        broken("no utf-8 inside a text", write(b'{"event": "note", "text": "\xff"}\n'))
        broken("only NUL", write(b"\0\0"))
        broken("nested too deep", write(b"[" * 200_000 + b"\n"))
        broken("autopilot is no JSON", write(b"{", self.tmp / "autopilot.json"))
        (self.tmp / "autopilot.json").unlink()
        broken("a directory", lambda: (self.events.unlink(), self.events.mkdir()))

    def test_event_with_odd_cells_is_no_handover(self):
        # it reads, but it hands nothing over: both slices are ended without rows
        self.conveyor({"event": "chain", "src": "s10", "step": ["REBASE"], "id": "s00"},
                      {"event": "chain", "src": ["s11"], "step": "FIX", "id": "s00"})
        self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:12])), ([self.GAP + "s10 s11"], []))

    def test_unreadable_events_refuse_without_a_gap_too(self):
        self.conveyor()
        self.events.unlink()
        self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:10])), ([self.BLIND + "events.jsonl is not there"], []))

    def test_event_log_over_the_cap_refuses(self):
        self.conveyor(self.review("s10"), self.review("s10"))
        size = max(p.stat().st_size for p in self.tmp.iterdir())
        with mock.patch.object(gate, "MAX_EVENTS_BYTES", size):
            self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:11])), ([], ["s10"]))
        with self.events.open("ab") as handle:
            handle.write(b"\n" * (size + 1 - self.events.stat().st_size))
        with mock.patch.object(gate, "MAX_EVENTS_BYTES", size):
            self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:11])),
                             ([f"{self.BLIND}events.jsonl: over the {size} byte cap", self.GAP + "s10"], []))
        self.assertEqual(gate.MAX_EVENTS_BYTES, 64 * 1024 * 1024)

    def test_event_log_on_the_network_is_not_read(self):
        self.conveyor(self.review("s10"))
        self.events = Path("//host/share/events.jsonl")
        with mock.patch.object(gate.os.path, "realpath", wraps=os.path.realpath) as asked:
            refused, waiting = self.refused(kpi_rows(10), runs(IDS[:11]))
        self.assertEqual({Path(call.args[0]) for call in asked.call_args_list}, {self.lanes})
        self.assertIn("a UNC, extended-length or device path; not read", refused[0])
        self.assertEqual((refused[-1], waiting), (self.GAP + "s10", []))

    def test_without_the_event_log_every_gap_refuses(self):
        self.conveyor(self.review("s10"), self.handed("s11", "s00"))
        self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:12]), events=False), ([self.GAP + "s10 s11"], []))

    def test_false_pass_of_an_heir_is_seen(self):
        bad = [dataclasses.replace(r, slice_id="h1", post_accept_defects=1, security_incidents=2) if r.source == "n6"
               else dataclasses.replace(r, slice_id="h1") for r in kpi_rows(1)]
        kpi = [*kpi_rows(11), *bad]
        lanes = {"h1": self.DONE, "h2": self.DONE}
        # s11 has no rows, s10 has its own pair: the heir's row is read for both, also one on the way to a later heir,
        # and also when the heir has the n6 row alone
        for name, src, rows_, events in (("covered", "s11", kpi, [self.handed("s11", "h1")]),
                                         ("own pair", "s10", kpi, [self.handed("s10", "h1")]),
                                         ("on the way", "s11", kpi, [self.handed("s11", "h1"), self.handed("h1", "h2")]),
                                         ("n6 row alone", "s11", kpi[:-2] + kpi[-1:], [self.handed("s11", "h1")])):
            with self.subTest(name):
                self.conveyor(*events, **lanes)
                got = self.reading(rows_, runs([*IDS[:10], src]))
                self.assertEqual((got["false_pass"], got["security"]), (["h1"], 2))
                self.assertEqual(got["refused"], [self.GAP + "s11"] if name in ("on the way", "n6 row alone") else [])
        self.conveyor(**lanes)  # nobody's heir: not read
        got = self.reading(kpi, runs(IDS[:11]))
        self.assertEqual((got["false_pass"], got["security"]), ([], 0))

    def test_defect_of_an_heir_after_its_row_is_a_false_pass(self):
        pair = [dataclasses.replace(r, slice_id="h1") for r in kpi_rows(1)]
        self.conveyor(self.handed("s10", "h1"), h1=self.DONE, h1FIX1=self.DONE)
        self.assertEqual(self.reading([*kpi_rows(10), *pair], runs(IDS[:11]))["false_pass"], ["h1"])

    def test_ten_slices_are_still_needed(self):
        self.conveyor(self.review("s09"), self.handed("s10", "s00"))
        got = self.reading(kpi_rows(9), runs(IDS[:11]))
        self.assertEqual((got["slices"], got["refused"], self.waiting), (9, [], ["s09"]))
        shadow, _, drills, done = inputs()
        for n, want in ((9, (gate.NOT_READY, ["9 paired slices, needs 10"])), (10, (gate.READY, []))):
            self.conveyor(self.review("s11"), self.handed("s12", "s00"))
            got = self.reading(kpi_rows(n), runs([*IDS[:n], "s11", "s12"]))
            verdict = check(shadow, {"R17R18": got}, drills, done)["R17R18"]
            self.assertEqual(verdict[0], want[0])
            self.assertEqual(len(verdict[1]), len(want[1]), verdict[1])

    # -- N6E8PEND1FIX2: the trail first, then its last lane alone -----------------------------------------

    BLOCKED = {"finished": True, "status": "BLOCKED"}
    RUNNING = {"status": "RUNNING"}
    UNCLEAR = "N6-run slice with an unclear handover: "

    def chains(self, **declared):
        """Rewrite backlog.json: ``declared`` over an empty chain for every lane; None leaves the lane out."""
        states = {**dict.fromkeys(json.loads(self.lanes.read_text(encoding="utf-8")), ()), **declared}
        (self.tmp / "backlog.json").write_text(json.dumps(
            {"slices": [{"id": i, "chain": list(c)} for i, c in states.items() if c is not None]}), encoding="utf-8")

    @staticmethod
    def pair(name, **n6):
        return [dataclasses.replace(r, slice_id=name, **(n6 if r.source == "n6" else {})) for r in kpi_rows(1)]

    def test_state_of_a_middle_heir_never_ends_the_trail(self):
        gap = (10, [self.GAP + "s10"], [])
        blocked = {"before": [self.review("h1")], "CLREV-h1": self.BLOCKED}
        for name, more in (("blocked check", blocked), ("running", {"h1": self.RUNNING}),
                           ("pending check", {"before": [self.review("h1")]})):
            for live in ((), ("h1",)):
                with self.subTest(name, live=live):
                    self.assertEqual(self.middle(*live, **dict(more)), gap)
                    self.assertEqual(self.middle(*live, "h2", **dict(more)), (11, [], []))
                    self.assertEqual(self.middle(*live, **more, h2=self.RUNNING), (10, [], ["s10"]))
                    got = self.reading([*kpi_rows(10), *self.pair("h2", security_incidents=3, post_accept_defects=1)],
                                       runs(IDS[:11]))
                    self.assertEqual((got["security"], got["false_pass"]), (3, ["h2"]))
        with self.subTest("no lane state"):
            self.conveyor(self.handed("s10", "h1"), self.handed("h1", "h2"), h2=self.DONE)
            self.assertEqual(self.refused([*kpi_rows(10), *self.pair("h2")], runs(IDS[:11])), ([], []))

    def test_first_lane_with_a_blocked_check_is_followed(self):
        for name, s10 in (("blocked check", self.DONE), ("running", self.RUNNING)):
            with self.subTest(name):
                self.conveyor(self.review("s10"), self.handed("s10", "h1"), h1=self.DONE, s10=s10,
                              **{"CLREV-s10": self.BLOCKED})
                self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:11])), ([self.GAP + "s10"], []))
                self.assertEqual(self.refused([*kpi_rows(10), *self.pair("h1")], runs(IDS[:11])), ([], []))

    def test_unclear_trail_refuses_a_slice_with_its_own_pair(self):
        with self.subTest("circle"):
            self.conveyor(self.handed("s00", "h1"), self.handed("h1", "s00"), h1=self.DONE)
            self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:10])), ([self.UNCLEAR + "s00"], []))
            self.conveyor(self.handed("s00", "s00"))
            self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:10])), ([self.UNCLEAR + "s00"], []))
        for steps, want in ((10, []), (11, [self.UNCLEAR + "s00"]), (12, [self.UNCLEAR + "s00"])):
            with self.subTest(steps=steps):
                chain = ["s00", *(f"h{i}" for i in range(1, steps + 1))]
                self.conveyor(*map(self.handed, chain, chain[1:]), **{h: self.DONE for h in chain})
                got = self.reading([*kpi_rows(10), *self.pair(chain[-1], security_incidents=3)], runs(IDS[:10]))
                self.assertEqual((got["refused"], got["security"]), (want, 3))

    def test_heir_not_in_the_lane_file_yet(self):
        self.conveyor(self.handed("s00", "s00RB"), self.handed("s10", "s10RB"))  # queued: no lane state is written
        self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:11])), ([], ["s10"]))  # s00 has its own pair
        self.assertEqual(self.refused([*kpi_rows(10), *self.pair("s10RB")], runs(IDS[:11])), ([self.GAP + "s10"], []))

    def test_two_heirs_of_one_lane_refuse(self):
        lanes = {"h1": self.DONE, "h2": self.DONE, "h3": self.DONE}
        rows_ = [*kpi_rows(10), *self.pair("h1", security_incidents=1), *self.pair("h2", security_incidents=2)]
        two = [self.handed("h3", "h1"), self.handed("h3", "h2")]
        for name, src, want in (("own pair", "s00", self.UNCLEAR), ("no pair", "s10", self.GAP)):
            for where, events in (("the slice", [self.handed(src, "h1"), self.handed(src, "h2")]),
                                  ("an heir", [self.handed(src, "h3"), *two])):
                with self.subTest(name, where=where):
                    self.conveyor(*events, **lanes)
                    got = self.reading(rows_, runs(sorted({*IDS[:10], src})))
                    self.assertEqual((got["refused"], got["security"]), ([want + src], 3))  # both are read
        self.conveyor(self.handed("s10", "h1"), self.handed("s10", "h1"), **lanes)  # said twice, one heir
        self.assertEqual(self.refused(rows_, runs(IDS[:11])), ([], []))

    def test_rebase_of_an_integration_hands_over_what_it_carries(self):
        def landing(step, src, name):
            return {"event": "chain", "src": src, "step": step, "id": name}

        for name, more in (("INT", []), ("INT rerun", [landing("INT-RERUN", "INT-s10", "INT2")])):
            with self.subTest(name):
                last = more[-1]["id"] if more else "INT-s10"
                self.conveyor(landing("INT", "s10,s11", "INT-s10"), *more, self.handed(last, "h1"),
                              h1=self.DONE, **{last: self.BLOCKED})
                self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:12])), ([self.GAP + "s10 s11"], []))
                self.assertEqual(self.refused([*kpi_rows(10), *self.pair("h1")], runs(IDS[:12])), ([], []))

    def test_slice_waits_from_the_later_run(self):
        self.conveyor(self.handed("s10", "h1"), self.review("h1"), h1=self.DONE)
        now = T0 + timedelta(hours=26)
        for name, own, heir, want in (
                ("slice run after now", now + timedelta(hours=1), now - timedelta(hours=1), ([self.GAP + "s10"], ["h1"])),
                ("heir run after now", now - timedelta(hours=1), now + timedelta(hours=1), ([self.GAP + "h1 s10"], [])),
                ("old heir run", now - timedelta(hours=1), T0, ([self.LATE + "h1 (26.0 hours)"], ["s10"])),
                ("both old", T0, T0, ([self.LATE + "h1 (26.0 hours) s10 (26.0 hours)"], []))):
            with self.subTest(name):
                limited = [*runs(IDS[:10]), *runs(["s10"], own), *runs(["h1"], heir)]
                self.assertEqual(self.refused(kpi_rows(10), limited, now), want)

    def test_only_a_check_of_the_chain_waits(self):
        gap, waits = ([self.GAP + "s10"], []), ([], ["s10"])
        chained = self.review("s10")
        passed, no_pass = {"CLREV-s10": self.DONE}, {"CLREV-s10": {"finished": True, "status": "GREEN"}}
        train = {"event": "chain", "src": "s10", "step": "TRAIN", "id": "INT-TRAIN1"}
        parked = {**train, "step": "TRAIN-PARKED"}
        both = ("CLREV", "CDX")
        for name, events, lanes, declared, want in (
                ("unknown chain", [], {}, None, gap),
                ("unknown chain, the check passed", [chained], passed, None, gap),
                ("unknown chain, the check runs", [chained], {}, None, waits),
                ("nothing chained yet", [], {}, both, waits),
                ("second check not chained yet", [chained], passed, both, waits),
                ("check ended without a verdict", [chained], no_pass, ("CLREV",), gap),
                ("on the train", [train], {}, ("INT",), waits),
                ("train parked", [parked], {"INT-TRAIN1": {"finished": True, "status": "GREEN"}}, ("INT",), waits),
                ("train waits for its CI", [parked], {"INT-TRAIN1": {"finished": True, "status": "CI_PENDING"}}, ("INT",), waits),
                ("refused chain", [{"event": "chain_refused", "src": "s10"}], {}, (), gap),
                ("second review", [{**chained, "tekinc": 1}], passed, ("CLREV",), gap)):
            with self.subTest(name):
                self.conveyor(*events, **lanes)
                self.chains(s10=declared)
                self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:11])), want)

    # -- what no longer refuses ------------------------------------------------------------------------

    def test_waiting_slice_is_named_and_not_counted(self):
        self.conveyor(self.review("s10"), s11={"status": "RUNNING"})
        got = self.reading(kpi_rows(10), runs(IDS[:12]))
        self.assertEqual((got["slices"], got["refused"], self.waiting), (10, [], ["s10", "s11"]))
        self.assertEqual(got, {**self.reading(kpi_rows(10), runs(IDS[:10]))})  # nothing else in the reading moves
        # a half pair does not count either, and its n6 row is still read
        half = dataclasses.replace(kpi_rows(1)[1], slice_id="s10", security_incidents=1)
        got = self.reading([*kpi_rows(10), half], runs(IDS[:12]))
        self.assertEqual((got["slices"], got["security"], self.waiting), (10, 1, ["s10", "s11"]))

    def test_handed_slice_is_covered_by_its_heir_once(self):
        pair = [dataclasses.replace(r, slice_id="h2") for r in kpi_rows(1)]
        # s10 and s11 go to one heir, s12 to a slice that N6 ran itself
        self.conveyor(self.handed("s10", "h1"), self.handed("h1", "h2"), self.handed("s11", "h2"),
                      self.handed("s12", "s00"), h1=self.DONE, h2=self.DONE)
        got = self.reading([*kpi_rows(9), *pair], runs([*IDS[:9], "s10", "s11", "s12"]))
        self.assertEqual((got["slices"], got["refused"], self.waiting), (10, [], []))
        got = self.reading([*kpi_rows(9), *pair], runs([*IDS[:9], "s10", "h2"]))  # the heir is an N6-run slice too
        self.assertEqual((got["slices"], got["refused"]), (10, []))

    # N6ROWS1: the prescreen's hand-over and the checks that were queued by hand

    SRC_PS = ({"event": "autofix_queued", "src": "s10", "id": "s10-PS", "route": "ön tarama"},
              {"event": "chain_refused", "src": "s10", "reason": "prescreen fix queued"})

    def indexed(self):
        """What the chain index says of s10 on the same files."""
        states = json.loads(self.lanes.read_text(encoding="utf-8"))
        events = tuple(json.loads(line) for line in self.events.read_text(encoding="utf-8").split("\n") if line)
        snap = n6_shadow.Snapshot(lanes=states, events=events, reports={}, declared={i: () for i in states})
        return n6_shadow.chain_index(snap).get("s10")

    def test_prescreen_fix_takes_the_slice_over_in_index_and_gate(self):
        lanes = {"s10-PS": self.DONE}
        pair = [dataclasses.replace(r, slice_id="s10-PS") for r in kpi_rows(1)]
        for name, events in (("alone", self.SRC_PS), ("and on", (*self.SRC_PS, self.handed("s10-PS", "h2")))):
            with self.subTest(name):
                self.conveyor(*events, h2=self.DONE, **lanes)
                self.assertIn("handed to s10-PS", str(self.indexed()))
        self.conveyor(*self.SRC_PS, **lanes)
        got = self.reading([*kpi_rows(10), *pair], runs(IDS[:11]))
        self.assertEqual((got["slices"], got["refused"], self.waiting), (11, [], []))
        got = self.reading([*kpi_rows(10), *pair], runs([*IDS[:11], "s10-PS"]))  # N6 ran both: one slice, once
        self.assertEqual((got["slices"], got["refused"]), (11, []))
        # the heir has no pair yet: still in work it waits, ended it is a gap
        self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:11])), ([self.GAP + "s10"], []))
        self.conveyor(*self.SRC_PS, **{"s10-PS": {"status": "RUNNING"}})
        self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:11])), ([], ["s10"]))
        # what is wrong with the heir is read as before
        bad = [pair[0], dataclasses.replace(pair[1], security_incidents=1)]
        self.conveyor(*self.SRC_PS, **lanes)
        self.assertEqual(self.reading([*kpi_rows(10), *bad], runs(IDS[:11]))["security"], 1)

    def test_neg_half_a_prescreen_pair_covers_nothing(self):
        pair = [dataclasses.replace(r, slice_id="s10-PS") for r in kpi_rows(1)]
        queued, refused = self.SRC_PS
        for name, events in (("autofix alone", [queued]), ("refused alone", [refused]),
                             ("another route", [{**queued, "route": "blok"}, refused]),
                             ("another reason", [queued, {**refused, "reason": "no report"}]),
                             ("another slice", [queued, {**refused, "src": "s11"}])):
            with self.subTest(name):
                self.conveyor(*events, **{"s10-PS": self.DONE})
                got = self.reading([*kpi_rows(10), *pair], runs(IDS[:11]))
                self.assertEqual((got["slices"], got["refused"], self.waiting), (10, [self.GAP + "s10"], []))
                self.assertNotIn("handed to", str(self.indexed()))

    def declare(self, *chain):
        (self.tmp / "backlog.json").write_text(json.dumps({"slices": [
            {"id": i, "chain": list(chain) if i == "s10" else []} for i in IDS[:20]]}), encoding="utf-8")

    @staticmethod
    def finish(lane, status="PASS"):
        return {"event": "finish", "lane": lane, "status": status}

    def test_slice_waits_for_a_check_that_was_queued_by_hand(self):
        waits, gap = ([], ["s10"]), ([self.GAP + "s10"], [])
        for name, chain, lanes, want in (
                ("a running check", (), {"CLREV-s10": {"status": "RUNNING"}}, waits),
                ("a check of a longer name", (), {"CLREV-s10X": {"status": "RUNNING"}}, gap),
                ("the last run of a check", (), {"CDX-s10": self.DONE, "CDX-s10R2": {"status": "RUNNING"}}, waits),
                ("an ended check", (), {"CLREV-s10": self.DONE}, gap),
                ("one declared check is still to come", ("CLREV", "CDX"), {"CLREV-s10": self.DONE}, waits),
                ("both are there", ("CLREV", "CDX"), {"CLREV-s10": self.DONE, "CDX-s10": self.DONE}, gap),
                ("it ended with no verdict: nothing is to come", ("CLREV",),
                 {"CLREV-s10": {"finished": True, "status": "GREEN"}}, gap)):
            with self.subTest(name):
                self.conveyor(*(self.finish(n, s["status"]) for n, s in lanes.items() if s.get("finished")), **lanes)
                self.declare(*chain)
                self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:11])), want)

    def writer_read(self, path):
        """The same files as the gate reads, and the reports it does not see: every one blocks in an odd form."""
        if path.parent.name == "reports":
            return "STATUS: BLOCKED: two findings\n"
        return (self.tmp / path.name).read_text(encoding="utf-8")

    def test_writer_and_gate_answer_the_same_for_a_check_queued_by_hand(self):
        """N6ROWS1FIX: one chain index over the same files, and neither side needs a report to read it."""
        refused = {"event": "chain_refused", "src": "s10", "reason": "report has a finding line"}
        lent = {"finished": True, "status": "PASS", "healed_by": "CDX-s11"}
        heal = {"event": "heal", "lane": "CDX-s10", "was": "BLOCKED", "status": "PASS", "by": "CDX-s11"}
        ours, both = [refused, self.finish("CLREV-s10")], {"CLREV-s10": self.DONE, "CDX-s10": lent}
        blocks, waits, gap = ("block", "chained check CDX-s10 BLOCKED"), ([], ["s10"]), ([self.GAP + "s10"], [])
        full = ("CLREV", "CDX", "INT")
        for name, chain, events, lanes, writer, reader in (
                ("healed", full, [*ours, self.finish("CDX-s10", "BLOCKED"), heal], both, blocks, gap),
                ("healed, no landing", full[:2], [*ours, self.finish("CDX-s10", "BLOCKED"), heal], both, blocks, gap),
                ("its own pass", full, [*ours, self.finish("CDX-s10")], both,
                 ("excluded", "chained check declared chain pending"), waits),
                ("no finish event", full, [*ours, heal], both,
                 ("excluded", "chained check CDX-s10 without a finish event pending"), gap),
                ("only a landing declared", ("INT",), [refused], {},
                 ("excluded", "chained check refused chain pending"), gap)):
            with self.subTest(name):
                self.conveyor(*events, **lanes)
                self.declare(*chain)
                snap = n6_shadow.load("", read=self.writer_read)
                self.assertEqual(n6_shadow.conveyor_verdict(snap, "s10"), writer)
                self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:11])), reader)

    def test_writer_and_gate_answer_the_same_whatever_status_was_lent(self):
        """N6ROWS1FIX2: the lane file's status of a check queued by hand is asked by neither side."""
        text, waits, gap = "chained check CDX-s10 ", ([], ["s10"]), ([self.GAP + "s10"], [])
        for chain in (("CLREV", "CDX"), ()):
            for status in ("COMPLETE", "DONE", "GREEN", "OK", "PASS", "SOMETHING"):
                for last, writer, reader in (
                        ("BLOCKED", ("block", text + "BLOCKED"), gap), ("PASS", ("pass", "lane finished PASS"), gap),
                        ("MISSING", ("excluded", text + "without a report pending"), waits),
                        ("DEAD", ("excluded", text + "without a report pending"), waits)):
                    with self.subTest(chain=chain, status=status, last=last):
                        self.conveyor(self.finish("CLREV-s10"), self.finish("CDX-s10", last),
                                      **{"CLREV-s10": self.DONE, "CDX-s10": {"finished": True, "status": status}})
                        self.declare(*chain)
                        snap = n6_shadow.load("", read=self.writer_read)
                        self.assertEqual(n6_shadow.conveyor_verdict(snap, "s10"), writer)
                        self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:11])), reader)

    def test_a_late_report_is_waited_for_in_every_order_of_the_lane_file(self):
        """N6ROWS1FIX2: of two checks with no result, the one whose report may still come names the wait."""
        stopped = {"event": "codex_stop", "lane": "CDX-s10"}
        for names in (("CLREV-s10", "CDX-s10"), ("CDX-s10", "CLREV-s10")):
            with self.subTest(names=names):
                self.conveyor(self.finish("CLREV-s10", "MISSING"), stopped,
                              **{name: {"finished": True, "status": "MISSING"} for name in names})
                self.declare("CLREV", "CDX")
                snap = n6_shadow.load("", read=self.writer_read)
                self.assertEqual(n6_shadow.conveyor_verdict(snap, "s10"),
                                 ("excluded", "chained check CLREV-s10 without a report pending"))
                self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:11])), ([], ["s10"]))

    # N6ROWS2: a chain refused behind a passed review, and an heir that is queued and not started

    STOPPED = {"event": "chain_refused", "src": "s10", "reason": "CLREV-s10 report has a finding line"}
    DAY = T0 + timedelta(hours=24)
    TICK = timedelta(microseconds=1)

    def stopped(self, *events, **lanes):
        """s10 with CLREV and CDX declared, whose chain was refused behind a CLREV that ended PASS."""
        self.conveyor(self.review("s10"), self.finish("CLREV-s10"), *events, self.STOPPED,
                      **{"CLREV-s10": self.DONE, **lanes})
        self.declare("CLREV", "CDX")

    def verdict_of_s10(self):
        return n6_shadow.conveyor_verdict(n6_shadow.load("", read=self.writer_read), "s10")

    def test_neg_a_refused_chain_behind_a_blocked_review_is_no_waiting(self):
        gap, refused = ([self.GAP + "s10"], []), ("excluded", "chained check refused chain pending")
        by_hand = {"CDX-s10": self.DONE, "CDX-s10R2": self.DONE}
        for name, events, lanes, writer in (
                ("the lane file says BLOCKED", [self.finish("CLREV-s10", "BLOCKED")], {"CLREV-s10": self.BLOCKED},
                 ("block", "chained check CLREV-s10 BLOCKED")),
                ("healed: only its finish event says BLOCKED", [self.finish("CLREV-s10", "BLOCKED")], {}, refused),
                ("its finish event gives no verdict", [self.finish("CLREV-s10", "GREEN")], {}, refused),
                ("queued by hand, blocked", [self.finish("CDX-s10", "BLOCKED")], {"CDX-s10": self.DONE},
                 ("block", "chained check CDX-s10 BLOCKED"))):
            with self.subTest(name):
                self.stopped(*events, **lanes)
                self.assertEqual(self.verdict_of_s10()[0], writer[0])
                self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:11])), gap)
        with self.subTest("a run that a later one replaced was blocked"):
            self.conveyor(self.finish("CDX-s10", "BLOCKED"), self.finish("CDX-s10R2"), self.STOPPED, **by_hand)
            self.declare("CLREV", "CDX")
            self.assertEqual(self.verdict_of_s10(), refused)
            self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:11])), gap)
            self.conveyor(self.finish("CDX-s10"), self.finish("CDX-s10R2"), self.STOPPED, **by_hand)
            self.declare("CLREV", "CDX")
            self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:11])), ([], ["s10"]))
        with self.subTest("a passed review and one without a finish event"):
            self.conveyor(self.review("s10"), {**self.review("s10"), "id": "CLREV-again"}, self.finish("CLREV-again"),
                          self.STOPPED, **{"CLREV-s10": self.DONE, "CLREV-again": self.DONE})
            self.declare("CLREV", "CDX")
            self.assertEqual(self.verdict_of_s10(), refused)
            self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:11])), gap)
        with self.subTest("blocked, under a name that only its chain event ties to the slice"):
            self.conveyor(self.finish("CLREV-s10"), {**self.review("s10"), "id": "CLREV-again"},
                          self.finish("CLREV-again", "BLOCKED"), self.STOPPED,
                          **{"CLREV-s10": self.DONE, "CLREV-again": self.DONE})
            self.declare("CLREV", "CDX")
            self.assertEqual(self.verdict_of_s10(), refused)
            self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:11])), gap)
        with self.subTest("the slice itself has no verdict: another reason than the refused chain"):
            self.conveyor(self.finish("CLREV-s10"), s10={"finished": True, "status": "GREEN"},
                          **{"CLREV-s10": self.DONE})
            self.declare("CLREV", "CDX")
            self.assertEqual(self.verdict_of_s10(), ("excluded", "status GREEN is not judged in the shadow stage"))
            self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:11])), gap)
        with self.subTest("only the review of another slice passed"):
            self.conveyor(self.review("s11"), self.finish("CLREV-s11"), self.STOPPED, **{"CLREV-s11": self.DONE})
            self.declare("CLREV", "CDX")
            self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:11])), gap)

    def test_neg_a_refused_chain_older_than_a_day_is_refused(self):
        self.stopped()
        self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:11]), self.DAY), ([], ["s10"]))
        self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:11]), self.DAY + self.TICK),
                         ([self.LATE + "s10 (24.0 hours)"], []))

    def test_neg_a_queued_heir_older_than_a_day_is_refused(self):
        for name, events in (("rebase", (self.handed("s10", "s10RB"),)), ("prescreen", self.SRC_PS)):
            with self.subTest(name):
                self.conveyor(*events)
                self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:11]), self.DAY), ([], ["s10"]))
                self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:11]), self.DAY + self.TICK),
                                 ([self.LATE + "s10 (24.0 hours)"], []))

    def test_neg_two_heirs_stay_a_doubt(self):
        for name, events in (("two rebases", (self.handed("s10", "h1"), self.handed("s10", "h2"))),
                             ("a prescreen and a rebase", (*self.SRC_PS, self.handed("s10", "h1"))),
                             ("a circle", (self.handed("s10", "h1"), self.handed("h1", "s10")))):
            with self.subTest(name):  # no heir is in the lane file
                self.conveyor(*events)
                self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:11])), ([self.GAP + "s10"], []))

    def test_neg_a_queued_heir_without_a_lane_id_is_a_gap(self):
        for heir in (None, 7, ["h1"], "", "h 1", "h1\n", "../h1", "h" * 65):
            with self.subTest(heir=heir):
                self.conveyor(self.handed("s10", heir))
                self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:11])), ([self.GAP + "s10"], []))
        with self.subTest("no id at all"):
            self.conveyor({"event": "chain", "src": "s10", "step": "REBASE"})
            self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:11])), ([self.GAP + "s10"], []))

    def test_neg_an_heir_that_n6_ran_itself_is_no_queued_one(self):
        self.conveyor(self.handed("s10", "h1"))  # h1 is counted and in no lane file: nothing says who has its work
        got = self.refused(kpi_rows(10), runs([*IDS[:11], "h1"]))
        self.assertEqual(got, (["N6-run slice not in the lane file: h1", self.GAP + "h1"], ["s10"]))

    def test_neg_a_waiting_slice_adds_nothing_to_the_count(self):
        shadow, _, drills, done = inputs()
        for name, made in (("refused chain", self.stopped), ("queued", lambda: self.conveyor(self.handed("s10", "h1"))),
                           ("queued prescreen fix", lambda: self.conveyor(*self.SRC_PS))):
            for n, want in ((9, "NOT_READY"), (10, "READY")):
                with self.subTest(name, pairs=n):
                    made()
                    got = self.reading(kpi_rows(n), runs([*IDS[:n], "s10"]))
                    self.assertEqual((got["slices"], got["refused"], self.waiting), (n, [], ["s10"]))
                    self.assertEqual(got, self.reading(kpi_rows(n), runs(IDS[:n])))
                    self.assertEqual(check(shadow, {"R17R18": got}, drills, done)["R17R18"][0], want)

    def test_queued_review_with_finish_event_refused(self):
        """Its finish event says it ended, whatever the lane file still says: no review to wait for."""
        ended, passed = self.finish("CDX-s10", "BLOCKED"), self.finish("CDX-s10R2")
        for log, want in (((ended, passed), ([self.GAP + "s10"], [])), ((passed,), ([], ["s10"]))):
            with self.subTest(finishes=len(log)):
                self.conveyor(*log, self.STOPPED, **{"CDX-s10": {"status": "RUNNING"}, "CDX-s10R2": self.DONE})
                self.declare("CLREV", "CDX")
                self.assertEqual(self.verdict_of_s10(), ("excluded", "chained check refused chain pending"))
                self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:11])), want)

    def test_a_refused_chain_after_a_pass_waits(self):
        by_hand = {"CDX-s10": {"status": "RUNNING"}}
        for name, made in (("chained", self.stopped),
                           ("the second review was queued by hand", lambda: self.stopped(**by_hand))):
            with self.subTest(name):
                made()
                self.assertEqual(self.verdict_of_s10()[0], "excluded")
                self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:11])), ([], ["s10"]))
        with self.subTest("the first review was queued by hand: no chain event names it"):
            self.conveyor(self.finish("CLREV-s10"), self.STOPPED, **{"CLREV-s10": self.DONE})
            self.declare("CLREV", "CDX")
            self.assertEqual(self.verdict_of_s10(), ("excluded", "chained check refused chain pending"))
            self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:11])), ([], ["s10"]))
        with self.subTest("an older run is still on its way: only finished reviews are asked"):
            self.conveyor(self.finish("CDX-s10R2"), self.STOPPED,
                          **{"CDX-s10": {"status": "RUNNING"}, "CDX-s10R2": self.DONE})
            self.declare("CLREV", "CDX")
            self.assertEqual(self.verdict_of_s10(), ("excluded", "chained check refused chain pending"))
            self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:11])), ([], ["s10"]))
        with self.subTest("blocked first, passed when it ran again: the last finish event counts"):
            self.conveyor(self.review("s10"), self.finish("CLREV-s10", "BLOCKED"), self.finish("CLREV-s10"),
                          self.STOPPED, **{"CLREV-s10": self.DONE})
            self.declare("CLREV", "CDX")
            self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:11])), ([], ["s10"]))

    def test_a_queued_heir_waits(self):
        for name, events, lanes in (
                ("rebase", (self.handed("s10", "s10RB"),), {}), ("prescreen", self.SRC_PS, {}),
                ("behind an heir that ended", (self.handed("s10", "h1"), self.handed("h1", "h2")), {"h1": self.DONE})):
            with self.subTest(name):
                self.conveyor(*events, **lanes)
                self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:11])), ([], ["s10"]))

    def test_slice_waits_with_its_heir(self):
        self.conveyor(self.handed("s10", "h1"), self.review("h1"), h1=self.DONE)
        late = T0 + timedelta(hours=25)
        self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:11])), ([], ["s10"]))
        self.assertEqual(self.refused(kpi_rows(10), runs(IDS[:11]), late), ([self.LATE + "s10 (25.0 hours)"], []))
        limited = [*runs(IDS[:11]), *runs(["h1"], self.SOON)]  # N6 ran the heir later: that run is the one that waits
        self.assertEqual(self.refused(kpi_rows(10), limited, late), ([], ["h1", "s10"]))

    def test_measures_of_the_heir_are_judged(self):
        slow = [dataclasses.replace(r, slice_id="h1", finish_seconds=9000.0 if r.source == "n6" else 60.0)
                for r in kpi_rows(1)]
        self.conveyor(self.handed("s10", "h1"), h1=self.DONE)
        self.assertEqual(self.reading([*kpi_rows(9), *slow], runs([*IDS[:9], "s10"]))["worse"], ["finish_seconds"])

    def test_cli_names_the_waiting_slices_on_stderr(self):
        shadow, _, drills, done = inputs()
        payload, db = self.tmp / "in.json", make_db(self.tmp / "kpi.db", kpi_rows(10))
        payload.write_text(json.dumps({"shadow": shadow, "drills": drills, "taken_over": done}), encoding="utf-8")
        for event in [*runs(["s10", "s11"], NOW - timedelta(hours=2)), *runs(["s12"])]:
            record_limited(db, event)
        self.conveyor(self.review("s10"), s11={"status": "RUNNING"}, s12=self.DONE)

        def cli(*more):
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = gate.main(["--input", str(payload), "--kpi-db", str(db), "--e8-start", str(START_FILE),
                                  "--lanes", str(self.lanes), *more])
            self.assertEqual(code, 0)
            return out.getvalue(), err.getvalue()

        log = ("--events", str(self.events))
        out, err = cli()
        self.assertIn(f"R17R18: NOT_READY\n  REASON: {self.GAP}s10 s11 s12\n", out)
        self.assertNotIn("waiting", err)
        self.assertIn(f"R17R18: NOT_READY\n  REASON: {self.GAP}s12\n", cli(*log)[0])
        self.conveyor(self.review("s10"), self.handed("s12", "s00"), s11={"status": "RUNNING"})
        out, err = cli(*log)
        self.assertIn("R17R18: READY\n", out)
        self.assertNotIn("INFO", out)
        self.assertEqual(err.split("\n")[1:], ["INFO: 2 N6-run slices waiting for its last review: s10 s11", ""])


if __name__ == "__main__":
    unittest.main()
