"""N6-WIRE2: the LIMITED-phase caller behind build/n6/LIMITED_ON (fakes only, injected clock)."""

import contextlib
import hashlib
import importlib.util
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from jarvis import n6_deps, n6_kpi, n6_lease, n6_notify, n6_sensors
from jarvis.notify import NotificationCore
from tests.test_conveyor import conveyor
from tests.test_n6_e8 import GOOD_SET, e8
from tests.test_n6_notify import Ledger
from tests.test_work_supervisor import _sit

_spec = importlib.util.spec_from_file_location(
    "n6_limited_run", Path(__file__).resolve().parents[1] / "scripts" / "n6_limited_run.py")
lr = importlib.util.module_from_spec(_spec)
sys.modules["n6_limited_run"] = lr  # dataclasses resolves annotations through sys.modules
_spec.loader.exec_module(lr)

TIERS = {"A-1": "T1", "B-2": "T2", "INT-3": "T1", "C-4": "T1"}
T, HEALTHY = 5000.0, n6_sensors.Reading(16.0, 40.0, 50.0)  # injected clock and sensor
SIGNOFF = "faz1-test"


def write_signed(n6, sid=SIGNOFF, signed_at="2026-12-01T00:00:00Z", opened_at="2026-12-02T00:00:00+00:00"):
    """N6GATE2 (K183): a valid Faz 1 sign-off plus a LIMITED_ON record bound to it (temp root only)."""
    (n6 / "signoff").mkdir(parents=True, exist_ok=True)
    (n6 / "signoff" / f"{sid}.json").write_text(json.dumps(
        {"id": sid, "decision": "K171", "signed_at": signed_at}), encoding="utf-8")
    (n6 / "LIMITED_ON").write_text(json.dumps(
        {"signoff_id": sid, "decision": "K171", "opened_at": opened_at}), encoding="utf-8")


class LimitedRun(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.n6 = self.root / "build" / "n6"
        self.n6.mkdir(parents=True)
        self.clock = 1000.0
        self.ran: list[str] = []
        self.status = "PASS"

    def on(self):
        write_signed(self.n6)  # K183: LIMITED_ON needs a signed record

    def backlog(self, *items):
        n6_deps.enqueue(self.n6 / "deps.json", items)

    def run_port(self, sid, lease):
        self.ran.append(sid)
        if isinstance(self.status, BaseException):
            raise self.status
        return self.status

    def ports(self, **kw):
        base = dict(now=lambda: self.clock, verify=lambda sha: True, tier=TIERS.get,
                    situation=lambda sid: _sit(), run=self.run_port, ttl_s=600.0)
        return lr.Ports(**{**base, **kw})

    def live(self):
        return n6_lease.live_slices(self.n6 / "lease.json", self.clock)

    def states(self):
        data = json.loads((self.n6 / "deps.json").read_text(encoding="utf-8"))
        return json.dumps(data)

    def test_switch_off_means_zero_actions(self):
        self.backlog(n6_deps.Item("A-1"))
        before = sorted(p.name for p in self.n6.iterdir())
        snap = self.states()

        def boom(*a, **k):
            raise AssertionError("an N6 port was called with the switch off")

        notes = lr.tick(self.root, lr.Ports(now=boom, verify=boom, tier=boom, situation=boom,
                                            run=boom, ttl_s=600.0, page=boom, stop=boom))
        self.assertEqual(notes, [])
        self.assertEqual(sorted(p.name for p in self.n6.iterdir()), before)
        self.assertEqual(self.states(), snap)

    def test_bare_limited_on_file_means_zero_actions(self):  # N6GATE2 (K183)
        self.backlog(n6_deps.Item("A-1"))
        (self.n6 / "LIMITED_ON").write_text("on 2026-11-14 by orchestrator\n", encoding="utf-8")
        before = sorted(p.name for p in self.n6.iterdir())
        snap = self.states()

        def boom(*a, **k):
            raise AssertionError("an N6 port was called with an unsigned LIMITED_ON")

        self.assertFalse(lr.switch_on(self.root))
        notes = lr.tick(self.root, lr.Ports(now=boom, verify=boom, tier=boom, situation=boom,
                                            run=boom, ttl_s=600.0, page=boom, stop=boom))
        self.assertEqual(notes, [])
        self.assertEqual(sorted(p.name for p in self.n6.iterdir()), before)
        self.assertEqual(self.states(), snap)

    def test_conveyor_pause_also_means_off(self):
        self.on()
        self.backlog(n6_deps.Item("A-1"))
        (self.root / "build" / "conveyor").mkdir(parents=True)
        (self.root / "build" / "conveyor" / "PAUSE").write_text("", encoding="utf-8")
        self.assertEqual(lr.tick(self.root, self.ports()), [])
        self.assertEqual(self.ran, [])

    def test_runs_one_t1_slice_end_to_end_and_releases(self):
        self.on()
        self.backlog(n6_deps.Item("A-1"), n6_deps.Item("C-4"))
        notes = lr.tick(self.root, self.ports())
        self.assertEqual(self.ran, ["A-1"])
        self.assertIn("A-1: PASS", notes)
        self.assertEqual(self.live(), frozenset())
        self.assertIn('"done"', self.states())
        self.assertTrue((self.n6 / "breaker.json").exists())

    def test_never_takes_t2_int_or_unknown_tier(self):
        self.on()
        self.backlog(n6_deps.Item("B-2"), n6_deps.Item("INT-3", is_int=True), n6_deps.Item("X-9"))
        snap = self.states()
        tier = lambda s: "INT" if s.startswith("INT") else TIERS.get(s)  # noqa: E731
        self.assertEqual(lr.tick(self.root, self.ports(tier=tier)), [])
        self.assertEqual(self.ran, [])
        self.assertEqual(self.states(), snap)  # untouched: still pending for the conveyor
        self.assertFalse((self.n6 / "lease.json").exists())

    def test_raising_tier_is_not_t1(self):
        self.on()
        self.backlog(n6_deps.Item("A-1"))

        def tier(s):
            raise OSError("tier unreadable")

        lr.tick(self.root, self.ports(tier=tier))
        self.assertEqual(self.ran, [])

    def test_switch_off_mid_tick_hands_back_without_running(self):
        self.on()
        self.backlog(n6_deps.Item("A-1"))

        def situation(sid):
            (self.n6 / "LIMITED_ON").unlink()
            return _sit()

        snap = self.states()
        notes = lr.tick(self.root, self.ports(situation=situation))
        self.assertIn("A-1: handed back (switch off)", notes)
        self.assertEqual(self.ran, [])
        self.assertEqual(self.live(), frozenset())  # the conveyor may dispatch it now
        self.assertEqual(self.states(), snap)  # F3: still pending, never marked started
        conv = self.root / "build" / "conveyor"
        conv.mkdir(parents=True)
        (conv / "lanes.json").write_text('{"A-1": {}}', encoding="utf-8")  # the conveyor took it
        self.on()
        lr.tick(self.root, self.ports())
        self.assertEqual(self.ran, [])  # N6 never runs what the conveyor has: no double run

    def test_int_flag_or_int_name_with_t1_tier_is_not_taken(self):
        # N6-WIRE2FIX F2: an INT entry stays with the conveyor even if its tier says T1.
        self.on()
        self.backlog(n6_deps.Item("A-1", is_int=True), n6_deps.Item("int-5"))
        snap = self.states()
        lr.tick(self.root, self.ports(tier=lambda s: "T1"))
        self.assertEqual(self.ran, [])
        self.assertEqual(self.states(), snap)
        self.assertFalse((self.n6 / "lease.json").exists())

    def test_lease_lock_held_marks_nothing(self):
        # F4/F5: the conveyor holding the lease lock (mid-dispatch) means no acquire, no mark.
        self.on()
        self.backlog(n6_deps.Item("A-1"))
        snap = self.states()
        with n6_lease._locked(self.n6 / "lease.json") as got:
            self.assertTrue(got)
            notes = lr.tick(self.root, self.ports())
        self.assertIn("lease held: nothing started", notes)
        self.assertEqual(self.ran, [])
        self.assertEqual(self.states(), snap)

    def test_conveyor_record_or_unreadable_record_is_not_taken(self):
        # F5: lanes.json key, an inbox/started file, or an unreadable lanes.json.
        conv = self.root / "build" / "conveyor"
        started = conv / "inbox" / "started"
        started.mkdir(parents=True)
        self.on()
        self.backlog(n6_deps.Item("A-1"))
        snap = self.states()
        for setup in (lambda: (conv / "lanes.json").write_text('{"A-1": {}}', encoding="utf-8"),
                      lambda: (started / "20261112-120000-A-1.md").write_text("", encoding="utf-8"),
                      lambda: (conv / "lanes.json").write_text("{", encoding="utf-8")):
            for p in [conv / "lanes.json", *started.iterdir()]:
                p.unlink(missing_ok=True)
            setup()
            lr.tick(self.root, self.ports())
            self.assertEqual(self.ran, [])
            self.assertEqual(self.states(), snap)

    def test_lease_lost_before_mark_hands_back(self):
        # F6: the lease is re-checked with a fresh clock right before the mark.
        self.on()
        self.backlog(n6_deps.Item("A-1"))
        snap = self.states()
        calls = iter([1000.0, 1000.0, 2000.0, 2000.0])
        notes = lr.tick(self.root, self.ports(now=lambda: next(calls)))
        self.assertIn("A-1: handed back (lease lost)", notes)
        self.assertEqual(self.ran, [])
        self.assertEqual(self.states(), snap)

    def test_overflowing_ttl_or_inf_clock_starts_nothing(self):
        # F7: now + ttl_s must be finite before any acquire.
        self.on()
        self.backlog(n6_deps.Item("A-1"))
        for kw in (dict(ttl_s=10 ** 400), dict(ttl_s=float("inf")),
                   dict(now=lambda: float("inf")), dict(ttl_s=-5.0)):
            lr.tick(self.root, self.ports(**kw))
        self.assertEqual(self.ran, [])
        self.assertFalse((self.n6 / "lease.json").exists())

    def test_acquire_refuses_non_finite_expiry(self):
        p = self.n6 / "lease.json"
        nan, inf = float("nan"), float("inf")
        for ttl, now in ((nan, 1.0), (inf, 1.0), (10 ** 400, 1.0), (0.0, 1.0), (-1.0, 1.0),
                         (600.0, nan), (600.0, inf), (1e308, 1e308)):
            self.assertIsNone(n6_lease.acquire(p, "o", "A-1", ttl, now), (ttl, now))
        self.assertFalse(p.exists())

    def test_runner_exception_releases_and_hands_back_to_pending(self):
        # N6-WIRE2FIX2: a raising runner never strands the slice started; it runs again
        self.on()
        self.backlog(n6_deps.Item("A-1"))
        self.status = RuntimeError("lane crashed")
        notes = lr.tick(self.root, self.ports())
        self.assertIn("A-1: handed back (RuntimeError)", notes)
        self.assertEqual(self.live(), frozenset())
        self.assertIn('"state": "pending"', self.states())
        self.status = "PASS"
        lr.tick(self.root, self.ports())
        self.assertEqual(self.ran, ["A-1", "A-1"])
        self.assertIn('"state": "done"', self.states())

    def test_live_lease_or_unreadable_lease_starts_nothing(self):
        self.on()
        self.backlog(n6_deps.Item("A-1"))
        held = n6_lease.acquire(self.n6 / "lease.json", "conveyor", "Z-0", 600.0, self.clock)
        self.assertIsNotNone(held)
        self.assertEqual(lr.tick(self.root, self.ports()), ["lease held: nothing started"])
        (self.n6 / "lease.json").write_text("{", encoding="utf-8")
        self.assertEqual(lr.tick(self.root, self.ports()), ["lease held: nothing started"])
        self.assertEqual(self.ran, [])

    def test_n6_exception_never_escapes(self):
        self.on()
        self.backlog(n6_deps.Item("A-1"))

        def now():
            raise ValueError("clock gone")

        notes = lr.tick(self.root, self.ports(now=now))
        self.assertEqual(notes, ["n6 held: ValueError"])
        self.assertEqual(self.ran, [])

    def test_blocked_verdict_records_blocked(self):
        self.on()
        self.backlog(n6_deps.Item("A-1"))
        self.status = "BLOCKED"
        self.assertIn("A-1: BLOCKED", lr.tick(self.root, self.ports()))
        self.assertIn('"blocked"', self.states())

    def test_needs_input_and_failed_after_cap_page_the_phone(self):
        self.on()
        self.backlog(n6_deps.Item("A-1"))
        notify = self.n6 / "notify.json"
        ledger, sent, seq = Ledger(), [], iter(range(1, 100))
        core = NotificationCore(ledger.write, ledger.read)

        def run(sid, lease):  # the lane's work_driver submits these in N6 mode
            n6_notify.submit(notify, n6_notify.Event("needs_input", sid, "Bilgi gerekiyor"))
            n6_notify.submit(notify, n6_notify.Event("slice_failed_after_cap", sid, "Sınır"))
            return "BLOCKED"

        def page(path):
            return n6_notify.flush(path, core=core, run_id="n6", next_seq=lambda: next(seq),
                                   at=datetime(2026, 11, 11, 12, tzinfo=timezone.utc),
                                   send=sent.append)

        lr.tick(self.root, self.ports(run=run, page=page))
        self.assertEqual(len(sent), 1)
        self.assertIn("Bilgi gerekiyor", sent[0])
        self.assertIn("Sınır", sent[0])

    def test_any_eq_tier_nan_clock_and_bad_ttl_start_nothing(self):
        from unittest import mock
        self.on()
        self.backlog(n6_deps.Item("A-1"))
        lr.tick(self.root, self.ports(tier=lambda s: mock.ANY))  # ANY == "T1" is True
        for kw in (dict(ttl_s=0.0), dict(ttl_s=float("nan")), dict(now=lambda: float("nan"))):
            lr.tick(self.root, self.ports(**kw))
        self.assertEqual(self.ran, [])
        self.assertFalse((self.n6 / "lease.json").exists())

    def test_clock_failing_after_run_still_releases(self):
        self.on()
        self.backlog(n6_deps.Item("A-1"))
        calls = iter([self.clock] * 3)  # t0, the fresh acquire clock, the pre-mark re-check

        def now():
            return next(calls)  # StopIteration once the slice has run

        notes = lr.tick(self.root, self.ports(now=now))
        self.assertEqual(self.ran, ["A-1"])
        self.assertIn("A-1: PASS", notes)
        self.assertEqual(self.live(), frozenset())

    def test_page_failure_is_a_note_not_a_crash(self):
        self.on()

        def page(path):
            raise OSError("pager down")

        self.assertEqual(lr.tick(self.root, self.ports(page=page)), ["page failed: OSError"])


class ClaimFlow(unittest.TestCase):
    """N6-WIRE2FIX2 (O77 B): the production runner writes claim.json; the conveyor answers
    in claim_result.json; tick settles it. Every refusal returns the slice to pending."""

    setUp, on, backlog, ports, live, run_port = (
        LimitedRun.setUp, LimitedRun.on, LimitedRun.backlog, LimitedRun.ports, LimitedRun.live,
        LimitedRun.run_port)

    def claim_ports(self, **kw):
        return self.ports(run=lambda sid, lease: lr.write_claim(self.n6, lease), **kw)

    def state(self, sid="A-1"):
        data = json.loads((self.n6 / "deps.json").read_text(encoding="utf-8"))
        return {e["id"]: e["state"] for e in data["backlog"]}[sid]

    def claimed(self):
        self.on()
        self.backlog(n6_deps.Item("A-1"))
        notes = lr.tick(self.root, self.claim_ports())
        self.assertIn("A-1: claimed for the conveyor", notes)
        return json.loads((self.n6 / "claim.json").read_text(encoding="utf-8"))

    def answer(self, claim, state, reason="", sid="A-1"):
        (self.n6 / "claim_result.json").write_text(json.dumps(
            {"epoch": claim["epoch"], "slice_id": sid, "state": state, "reason": reason}),
            encoding="utf-8")

    def lanes(self, data):
        conv = self.root / "build" / "conveyor"
        conv.mkdir(parents=True, exist_ok=True)
        (conv / "lanes.json").write_text(json.dumps(data), encoding="utf-8")

    def test_claim_is_written_and_the_lease_kept(self):
        claim = self.claimed()
        self.assertEqual(claim["slice_id"], "A-1")
        self.assertEqual(self.state(), "started")
        self.assertEqual(self.live(), frozenset({"A-1"}))
        self.assertEqual(lr.tick(self.root, self.claim_ports()), ["A-1: claim pending"])

    def test_each_refusal_hands_back_to_pending(self):
        for reason in ("switch off", "int", "not started", "lease lost", "not T1",
                       "already running", "start_error: RuntimeError", "start_failed",
                       "route not claude", "overlap", "held: no header"):
            with self.subTest(reason=reason):
                self.setUp()
                claim = self.claimed()
                self.answer(claim, "refused", reason)
                notes = lr.tick(self.root, self.claim_ports())
                self.assertEqual(notes, [f"A-1: handed back ({reason})"])
                self.assertEqual(self.state(), "pending")
                self.assertEqual(self.live(), frozenset())
                self.assertFalse((self.n6 / "claim.json").exists())
                self.assertFalse((self.n6 / "claim_result.json").exists())

    def test_started_claim_records_the_conveyor_verdict_once(self):
        claim = self.claimed()
        self.answer(claim, "started")
        self.lanes({"A-1": {"status": "running"}})
        self.assertEqual(lr.tick(self.root, self.claim_ports()), ["A-1: running"])
        self.assertEqual(self.state(), "started")
        self.lanes({"A-1": {"finished": True, "status": "PASS", "id": "abcd1234"}})
        self.assertEqual(lr.tick(self.root, self.claim_ports()), ["A-1: PASS"])
        self.assertEqual(self.state(), "done")
        self.assertFalse((self.n6 / "claim.json").exists())

    def test_started_claim_whose_lanes_entry_is_gone_does_not_wedge(self):
        # N6-WIRE2FIX3 F3: finished, verdict unknown -> failure, claim dropped, one attention item
        claim = self.claimed()
        self.answer(claim, "started")
        self.lanes({"OTHER": {"status": "running"}})
        notes = lr.tick(self.root, self.claim_ports())
        self.assertEqual([n for n in notes if n.startswith("attention:")],
                         ["attention: A-1 finished unknown (lanes entry gone), recorded as failure"])
        self.assertIn("A-1: BLOCKED", notes)
        self.assertEqual(self.state(), "blocked")
        self.assertFalse((self.n6 / "claim.json").exists())
        self.assertFalse((self.n6 / "claim_result.json").exists())
        self.assertNotIn("A-1: running", lr.tick(self.root, self.claim_ports()))

    def test_an_older_claims_answer_is_no_answer(self):
        claim = self.claimed()
        self.answer({"epoch": claim["epoch"] - 1}, "refused", "x")
        self.assertEqual(lr.tick(self.root, self.claim_ports()), ["A-1: claim pending"])
        self.assertEqual(self.state(), "started")

    def test_switch_off_still_settles_an_open_claim(self):
        claim = self.claimed()
        (self.n6 / "LIMITED_ON").unlink()
        self.answer(claim, "refused", "switch off")
        self.assertEqual(lr.tick(self.root, self.claim_ports()), ["A-1: handed back (switch off)"])
        self.assertEqual(self.state(), "pending")

    def test_expired_unanswered_claim_is_handed_back(self):
        self.claimed()
        self.clock += 601.0
        self.assertEqual(lr.tick(self.root, self.claim_ports()),
                         ["A-1: handed back (claim expired)"])
        self.assertEqual(self.state(), "pending")
        self.assertFalse((self.n6 / "claim.json").exists())

    def test_n6_settle_does_not_hand_back_kept_claim(self):
        # N6PACEFAIR1 (P1): the conveyor renews a paced claim's lease (n6_lease.renew, its call); past
        # the claim's first expiry N6 still sees it pending, never hands it back
        claim = self.claimed()
        self.assertEqual(claim["expires"], 1600.0)
        self.assertIsNotNone(n6_lease.renew(self.n6 / "lease.json", n6_lease.Lease(**claim), 900.0, 1500.0))
        self.clock = 1700.0  # past claim.json's own expires: settle reads the lease file's
        self.assertEqual(lr.tick(self.root, self.claim_ports()), ["A-1: claim pending"])
        self.assertEqual(self.state(), "started")
        self.assertEqual(self.live(), frozenset({"A-1"}))
        self.assertTrue((self.n6 / "claim.json").exists())

    def test_expired_claim_the_conveyor_already_has_stays(self):
        self.claimed()
        self.lanes({"A-1": {"status": "running"}})
        self.clock += 601.0
        self.assertEqual(lr.tick(self.root, self.claim_ports()), ["A-1: claim pending"])
        self.assertEqual(self.state(), "started")

    def test_raising_claim_writer_never_strands_started(self):
        self.on()
        self.backlog(n6_deps.Item("A-1"))

        def boom(sid, lease):
            raise OSError("disk full")

        notes = lr.tick(self.root, self.ports(run=boom))
        self.assertIn("A-1: handed back (OSError)", notes)
        self.assertEqual(self.state(), "pending")
        self.assertEqual(self.live(), frozenset())

    def test_unreadable_claim_holds_and_changes_nothing(self):
        claim = self.claimed()
        (self.n6 / "claim.json").write_text("{not json", encoding="utf-8")
        self.answer(claim, "refused", "x")
        self.assertEqual(lr.tick(self.root, self.claim_ports()), ["n6 claim held: JSONDecodeError"])
        self.assertEqual(self.state(), "started")

    def test_main_is_a_no_op_when_off(self):
        old = lr.ROOT
        lr.ROOT = self.root
        self.addCleanup(setattr, lr, "ROOT", old)
        self.assertEqual(lr.main(), 0)
        self.assertEqual(sorted(p.name for p in self.n6.iterdir()), [])


FRESH = "1970-01-01T03:17:40+03:00"  # usage.json generated_at (IST) == the emit end 1060.0


class LimitedEvidence(unittest.TestCase):
    """N6EVT1: one durable n6_limited record per slice N6 ran end to end; read-only backfill."""

    setUp, on, backlog, ports, live, run_port = (
        LimitedRun.setUp, LimitedRun.on, LimitedRun.backlog, LimitedRun.ports, LimitedRun.live,
        LimitedRun.run_port)
    claim_ports, claimed, answer, lanes = (
        ClaimFlow.claim_ports, ClaimFlow.claimed, ClaimFlow.answer, ClaimFlow.lanes)

    def events(self):
        db = self.n6 / "kpi.db"  # guard: sqlite3.connect would create the file
        return n6_kpi.limited_events(db) if db.exists() else ()

    def fake_run(self, sid, lease):
        self.clock = 1060.0
        return self.status

    def test_acc1_one_n6_run_t1_slice_leaves_one_record_and_e8_counts_it(self):
        self.on()
        self.backlog(n6_deps.Item("A-1"))
        notes = lr.tick(self.root, self.ports(run=self.fake_run, receipt=lambda sid: "abcd1234"))
        self.assertIn("A-1: PASS", notes)
        (ev,) = self.events()
        self.assertEqual((ev.slice_id, ev.verdict, ev.receipt_id), ("A-1", "PASS", "abcd1234"))
        self.assertEqual(ev.started_at, datetime.fromtimestamp(1000.0, timezone.utc))
        self.assertEqual(ev.ended_at, datetime.fromtimestamp(1060.0, timezone.utc))
        acc = self.root / e8.SET_NAME
        acc.write_text(json.dumps(GOOD_SET), encoding="utf-8")
        (self.root / e8.SUMS_NAME).write_text(
            f"{hashlib.sha256(acc.read_bytes()).hexdigest()}  {e8.SET_NAME}\n", encoding="ascii")
        _, text = e8.report(n6_kpi.rows(self.n6 / "kpi.db"), acc, self.events())
        self.assertIn("\nN6 LIMITED SLICES: 1 A-1\n", text)

    def test_acc1_settled_claim_records_the_lanes_receipt(self):
        claim = self.claimed()
        self.answer(claim, "started")
        self.lanes({"A-1": {"finished": True, "status": "PASS", "id": "0badf00d"}})
        self.assertEqual(lr.tick(self.root, self.claim_ports()), ["A-1: PASS"])
        (ev,) = self.events()
        self.assertEqual((ev.slice_id, ev.run_id, ev.receipt_id), ("A-1", str(claim["epoch"]), "0badf00d"))

    def test_neg_a_conveyor_run_slice_emits_none(self):
        # the conveyor never calls tick; with the switch off N6 runs nothing and records nothing
        self.backlog(n6_deps.Item("A-1"))
        self.assertEqual(lr.tick(self.root, self.ports(receipt=lambda sid: "abcd1234")), [])
        self.assertFalse((self.n6 / "kpi.db").exists())

    def test_neg_b_crash_mid_run_leaves_no_record(self):
        self.on()
        self.backlog(n6_deps.Item("A-1"))
        self.status = RuntimeError("runner died")
        lr.tick(self.root, self.ports(receipt=lambda sid: "abcd1234"))
        self.assertEqual(self.events(), ())

    def test_neg_b_pass_without_a_receipt_is_not_recorded(self):
        self.on()
        self.backlog(n6_deps.Item("A-1"))
        notes = lr.tick(self.root, self.ports())
        self.assertIn("A-1: no receipt, no n6_limited record", notes)
        self.assertEqual(self.events(), ())

    def test_neg_b_lanes_entry_gone_records_nothing(self):
        claim = self.claimed()
        self.answer(claim, "started")
        self.lanes({"OTHER": {"status": "running"}})
        self.assertIn("A-1: no receipt, no n6_limited record", lr.tick(self.root, self.claim_ports()))
        self.assertEqual(self.events(), ())

    def test_neg_c_restart_re_emitting_the_same_slice_and_run_is_refused(self):
        self.assertEqual(lr._emit(self.n6, "A-1", "7", 1000.0, 1060.0, "PASS", "abcd1234"), [])
        again = lr._emit(self.n6, "A-1", "7", 1000.0, 1070.0, "PASS", "abcd1234")
        self.assertEqual(len(again), 1)
        self.assertTrue(again[0].startswith("A-1: n6_limited record refused"))
        self.assertEqual(len(self.events()), 1)
        self.assertEqual(lr._emit(self.n6, "A-1", "8", 2000.0, 2060.0, "PASS", "abcd1235"), [])
        self.assertEqual(len(self.events()), 2)  # a later real run is its own record ...
        self.assertEqual({e.slice_id for e in self.events()}, {"A-1"})  # ... E8 counts slices

    def test_neg_d_malformed_receipt_is_never_recorded(self):
        self.on()
        self.backlog(n6_deps.Item("A-1"))
        notes = lr.tick(self.root, self.ports(receipt=lambda sid: "NOT-HEX!"))
        self.assertTrue(any(n.startswith("A-1: n6_limited record refused") for n in notes))
        self.assertEqual(self.events(), ())

    def ends(self):
        with contextlib.closing(sqlite3.connect(self.n6 / "kpi.db")) as connection:
            return n6_kpi.slice_ends(connection)

    def test_g07_end_row_rides_beside_the_limited_record_unknowns_null(self):
        self.on()
        self.backlog(n6_deps.Item("A-1"))
        notes = lr.tick(self.root, self.ports(run=self.fake_run, receipt=lambda sid: "abcd1234"))
        self.assertIn("A-1: PASS", notes)
        self.assertEqual(self.ends(), (n6_kpi.SliceEnd("A-1", 1000.0, 1060.0, None, None, "PASS", None),))

    def test_g07_a_resumed_slice_keeps_its_first_end_row(self):
        self.assertEqual(lr._emit(self.n6, "A-1", "7", 1000.0, 1060.0, "PASS", "abcd1234"), [])
        self.assertEqual(lr._emit(self.n6, "A-1", "8", 2000.0, 2060.0, "FAIL", "abcd1235"), [])
        self.assertEqual(self.ends(), (n6_kpi.SliceEnd("A-1", 1000.0, 1060.0, None, None, "PASS", None),))

    def test_g07_neg_a_raising_writer_never_fails_the_run_and_is_counted(self):
        self.on()
        self.backlog(n6_deps.Item("A-1"))
        with mock.patch.object(lr.n6_kpi, "record_slice_end", side_effect=RuntimeError("disk")):
            notes = lr.tick(self.root, self.ports(run=self.fake_run, receipt=lambda sid: "abcd1234"))
        self.assertIn("A-1: PASS", notes)
        self.assertEqual(len(self.events()), 1)  # the n6_limited record is unchanged
        self.assertEqual([n for n in notes if "n6_slice_end" in n],
                         ["A-1: n6_slice_end record failed (RuntimeError)"])
        # the backfill ran first and derived the row from the just-recorded event
        self.assertEqual(self.ends(), (n6_kpi.SliceEnd("A-1", 1000.0, 1060.0, None, None, "PASS", None),))

    def legacy(self, sid, run, start, verdict, receipt):  # a live slice from before ee5e395: no end row
        n6_kpi.record_limited(self.n6 / "kpi.db", n6_kpi.LimitedEvent(
            sid, run, datetime.fromtimestamp(start, timezone.utc),
            datetime.fromtimestamp(start + 60.0, timezone.utc), verdict, receipt))

    def test_g07_neg_a_legacy_slice_re_run_after_upgrade_keeps_its_first_event_row(self):
        self.legacy("A-1", "5", 500.0, "PASS", "abcd1230")
        self.assertEqual(lr._emit(self.n6, "A-1", "7", 1000.0, 1060.0, "FAIL", "abcd1234"), [])
        legacy = (n6_kpi.SliceEnd("A-1", 500.0, 560.0, None, None, "PASS", None),)
        self.assertEqual(self.ends(), legacy)
        self.assertEqual(lr._emit(self.n6, "B-2", "9", 2000.0, 2060.0, "PASS", "abcd1235"), [])
        self.assertEqual(self.ends()[:1], legacy)  # same row as when another slice emits first

    def test_g07_neg_a_legacy_event_later_than_the_emitted_run_loses_to_the_earlier_instant(self):
        self.legacy("A-1", "5", 3000.0, "BLOCKED", "abcd1230")
        self.assertEqual(lr._emit(self.n6, "A-1", "7", 1000.0, 1060.0, "PASS", "abcd1234"), [])
        self.assertEqual(self.ends(), (n6_kpi.SliceEnd("A-1", 1000.0, 1060.0, None, None, "PASS", None),))

    def test_g07_a_slice_recorded_before_the_end_row_is_backfilled_once(self):
        old = n6_kpi.LimitedEvent("A-0", "5", datetime.fromtimestamp(500.0, timezone.utc),
                                  datetime.fromtimestamp(560.0, timezone.utc), "BLOCKED", "abcd1230")
        n6_kpi.record_limited(self.n6 / "kpi.db", old)  # a live slice from before ee5e395: no end row
        self.assertEqual(lr._emit(self.n6, "A-1", "7", 1000.0, 1060.0, "PASS", "abcd1234"), [])
        want = (n6_kpi.SliceEnd("A-0", 500.0, 560.0, None, None, "BLOCKED", None),
                n6_kpi.SliceEnd("A-1", 1000.0, 1060.0, None, None, "PASS", None))
        self.assertEqual(self.ends(), want)
        self.assertEqual(lr._emit(self.n6, "B-2", "9", 2000.0, 2060.0, "PASS", "abcd1235"), [])
        self.assertEqual(self.ends()[:2], want)  # a later run resets nothing

    def test_g07_neg_a_raising_backfill_never_fails_the_run_and_is_counted(self):
        with mock.patch.object(lr.n6_kpi, "backfill_slice_ends", side_effect=sqlite3.DatabaseError("bad")):
            notes = lr._emit(self.n6, "A-1", "7", 1000.0, 1060.0, "PASS", "abcd1234")
        self.assertEqual(notes, ["A-1: n6_slice_end backfill failed (DatabaseError)"])
        self.assertEqual(len(self.events()), 1)
        self.assertEqual([e.slice_id for e in self.ends()], ["A-1"])  # the live end row still written

    def usage(self, data: bytes) -> None:
        ledger = self.root / "build" / "ledger"
        ledger.mkdir(parents=True, exist_ok=True)
        (ledger / "usage.json").write_bytes(data)

    def emit_quiet(self, sid, run_id="7", start=1000.0, end=1060.0):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            notes = lr._emit(self.n6, sid, run_id, start, end, "PASS", "abcd1234")
        return notes, err.getvalue()

    def tokens(self, sid):
        return {e.slice_id: e.tokens for e in self.ends()}[sid]

    def ledger(self, by_lane, stamp=FRESH):  # usage.json as scripts/usage_ledger.py writes it (IST stamp)
        self.usage(json.dumps({"generated_at": stamp, "by_lane": by_lane}).encode())

    def test_emit_fills_tokens_from_usage_ledger(self):
        self.ledger({"A-1": {"total_tokens": 4321}, "B-2": {"total_tokens": 0}})
        self.assertEqual(self.emit_quiet("A-1"), ([], ""))
        self.assertEqual(self.emit_quiet("B-2"), ([], ""))
        self.assertEqual((self.tokens("A-1"), self.tokens("B-2")), (4321, 0))  # 0 is a real reading
        self.ledger({"A-1": {"total_tokens": 9999}})
        self.assertEqual(self.emit_quiet("A-1", "8"), ([], ""))  # a resumed run never overwrites
        self.assertEqual(self.tokens("A-1"), 4321)

    def test_neg_stale_ledger_leaves_tokens_null(self):
        # CDX F1: generated_at is the scan START; a scan before the slice end may hold a partial total
        stamps = {"stale": "1970-01-01T03:17:39+03:00", "absent": None, "int": 99999, "null": "null",
                  "bool": True, "list": [FRESH], "garbage": "yesterday", "naive": "1970-01-01T03:17:40",
                  "year1": "0001-01-01T00:00:00+03:00", "truncated": "1970-01-01T03:17:40+03:00"}
        for n, (name, stamp) in enumerate(stamps.items()):
            with self.subTest(name):
                sid = f"T{n}"
                data = {"by_lane": {sid: {"total_tokens": 55}}}
                if stamp is not None:
                    data["generated_at"] = None if stamp == "null" else stamp
                self.usage(json.dumps(data).encode())
                end = 1060.5 if name == "truncated" else 1060.0  # the stamp drops the .5 s: fail-closed
                notes, err = self.emit_quiet(sid, end=end)
                self.assertEqual((notes, err.strip()), ([], f"{sid}: tokens missing (build/ledger/usage.json by_lane)"))
                self.assertIsNone(self.tokens(sid))

    def test_ledger_stamped_at_the_slice_end_fills_in_any_offset(self):
        for sid, stamp in (("U-1", FRESH), ("U-2", "1970-01-01T00:17:40+00:00"), ("U-3", "1970-01-01T00:17:41Z")):
            with self.subTest(sid):
                self.ledger({sid: {"total_tokens": 8}}, stamp)
                self.assertEqual(self.emit_quiet(sid), ([], ""))
                self.assertEqual(self.tokens(sid), 8)

    def test_stale_slice_is_filled_by_a_later_emit_once_the_ledger_is_fresh(self):
        self.ledger({"A-1": {"total_tokens": 10}}, "1970-01-01T03:17:00+03:00")
        self.assertIn("A-1: tokens missing", self.emit_quiet("A-1")[1])
        self.ledger({"A-1": {"total_tokens": 4321}, "B-2": {"total_tokens": 6}})
        self.assertEqual(self.emit_quiet("B-2"), ([], ""))
        self.assertEqual((self.tokens("A-1"), self.tokens("B-2")), (4321, 6))

    def test_neg_resumed_slice_waits_for_a_ledger_after_its_last_run(self):
        self.assertIn("A-1: tokens missing", self.emit_quiet("A-1")[1])  # no ledger yet
        self.ledger({"A-1": {"total_tokens": 10}, "B-2": {"total_tokens": 6}})  # stamped 1060
        self.assertIn("A-1: tokens missing", self.emit_quiet("A-1", "8", 1900.0, 2000.0)[1])
        self.assertEqual(self.emit_quiet("B-2"), ([], ""))  # its catch-up must not take A-1's partial 10
        self.assertEqual((self.tokens("A-1"), self.tokens("B-2")), (None, 6))
        self.ledger({"A-1": {"total_tokens": 4321}}, "1970-01-01T03:33:20+03:00")  # = 2000
        self.assertEqual(self.emit_quiet("C-3")[0], [])
        self.assertEqual(self.tokens("A-1"), 4321)

    def test_neg_unreadable_usage_ledger_leaves_tokens_null_not_zero(self):
        cases = {"none": None, "badjson": b"{not json", "notutf8": b'{"by_lane": "\xff"}',
                 "toplist": b"[1]", "lanelist": b'{"by_lane": [1]}', "entryint": b'{"by_lane": {"S": 5}}',
                 "bool": b'{"by_lane": {"S": {"total_tokens": true}}}',
                 "str": b'{"by_lane": {"S": {"total_tokens": "5"}}}',
                 "float": b'{"by_lane": {"S": {"total_tokens": 5.0}}}',
                 # valid JSON + trailing spaces: only the size cap (not a parse error) can refuse it
                 "oversize": b'{"by_lane": {"S": {"total_tokens": 5}}}' + b" " * 64}
        for n, (name, data) in enumerate(cases.items()):
            with self.subTest(name):
                sid = f"S{n}"
                ledger = self.root / "build" / "ledger" / "usage.json"
                if data is None:
                    ledger.unlink(missing_ok=True)
                else:  # a fresh stamp, so each case fails on its own guard and not on staleness
                    data = data.replace(b'{"by_lane"', b'{"generated_at": "%s", "by_lane"' % FRESH.encode())
                    self.usage(data.replace(b'"S"', f'"{sid}"'.encode()))
                cap = len(data.replace(b'"S"', f'"{sid}"'.encode()).rstrip()) if name == "oversize" else lr._USAGE_MAX
                with mock.patch.object(lr, "_USAGE_MAX", cap):
                    notes, err = self.emit_quiet(sid)
                self.assertEqual(notes, [])  # never a run note, never a stop
                self.assertIn(f"{sid}: tokens missing", err)
                self.assertIsNone(self.tokens(sid))  # NULL, not 0
        self.ledger({"N": {"total_tokens": -3}})  # an int the writer refuses
        notes, err = self.emit_quiet("N")
        self.assertEqual((notes, err.strip()), ([], "N: n6_slice_end tokens refused"))
        self.assertIsNone(self.tokens("N"))

    def test_neg_absent_lane_leaves_tokens_null(self):
        self.ledger({"A-1-FIX": {"total_tokens": 77}})
        notes, err = self.emit_quiet("A-1")
        self.assertEqual((notes, err.strip()), ([], "A-1: tokens missing (build/ledger/usage.json by_lane)"))
        self.assertIsNone(self.tokens("A-1"))

    def write_evidence(self):
        conv = self.root / "build" / "conveyor"
        conv.mkdir(parents=True, exist_ok=True)
        states = {"A-1": "done", "B-2": "done", "C-3": "blocked", "D-4": "done", "E-5": "done",
                  "F-6": "pending", "G-7": "blocked", "H-8": "done", "I-9": "done"}
        (self.n6 / "deps.json").write_text(json.dumps(
            {"backlog": [{"id": k, "state": v} for k, v in states.items()]}), encoding="utf-8")
        dispatch = [("A-1", "aaaa0001", True), ("B-2", "bbbb0002", None), ("C-3", "XYZ", True),
                    ("D-4", "dddd0004", True), ("E-5", "eeee0005", True), ("G-7", "aaaa0007", True),
                    ("H-8", "aaaa0008", True), ("I-9", "aaaa0009", True)]
        (conv / "events.jsonl").write_text("".join(
            json.dumps({"event": "dispatch", "lane": s, "id": i, **({"n6": True} if n else {})}) + "\n"
            for s, i, n in dispatch) + "{broken\n", encoding="utf-8")
        self.lanes({
            "A-1": {"id": "aaaa0001", "finished": True, "status": "PASS"},
            "B-2": {"id": "bbbb0002", "finished": True, "status": "PASS"},
            "C-3": {"id": "XYZ", "finished": True, "status": "BLOCKED"},
            "E-5": {"id": "eeee9999", "finished": True, "status": "PASS"},
            "G-7": {"id": "aaaa0007", "finished": True, "status": "BLOCKED"},
            "H-8": {"id": "aaaa0008", "status": "running"},
            "I-9": {"id": "aaaa0009", "finished": True, "status": "BLOCKED"},
        })

    def test_acc2_backfill_matches_the_fixture_evidence_and_writes_nothing(self):
        self.write_evidence()
        snap = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        want = ["A-1: evidenced aaaa0001",
                "B-2: not evidenced (no N6 dispatch event)",
                "C-3: not evidenced (malformed receipt)",
                "D-4: not evidenced (no lanes entry)",
                "E-5: not evidenced (receipt mismatch)",
                "G-7: evidenced aaaa0007",
                "H-8: not evidenced (not finished)",
                "I-9: not evidenced (verdict mismatch)",
                "EVIDENCED: 2 of 8"]
        self.assertEqual(lr.backfill(self.root), want)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(lr.main(["--backfill", "--root", str(self.root)]), 0)
        self.assertEqual(out.getvalue().splitlines(), want)
        self.assertEqual({p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}, snap)
        self.assertFalse((self.n6 / "kpi.db").exists())

    def test_backfill_keeps_a_settled_id_that_n6_dispatched(self):
        self.write_evidence()
        (self.n6 / "settled.json").write_text('["A-1", "B-2"]', encoding="utf-8")
        out = lr.backfill(self.root)
        self.assertIn("A-1: evidenced aaaa0001", out)
        self.assertEqual((out[0][:19], out[-1]), ("SETTLED: 1 left out", "EVIDENCED: 2 of 7"))

    def test_backfill_with_no_evidence_files_is_zero_of_zero(self):
        self.assertEqual(lr.backfill(self.root), ["EVIDENCED: 0 of 0"])


class LimitedInputs(unittest.TestCase):
    """N6-LIMIT1: the real situation and backlog ports, fail closed."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.conv = self.root / "build" / "conveyor"
        self.conv.mkdir(parents=True)

    def status(self, **kw):
        data = {h: False for h in lr._HOLDS}
        data.update(breaker="closed", usage_pct=40.0, pace={"pace_line": 50.0}, memory={"free_gb": 8.0})
        data.update(kw)
        (self.conv / "status.json").write_text(json.dumps(data))

    def sit(self, **kw):
        return lr._situation("A", self.root, **{"sense": lambda: (T, HEALTHY), "now": lambda: T, **kw})

    def test_situation_clear_only_when_every_hold_is_false(self):
        self.status()
        self.assertFalse(self.sit().operator_pause)
        for kw in [*({h: True} for h in lr._HOLDS), {"breaker": "open"}, {"usage_pct": None}]:
            with self.subTest(kw=kw):
                self.status(**kw)
                self.assertTrue(self.sit().operator_pause)
        (self.conv / "status.json").write_text("{bad")
        self.assertTrue(self.sit().operator_pause)
        (self.conv / "status.json").unlink()
        self.assertTrue(self.sit().operator_pause)
        self.status()
        (self.conv / "PAUSE").write_text("")
        self.assertTrue(self.sit().operator_pause)

    def test_full_burn_uses_limit_pct_as_the_line(self):
        from jarvis.work_supervisor import supervise
        cases = [  # (pace, usage, expected line_pct, expected constraint)
            ({"mode": "full_burn", "pace_line": None, "limit_pct": 96}, 83.0, 96, "any"),
            ({"mode": "full_burn", "pace_line": None}, 83.0, None, "non_claude_only"),
            ({"mode": "full_burn", "pace_line": None, "limit_pct": "96"}, 83.0, None, "non_claude_only"),
            ({"mode": "paced", "pace_line": None, "limit_pct": 96}, 83.0, None, "non_claude_only"),
            ({"mode": "paced", "pace_line": 50.0, "limit_pct": 96}, 40.0, 50.0, "any"),
            ({"mode": "paced", "pace_line": 50.0, "limit_pct": 96}, 60.0, 50.0, "non_claude_only"),
        ]
        for pace, used, line, constraint in cases:
            with self.subTest(pace=pace, used=used):
                self.status(pace=pace, usage_pct=used)
                s = self.sit()
                self.assertFalse(s.operator_pause)
                self.assertEqual(s.quota["line_pct"], line)
                d = supervise(s)
                self.assertEqual(d.constraint, constraint)
                if line is None:
                    self.assertEqual(d.rule_id, "pace.unknown_line")

    def test_sync_takes_only_marked_t1_once(self):
        deps = self.root / "build" / "n6" / "deps.json"
        deps.parent.mkdir(parents=True)
        (self.conv / "backlog.json").write_text(json.dumps({"slices": [
            {"id": "A", "tier": "T1", "n6": True}, {"id": "B", "tier": "T2", "n6": True},
            {"id": "INT-x", "tier": "T1", "n6": True}, {"id": "C", "tier": "T1"}]}))
        self.assertEqual(lr.sync_backlog(self.root, deps), ["A: queued for N6"])
        self.assertEqual(lr.sync_backlog(self.root, deps), [])
        self.assertEqual([e["id"] for e in json.loads(deps.read_text())["backlog"]], ["A"])


class SensorWire(unittest.TestCase):
    """N6SENSEWIRE1: _situation feeds the injected n6_sensors reading into supervise()."""

    setUp, on, backlog, run_port, states = (LimitedRun.setUp, LimitedRun.on, LimitedRun.backlog,
                                            LimitedRun.run_port, LimitedRun.states)
    ports, write_status = LimitedRun.ports, LimitedInputs.status  # self.status is the run result

    def ready(self):
        self.conv = self.root / "build" / "conveyor"
        self.conv.mkdir(parents=True, exist_ok=True)
        self.write_status()

    def tick(self, sense):
        self.ready()
        self.on()
        self.backlog(n6_deps.Item("A-1"))
        snap = self.states()
        sit = lambda sid: lr._situation(sid, self.root, sense=sense, now=lambda: T)  # noqa: E731
        lr.tick(self.root, self.ports(situation=sit))
        return snap, sit("A-1")

    def assert_nothing_starts(self, sense, rule="mem.unknown"):
        snap, s = self.tick(sense)
        self.assertEqual(self.ran, [])
        self.assertEqual(self.states(), snap)
        if rule:
            self.assertEqual(lr.supervise(s).rule_id, rule)

    def test_healthy_reading_flows_into_situation_and_starts(self):
        _, s = self.tick(lambda: (T, HEALTHY))
        self.assertEqual(self.ran, ["A-1"])
        self.assertEqual(s.memory, {"free_gb": 16.0, "held": False, "ok_for_s": 0,
                                    "commit_pct": 40.0, "disk_free_gb": 50.0})
        self.assertEqual(lr.supervise(s).constraint, "any")

    def test_raising_sensor_holds_and_nothing_starts(self):
        def boom():
            raise OSError("sensor unreadable")
        self.assert_nothing_starts(boom, rule=None)
        self.assertTrue(lr._situation("A", self.root, sense=boom, now=lambda: T).operator_pause)

    def test_stale_reading_is_unknown_and_nothing_starts(self):
        self.assert_nothing_starts(lambda: (T - n6_sensors.MEM_OK_S - 1, HEALTHY))

    def test_reading_at_the_freshness_limit_or_from_the_future(self):
        self.ready()
        fresh = lr._situation("A", self.root, sense=lambda: (T - n6_sensors.MEM_OK_S, HEALTHY),
                              now=lambda: T)
        self.assertEqual(fresh.memory["free_gb"], 16.0)
        ahead = lr._situation("A", self.root, sense=lambda: (T + 1, HEALTHY), now=lambda: T)
        self.assertIsNone(ahead.memory["free_gb"])

    def test_malformed_reading_is_unknown_and_nothing_starts(self):
        for bad in (lambda: (T, {"free_ram_gb": 16.0}), lambda: HEALTHY, lambda: None,
                    lambda: ("5000", HEALTHY), lambda: (float("nan"), HEALTHY),
                    lambda: (T, HEALTHY, 1)):
            with self.subTest(bad=bad()):
                self.setUp()  # fresh root per case
                self.assert_nothing_starts(bad)


def V(decision, reason="x"):
    return lr.n6_stop.Verdict(decision, reason)


OLD, NEW = datetime.fromtimestamp(500, timezone.utc), datetime.fromtimestamp(2000, timezone.utc)
UNREADABLE = "n6 stopped: stop record unreadable (fix it by hand)"
NO_NOTE, NO_GO = "n6 stopped: no root-cause note", "n6 stopped: no operator go for this stop"


class StopGate(unittest.TestCase):
    """N6STOP2B: the runner obeys jarvis.n6_stop under the lease; a stop record gates every tick."""

    setUp, backlog, run_port = LimitedRun.setUp, LimitedRun.backlog, LimitedRun.run_port
    ports, live, states = LimitedRun.ports, LimitedRun.live, LimitedRun.states

    def on(self):  # N6CUTOFF1: opened at epoch 0, so the OLD (epoch 500) evidence here is LIMITED-phase
        write_signed(self.n6, signed_at="1970-01-01T00:00:00Z", opened_at="1970-01-01T00:00:00Z")

    def go(self, *items, **kw):
        self.on()
        self.backlog(*(items or (n6_deps.Item("A-1"),)))
        return lr.tick(self.root, self.ports(**kw))

    def rec(self):
        return json.loads((self.n6 / "stop.json").read_text(encoding="utf-8"))

    def real(self, usage=40.0):
        conv = self.root / "build" / "conveyor"
        conv.mkdir(parents=True, exist_ok=True)
        (conv / "status.json").write_text(json.dumps({"usage_pct": usage}), encoding="utf-8")
        return lambda sid: lr._stop_check(sid, self.root)

    def kpi(self, sid, source, tokens, security=0, at=OLD):
        n6_kpi.record(self.n6 / "kpi.db", n6_kpi.KpiRow(sid, source, True, 0, 0, tokens, 1.0, security, at))

    def event(self, run, verdict, at=OLD):
        n6_kpi.record_limited(self.n6 / "kpi.db", n6_kpi.LimitedEvent("Z-9", run, at, at, verdict, "0123abcd"))

    def test_stop_starts_nothing_releases_and_records(self):
        notes = self.go(stop=lambda s: V("STOP", "security_incident"))
        self.assertEqual(self.ran, [])
        self.assertIn("A-1: handed back (n6 stop: security_incident)", notes)
        self.assertEqual(self.live(), frozenset())
        self.assertRegex(self.rec()["id"], r"^[0-9a-f]{16}$")
        self.assertEqual(self.rec()["slice_id"], "A-1")
        self.assertIn('"pending"', self.states())

    def test_pause_hands_back_without_a_record(self):
        notes = self.go(stop=lambda s: V("PAUSE", "quota_line"))
        self.assertEqual(self.ran, [])
        self.assertIn("A-1: handed back (n6 pause: quota_line)", notes)
        self.assertFalse((self.n6 / "stop.json").exists())
        self.assertEqual(self.live(), frozenset())

    def test_continue_runs(self):
        self.assertIn("A-1: PASS", self.go(stop=lambda s: V("CONTINUE", "ok")))
        self.assertEqual(self.ran, ["A-1"])

    def test_record_refuses_until_note_and_go_for_this_stop(self):
        self.go(stop=lambda s: V("STOP"))
        sid, ok = self.rec()["id"], (lambda s: V("CONTINUE", "ok"))
        tick = lambda: lr.tick(self.root, self.ports(stop=ok))  # noqa: E731
        self.assertIn(NO_NOTE, tick())  # negative 1
        (self.n6 / "stop_rootcause.md").write_text("some other stop", encoding="utf-8")
        self.assertIn(NO_NOTE, tick())
        (self.n6 / "stop_rootcause.md").write_text(f"stop {sid}: the cause", encoding="utf-8")
        self.assertIn(NO_GO, tick())  # negative 2
        (self.n6 / "stop_go").write_text("not-the-id", encoding="utf-8")
        self.assertIn(NO_GO, lr.tick(self.root, self.ports()))  # refused with no stop port too
        self.assertEqual(self.ran, [])
        (self.n6 / "stop_go").write_text(sid + "\n", encoding="utf-8")
        self.assertIn("A-1: PASS", tick())
        self.go(n6_deps.Item("C-4"), stop=lambda s: V("STOP"))  # a second STOP: the old note/go are stale
        self.assertNotEqual(self.rec()["id"], sid)
        self.assertIn(NO_NOTE, tick())
        self.assertEqual(self.ran, ["A-1"])

    def test_corrupt_record_counts_as_stop(self):  # negative 3
        self.on()
        self.backlog(n6_deps.Item("A-1"))
        for text in ("{bad", "[]", '{"id": ""}', '{"id": "  "}', '{"id": 7}', "", '{"x": 1}'):
            with self.subTest(text=text):
                (self.n6 / "stop.json").write_text(text, encoding="utf-8")
                self.assertIn(UNREADABLE, lr.tick(self.root, self.ports(stop=lambda s: V("CONTINUE"))))
        self.assertEqual(self.ran, [])

    def test_raising_or_unknown_evaluator_starts_nothing(self):  # negative 4
        def boom(sid):
            raise RuntimeError("evaluator down")
        cases = [(boom, "A-1: handed back (RuntimeError)"),
                 (lambda s: "CONTINUE", "A-1: handed back (n6 stop check: no verdict)"),
                 (lambda s: V("MAYBE"), "A-1: handed back (n6 stop check: no verdict)")]
        self.on()
        self.backlog(n6_deps.Item("A-1"))
        for stop, want in cases:
            with self.subTest(want=want):
                self.assertIn(want, lr.tick(self.root, self.ports(stop=stop)))
        self.assertEqual(self.ran, [])
        self.assertEqual(self.live(), frozenset())
        self.assertFalse((self.n6 / "stop.json").exists())

    def test_main_wires_the_real_stop_check(self):
        self.on()
        seen = []
        with mock.patch.object(lr, "ROOT", self.root), \
                mock.patch.object(lr, "tick", side_effect=lambda root, ports: seen.append(ports) or []):
            self.assertEqual(lr.main([]), 0)
        self.assertIs(seen[0].stop, lr._stop_check)

    def test_healthy_real_inputs_continue_end_to_end(self):  # acceptance 4 and 5
        self.kpi("Z-9", "conveyor", 1000)
        self.kpi("Z-9", "n6", 0)
        self.event("1", "PASS")
        stop = self.real()
        self.assertEqual(stop("A-1"), V("CONTINUE", "ok"))
        with mock.patch.object(lr.n6_stop, "evaluate", wraps=lr.n6_stop.evaluate) as ev:
            notes = self.go(stop=stop)
        self.assertEqual(self.ran, ["A-1"])
        self.assertIn("A-1: PASS", notes)
        ev.assert_called_once()
        self.assertEqual(set(ev.call_args.kwargs), {"rows", "events", "usage_pct", "n6_share_pct"})
        self.assertTrue(all(v is not None for v in ev.call_args.kwargs.values()))
        self.assertEqual(len(ev.call_args.kwargs["rows"]), 2)

    def test_real_inputs_map_to_pause_and_stop(self):
        for run in "123":
            self.event(run, "BLOCKED")
        self.assertEqual(self.real()("A-1"), V("PAUSE", "blocked_streak"))
        self.assertEqual(self.real(usage=96.0)("A-1"), V("PAUSE", "quota_line"))
        self.kpi("Z-8", "n6", 500)
        self.kpi("Z-8", "conveyor", 500)
        self.event("4", "PASS")
        self.assertEqual(self.real()("A-1"), V("PAUSE", "n6_share_cap"))

    def test_security_row_stops_and_a_cleared_stop_rejudges_only_newer_evidence(self):
        self.kpi("Z-9", "conveyor", 10, security=1)
        notes = self.go(stop=self.real())
        self.assertIn("A-1: handed back (n6 stop: security_incident)", notes)
        self.assertEqual(self.ran, [])
        sid = self.rec()["id"]
        (self.n6 / "stop_rootcause.md").write_text(sid, encoding="utf-8")
        (self.n6 / "stop_go").write_text(sid, encoding="utf-8")
        self.assertIn("A-1: PASS", lr.tick(self.root, self.ports(stop=self.real())))
        self.kpi("Z-7", "n6", 0, security=1, at=NEW)  # newer than the cleared stop: STOP again
        self.assertEqual(self.real()("C-4"), V("STOP", "security_incident"))

    def test_unreadable_status_starts_nothing_and_creates_no_db(self):
        self.on()
        self.backlog(n6_deps.Item("A-1"))
        for text in (None, "{bad", '{"usage_pct": null}', '{"usage_pct": "40"}'):
            with self.subTest(text=text):
                stop = self.real()
                path = self.root / "build" / "conveyor" / "status.json"
                path.unlink() if text is None else path.write_text(text, encoding="utf-8")
                self.assertIn("A-1: handed back (ValueError)", lr.tick(self.root, self.ports(stop=stop)))
        self.assertEqual(self.ran, [])
        self.assertFalse((self.n6 / "kpi.db").exists())


BEFORE, AFTER = datetime(2026, 11, 20, tzinfo=timezone.utc), datetime(2026, 12, 10, tzinfo=timezone.utc)
OPENED = datetime(2026, 12, 2, tzinfo=timezone.utc)  # write_signed's default opened_at


class N6Cutoff(unittest.TestCase):
    """N6CUTOFF1 (K225-1): the stop rule never judges evidence recorded before LIMITED opened."""

    setUp, real = LimitedRun.setUp, StopGate.real

    def row(self, at, defects=0, security=0, sid="Z-9"):
        n6_kpi.record(self.n6 / "kpi.db", n6_kpi.KpiRow(sid, "n6", True, defects, 0, 0, 1.0, security, at))

    def check(self):
        return self.real()("A-1")

    def test_false_pass_before_opened_at_is_ignored_after_it_stops(self):  # a, b
        write_signed(self.n6)
        self.row(BEFORE, defects=1)
        self.assertEqual(self.check(), V("CONTINUE", "ok"))
        self.row(AFTER, defects=1, sid="Z-8")
        self.assertEqual(self.check(), V("STOP", "false_pass"))

    def test_security_before_opened_at_is_ignored_after_it_stops(self):  # c
        write_signed(self.n6)
        self.row(BEFORE, security=1)
        self.assertEqual(self.check(), V("CONTINUE", "ok"))
        self.row(AFTER, security=1, sid="Z-8")
        self.assertEqual(self.check(), V("STOP", "security_incident"))

    def test_a_later_stop_record_wins(self):  # d: the newest cut applies
        write_signed(self.n6)
        at = datetime(2026, 12, 5, tzinfo=timezone.utc)
        (self.n6 / "stop.json").write_text(json.dumps({"id": "0123456789abcdef", "at": at.timestamp()}),
                                           encoding="utf-8")
        self.row(datetime(2026, 12, 3, tzinfo=timezone.utc), defects=1)  # after opened_at, before "at"
        self.assertEqual(self.check(), V("CONTINUE", "ok"))
        self.row(AFTER, defects=1, sid="Z-8")
        self.assertEqual(self.check(), V("STOP", "false_pass"))

    def test_an_earlier_stop_record_does_not_undo_the_opened_at_cut(self):
        write_signed(self.n6)
        (self.n6 / "stop.json").write_text(json.dumps({"id": "0123456789abcdef", "at": BEFORE.timestamp() - 1}),
                                           encoding="utf-8")
        self.row(BEFORE, defects=1)
        self.assertEqual(self.check(), V("CONTINUE", "ok"))

    def test_gate_off_or_unreadable_record_adds_no_cut(self):
        self.row(BEFORE, defects=1)
        cases = {"no record": lambda: None,
                 "older than sign-off": lambda: write_signed(self.n6, opened_at="2026-11-30T00:00:00Z"),
                 "not json": lambda: (self.n6 / "LIMITED_ON").write_text("{bad", encoding="utf-8")}
        for name, make in cases.items():
            with self.subTest(name):
                make()
                self.assertEqual(self.check(), V("STOP", "false_pass"))

    def test_opened_at_is_the_gates_own_validated_read(self):
        write_signed(self.n6)
        self.assertEqual(lr._opened_at(self.root), OPENED)
        real = lr.n6_gate._check(self.root)
        # the gate read passes, then the record changes before the second read: no extra cut, no raise
        with mock.patch.object(lr.n6_gate, "_check", side_effect=[real, OSError("changed")]):
            self.assertIsNone(lr._opened_at(self.root))


class StopSource(unittest.TestCase):
    """N6STOPSRC1: a false pass stops N6 only on a slice N6 itself started. Temp root only."""

    setUp, real, row = LimitedRun.setUp, StopGate.real, N6Cutoff.row
    STOPS, GOES = V("STOP", "false_pass"), V("CONTINUE", "ok")
    OTHER = {"event": "dispatch", "lane": "CLREV-Z-9"}  # the lane's own dispatch: not by N6

    def log(self, *events, raw=b""):
        """events.jsonl in the line form the conveyor appends, then ``raw`` bytes."""
        conv = self.root / "build" / "conveyor"
        conv.mkdir(parents=True, exist_ok=True)
        with open(conv / "events.jsonl", "wb") as f:
            for ev in events:
                f.write(json.dumps(ev, ensure_ascii=False).encode("utf-8") + b"\r\n")
            f.write(raw)

    def check(self):
        return self.real()("A-1")

    def test_neg_a_false_pass_of_a_slice_n6_ran_still_stops(self):
        self.log(self.OTHER, {"event": "dispatch", "lane": "Z-9", "n6": True})
        self.row(AFTER, defects=1, sid="CLREV-Z-9")
        self.assertEqual(self.check(), self.GOES)
        self.row(AFTER, defects=1)
        self.assertEqual(self.check(), self.STOPS)

    def test_neg_a_later_dispatch_by_the_conveyor_does_not_hide_the_n6_one(self):
        self.log(self.OTHER, {"event": "dispatch", "lane": "Z-9", "n6": True}, {"event": "dispatch", "lane": "Z-9"})
        self.row(AFTER, defects=1, sid="CLREV-Z-9")
        self.assertEqual(self.check(), self.GOES)
        self.row(AFTER, defects=1)
        self.assertEqual(self.check(), self.STOPS)

    def test_neg_a_limited_event_alone_proves_n6_ran_the_slice(self):
        self.log({"event": "dispatch", "lane": "Z-9"})
        self.row(AFTER, defects=1)
        self.assertEqual(self.check(), self.GOES)
        StopGate.event(self, "r1", "PASS", at=AFTER)
        self.assertEqual(self.check(), self.STOPS)

    def test_neg_a_security_incident_of_any_row_still_stops(self):
        for source in ("n6", "conveyor"):
            with self.subTest(source):
                self.log(self.OTHER)
                (self.n6 / "kpi.db").unlink(missing_ok=True)
                StopGate.kpi(self, "CLREV-Z-9", source, 0, security=1, at=AFTER)
                self.assertEqual(self.check(), V("STOP", "security_incident"))

    def test_neg_unreadable_events_judge_every_row(self):
        self.row(AFTER, defects=1, sid="CLREV-Z-9")
        self.assertEqual(self.check(), self.STOPS)  # no events.jsonl
        self.log(self.OTHER)
        self.assertEqual(self.check(), self.GOES)  # readable: the row is not N6's
        path = self.root / "build" / "conveyor" / "events.jsonl"
        with mock.patch.object(lr, "_EVENTS_MAX", path.stat().st_size):
            self.assertEqual(self.check(), self.GOES)  # exactly at the cap
        with mock.patch.object(lr, "_EVENTS_MAX", path.stat().st_size - 1):
            self.assertEqual(self.check(), self.STOPS)
        path.unlink()
        path.mkdir()  # open() raises an OSError that is not FileNotFoundError
        self.assertEqual(self.check(), self.STOPS)

    def test_neg_one_damaged_or_odd_line_judges_every_row(self):
        self.row(AFTER, defects=1, sid="CLREV-Z-9")
        bad = {"torn": b'{"event": "dispatch", "lane": "Z', "not utf-8": b'{"event": "\xff"}',
               "too deep": b"[" * 200_000, "not an object": b"[]", "no event name": b'{"lane": "Z-9"}',
               "event is a number": b'{"event": 1}', "nul inside": b'{"event": "x"}\0',
               "n6 is 1": b'{"event": "dispatch", "lane": "Z-9", "n6": 1}',
               "n6 is text": b'{"event": "dispatch", "lane": "Z-9", "n6": "true"}',
               "n6 lane is a list": b'{"event": "dispatch", "lane": ["Z-9"], "n6": true}',
               "n6 lane is missing": b'{"event": "dispatch", "n6": true}'}
        for name, raw in bad.items():
            with self.subTest(name):
                self.log(self.OTHER, raw=raw + b"\r\n")
                self.assertEqual(self.check(), self.STOPS)

    def test_a_nul_fill_and_a_blank_line_are_no_damage(self):
        fill = b"\0" * 359 + b'{"event": "dispatch", "lane": "Z-9", "n6": true}\r\n\r\n'
        self.log(self.OTHER, {"event": "push", "n6": {"a": 1}}, dict(self.OTHER, n6=False), raw=fill)
        self.row(AFTER, defects=1, sid="CLREV-Z-9")
        self.assertEqual(self.check(), self.GOES)
        self.row(AFTER, defects=1)
        self.assertEqual(self.check(), self.STOPS)

    def test_a_late_row_of_an_old_review_lane_does_not_stop(self):
        write_signed(self.n6)
        self.log(dict(self.OTHER, ts="2026-11-20T00:00:00"))  # ran before LIMITED, row written after
        self.row(AFTER, defects=2, sid="CLREV-Z-9")
        self.assertEqual(self.check(), self.GOES)

    def test_the_conveyors_own_event_lines_in_real_size(self):
        self.log()
        path = self.root / "build" / "conveyor" / "events.jsonl"
        conv = mock.Mock(base=path.parent, now=lambda: 1_797_000_000.0)
        kw = {"model": "opus", "effort": "high", "file": "Ö.md", "backlog": True, "tier": "T1"}
        conveyor.Conveyor.event(conv, "dispatch", lane="CLREV-Z-9", id="a1", **kw)
        path.write_bytes(path.read_bytes() * 100_000)  # the live log: 94k lines on 24 Dec
        conveyor.Conveyor.event(conv, "dispatch", lane="Z-9", id="a2", n6=True, **kw)
        self.assertEqual(lr._starts(path), (
            {"CLREV-Z-9"}, {"Z-9"}, datetime.fromtimestamp(1_797_000_000, timezone.utc)))

    def judged(self, raw):
        """The verdict on a false pass of Z-9 with ``raw`` in the log; an unrelated one goes first."""
        self.log(self.OTHER, raw=raw + b"\r\n" + json.dumps(self.OTHER).encode() + b"\r\n")
        (self.n6 / "kpi.db").unlink(missing_ok=True)
        self.row(AFTER, defects=1, sid="CLREV-Z-9")
        self.assertEqual(self.check(), self.GOES)
        self.row(AFTER, defects=1)
        return self.check()

    def test_neg_a_damaged_dispatch_line_is_judged(self):
        for name, raw in {"nul fill over it": b"\0" * 60 + b'{"event": "push"}', "only nul": b"\0" * 60,
                          "event name": b'{"event": "dispatcj", "lane": "Z-9", "n6": true}',
                          "other lane": b'{"event": "dispatch", "lane": "Z-8"}',
                          "empty lane": b'{"event": "dispatch", "lane": ""}',
                          "padded lane": b'{"event": "dispatch", "lane": "Z-9 "}',
                          "lane is a list": b'{"event": "dispatch", "lane": ["Z-9"]}'}.items():
            with self.subTest(name):
                self.assertEqual(self.judged(raw), self.STOPS)

    def test_neg_a_line_that_may_be_n6s_and_names_no_slice_judges_every_row(self):
        self.row(AFTER, defects=1, sid="CLREV-Z-9")
        for name, raw in {"empty": b'"lane": "", "n6": true', "padded": b'"lane": "Z-9 ", "n6": true',
                          "missing, null": b'"n6": null', "twice": b'"lane": "", "lane": ""'}.items():
            with self.subTest(name):
                self.log(self.OTHER, raw=b'{"event": "dispatch", ' + raw + b"}\r\n")
                self.assertEqual(self.check(), self.STOPS)

    def test_neg_no_dispatch_line_is_judged(self):
        for name, raw in {"none": b"", "other events of it": b'{"event": "finished", "lane": "Z-9"}'}.items():
            with self.subTest(name):
                self.assertEqual(self.judged(raw), self.STOPS)
        self.log()  # an empty log tells nothing about any slice
        (self.n6 / "kpi.db").unlink()
        self.row(AFTER, defects=1, sid="CLREV-Z-9")
        self.assertEqual(self.check(), self.STOPS)

    def test_neg_duplicate_or_odd_n6_value_is_judged(self):
        whole = b'{"event": "dispatch", "lane": "Z-9"}\r\n'  # a clean line does not heal the odd one
        for name, raw in {
                "null": b'"event": "dispatch", "lane": "Z-9", "n6": null',
                "true, then false": b'"event": "dispatch", "lane": "Z-9", "n6": true, "n6": false',
                "false twice": b'"event": "dispatch", "lane": "Z-9", "n6": false, "n6": false',
                "lane twice": b'"event": "dispatch", "lane": "Z-9", "n6": true, "lane": "Z-8"',
                "event twice": b'"event": "dispatch", "lane": "Z-9", "n6": true, "event": "push"',
                "inner key twice": b'"event": "dispatch", "lane": "Z-9", "x": {"a": 1, "a": 2}'}.items():
            with self.subTest(name):
                self.assertEqual(self.judged(whole + b"{" + raw + b"}\r\n" + whole), self.STOPS)

    def test_a_conveyor_slice_with_a_whole_line_is_left_out(self):
        for name, raw in {"absent": b'"lane": "Z-9"', "false": b'"lane": "Z-9", "n6": false'}.items():
            with self.subTest(name):
                self.assertEqual(self.judged(b'{"event": "dispatch", ' + raw + b"}"), self.GOES)

    # the live log's first line and a live false-pass row (PM26A), with the row's time moved before it
    FIRST = {"ts": "2026-10-09T01:30:58", "event": "dispatch", "lane": "USAGE1", "id": "9e38d4a8",
             "model": "sonnet", "effort": "medium", "file": "20261009-013058-USAGE1.md"}

    def old_row(self, seconds):
        """PM26A's row, ``seconds`` after the first event (local time, as the conveyor writes it)."""
        at = datetime(2026, 10, 9, 1, 30, 58).astimezone(timezone.utc) + timedelta(seconds=seconds)
        (self.n6 / "kpi.db").unlink(missing_ok=True)
        n6_kpi.record(self.n6 / "kpi.db", n6_kpi.KpiRow("PM26A", "n6", True, 1, 0, 0, 0.0043, 0, at))
        return self.check()

    def test_a_row_older_than_the_log_does_not_stop(self):
        self.log(self.FIRST)
        self.assertEqual(self.old_row(-0.000001), self.GOES)
        self.assertEqual(self.old_row(0), self.STOPS)  # not older: no line of it is a missing line

    def test_neg_a_row_is_not_older_when_the_log_start_or_the_slice_is_in_doubt(self):
        whole = json.dumps(self.FIRST).encode()
        n6 = json.dumps({**self.FIRST, "lane": "PM26A", "n6": True}).encode()
        for name, raw in {"no ts": b'{"event": "push"}', "odd ts": whole.replace(b"T01:30:58", b""),
                          "number": b'{"ts": 1791500000, "event": "push"}',
                          "year 1": whole.replace(b"2026-10", b"0001-01"),
                          "ts twice": b'{"ts": "2026-10-08T00:00:00", ' + whole[1:],
                          "nul fill first": b"\0" * 60 + whole, "blank line first": b"\r\n" + whole,
                          "n6 started it": whole + b"\r\n" + n6}.items():
            with self.subTest(name):
                self.log(raw=raw + b"\r\n")
                self.assertEqual(self.old_row(-86400), self.STOPS)

    def test_an_odd_first_time_puts_no_other_slice_in_doubt(self):
        for ts in (None, "2026-10-09", "0001-01-09T01:30:58"):
            with self.subTest(ts):
                self.log({**self.FIRST, "ts": ts})
                (self.n6 / "kpi.db").unlink(missing_ok=True)
                self.row(AFTER, defects=1, sid="USAGE1")
                self.assertEqual(self.check(), self.GOES)

    def test_neg_a_log_that_grows_while_it_is_read_is_read_up_to_the_cap(self):
        self.log(self.OTHER)
        path = self.root / "build" / "conveyor" / "events.jsonl"
        line = path.read_bytes()
        with open(path, "rb") as small:
            grown = io.BytesIO(line * 1000)
            grown.fileno = small.fileno  # the size asked at the start is one line
            with (mock.patch.object(lr, "_EVENTS_MAX", 10 * len(line)),
                  mock.patch.object(lr, "open", return_value=contextlib.nullcontext(grown), create=True)):
                self.assertIsNone(lr._starts(path))
            self.assertEqual(grown.tell(), 10 * len(line) + 1)

    def test_blank_lane_is_refused(self):
        self.row(AFTER, defects=1, sid="CLREV-Z-9")
        for lane in (b'null', b'""', b'" "', b'"Z-9 "', b'["Z-9"]', b'7'):
            for name, raw in {"n6": b'"lane": ' + lane + b', "n6": true', "n6 null": b'"lane": ' + lane + b', "n6": null',
                              "after a lane": b'"lane": "Z-8", "n6": true, "lane": ' + lane,
                              "before a lane": b'"lane": ' + lane + b', "n6": true, "lane": "Z-8"',
                              "no n6": b'"lane": "Z-8", "lane": ' + lane}.items():
                with self.subTest(name, lane=lane):
                    self.log(self.OTHER, raw=b'{"event": "dispatch", ' + raw + b"}\r\n")
                    self.assertEqual(self.check(), self.STOPS)

    def fill(self, *events, tail=b""):
        """Z-9 has a whole line of the conveyor; the NUL fill after it may stand where an N6 dispatch was."""
        whole = b'{"ts": "2026-11-01T00:00:00", "event": "dispatch", "lane": "Z-9"}\r\n'
        self.log(raw=whole + b"\0" * 359 + b"\r\n".join(json.dumps(ev).encode() for ev in events) + tail)
        return self.check()

    def test_log_with_lost_lines_never_continues(self):
        write_signed(self.n6)  # LIMITED opened on 2 Dec: the cut
        self.row(AFTER, defects=1)
        push = {"ts": "2026-12-05T00:00:00", "event": "push"}
        old = {**push, "ts": "2026-11-19T22:34:21"}  # the live log's own fill, older than the cut
        self.assertEqual(self.fill(old, push, tail=b"\r\n"), self.GOES)
        for name, events, tail in (("a new fill", (push, old), b"\r\n"), ("the fill is the end", (), b""),
                                   ("the fill is the last line", (), b"\r\n"),
                                   ("a blank line after it", (), b"\r\n\r\n" + json.dumps(push).encode() + b"\r\n"),
                                   ("the last line has no end", (old,), b""),
                                   ("two times after it", (), b'{"ts": "2026-12-05T00:00:00", "event": "push", '
                                                              b'"ts": "2026-11-19T00:00:00"}\r\n')):
            with self.subTest(name):
                self.assertEqual(self.fill(*events, tail=tail), self.STOPS)
        for name, raw in {"all nul": b"\0" * 4096, "empty": b"", "blank only": b"\r\n \r\n",
                          "a cut line": b'{"event": "dispatch", "lane": "Z-9"}',
                          "a cut line of another": b'{"event": "dispatch", "lane": "Z-9"}\r\n{"event": "push"}'}.items():
            with self.subTest(name):
                self.log(raw=raw)
                self.assertEqual(self.check(), self.STOPS)

    def test_neg_a_later_old_fill_does_not_hide_a_new_one(self):
        write_signed(self.n6)
        self.row(AFTER, defects=1)
        new, old = ({"ts": f"2026-{day}T00:00:00", "event": "push"} for day in ("12-05", "11-19"))
        self.assertEqual(self.fill(new, tail=b"\r\n" + b"\0" * 9 + json.dumps(old).encode() + b"\r\n"), self.STOPS)

    def test_quota_share_still_counts_every_row(self):
        self.log(self.OTHER)
        StopGate.kpi(self, "CLREV-Z-9", "n6", 30, at=AFTER)
        StopGate.kpi(self, "CLREV-Z-9", "conveyor", 70, at=AFTER)
        self.real()
        got = lr._stop_inputs(self.root)
        self.assertEqual((got["n6_share_pct"], [r.source for r in got["rows"]]), (30.0, ["conveyor"]))


class DepsSettled(unittest.TestCase):
    """N6DEPDONE1: pending rows the conveyor finished well are settled in sync_backlog; why any
    other row waits is noted when it changes. Temp root only."""

    setUp, on, backlog, ports, live, run_port, state, lanes = (
        LimitedRun.setUp, LimitedRun.on, LimitedRun.backlog, LimitedRun.ports, LimitedRun.live,
        LimitedRun.run_port, ClaimFlow.state, ClaimFlow.lanes)

    def slices(self, *rows):
        """backlog.json: a str is a plain conveyor row (not n6-marked)."""
        conv = self.root / "build" / "conveyor"
        conv.mkdir(parents=True, exist_ok=True)
        (conv / "backlog.json").write_text(json.dumps({"slices": [
            {"id": r, "tier": "T1"} if isinstance(r, str) else r for r in rows]}), encoding="utf-8")

    def pair(self):
        """C-4 waits for A-1; the switch is on again."""
        self.on()
        self.backlog(n6_deps.Item("A-1"), n6_deps.Item("C-4", ("A-1",)))
        self.slices("A-1", "C-4")

    def sync(self):
        return lr.sync_backlog(self.root, self.n6 / "deps.json", self.clock)

    def tick(self, **kw):
        return lr.tick(self.root, self.ports(**kw))

    def row(self, lane, item=None):
        """The state of one pending row after a sync with ``lane`` as its lanes.json entry."""
        self.setUp()
        item = item or n6_deps.Item("X")
        self.backlog(item)
        self.lanes({"other": {}, item.slice_id: lane})
        self.sync()
        return self.state(item.slice_id)

    def test_conveyor_pass_while_off_is_done_and_the_dependent_starts(self):
        self.pair()
        self.lanes({"A-1": {"finished": True, "status": "PASS"}})
        (self.n6 / "LIMITED_ON").unlink()
        self.assertEqual(self.tick(), [])
        self.assertEqual(self.state(), "pending")  # OFF: zero N6 actions
        self.on()
        self.tick()
        self.assertEqual(self.state(), "done")
        self.assertEqual(self.ran, ["C-4"])  # A-1 itself never ran in N6

    def test_conveyor_blocked_is_only_noted_and_a_healed_lane_is_settled(self):
        self.pair()
        self.lanes({"A-1": {"finished": True, "status": "BLOCKED"}})
        self.assertEqual(self.held(self.tick()), ["C-4: held (dependency A-1 finished BLOCKED)",
                                                  "A-1: held (lane finished BLOCKED)"])
        self.assertEqual((self.state(), self.state("C-4"), self.ran), ("pending", "pending", []))
        self.lanes({"A-1": {"finished": True, "status": "PASS"}})  # the conveyor's heal()
        self.tick()
        self.assertEqual((self.state(), self.ran), ("done", ["C-4"]))

    def test_only_the_conveyors_good_words_are_recorded(self):
        self.assertEqual(lr.GOOD, conveyor.GOOD)
        for status in (*conveyor.GOOD, " pass "):
            with self.subTest(status=status):
                self.assertEqual(self.row({"finished": True, "status": status}), "done")
        for status in (*conveyor.BAD, "DROPPED", "STUCK", "PASSED", "PASS?", "CI_PENDING", "DEAD",
                       "MISSING", "", "pa\u00df", "pa\u017f\u017f", "PASS\x1b"):  # upper() makes two of them PASS
            with self.subTest(status=status):
                self.assertEqual(self.row({"finished": True, "status": status}), "pending")

    def test_a_running_or_unreadable_lane_is_untouched(self):
        for lane in ({}, {"status": "PASS"}, {"finished": 1, "status": "PASS"}, [], "PASS", None,
                     {"finished": "true", "status": "PASS"}, {"finished": True},
                     {"finished": True, "status": None}, {"finished": True, "status": ["PASS"]}):
            with self.subTest(lane=lane):
                self.assertEqual(self.row(lane), "pending")

    def test_a_row_n6_does_not_start_says_why(self):
        self.on()
        self.backlog(*(n6_deps.Item(i) for i in ("GONE", "INT-3", "KEPT", "LANE", "SENT")))
        self.slices("KEPT")
        self.lanes({"LANE": {"finished": True, "status": "\x1b[2JOK"},
                    "INT-3": {"finished": True, "status": "PASS"}})
        started = self.root / "build" / "conveyor" / "inbox" / "started"
        started.mkdir(parents=True)
        (started / "20261222-120000-SENT.md").write_text("x", encoding="utf-8")
        mine = "not T1, INT, with the conveyor or lanes.json unreadable"
        self.assertEqual(self.tick(tier=lambda s: "T2"), [
            "GONE: held (row left the backlog)", "INT-3: held (lane finished PASS, "
            "not recorded: INT row, busy lock or unusable settled.json)", f"KEPT: held ({mine})",
            "LANE: held (lane has no final status)", f"SENT: held ({mine})"])
        self.assertEqual({self.state(i) for i in ("GONE", "KEPT", "LANE", "SENT")}, {"pending"})

    def test_an_odd_backlog_never_settles_a_row(self):
        """F3: backlog.json is written by hand too, so only a note may hang on it."""
        rows = [json.dumps([7, {"tier": "T1"}, {"id": odd}, {"id": "X"}]).encode()
                for odd in ("", " ", "\t", "\u200b", "GONE\u200b", 7, None, ["GONE"])]
        self.on()
        self.backlog(n6_deps.Item("GONE"))
        self.lanes({"X": {}})
        for raw in (b"", b"{}", b"[]", b'{"slices": [', b'[{"id": "\xff"}]', *rows,
                    b'{"slices": [{"id": "GONE"}], "slices": [{"id": "X"}]}'):
            with self.subTest(raw=raw):
                (self.root / "build" / "conveyor" / "backlog.json").write_bytes(raw)
                self.tick(tier=lambda s: None)
                self.assertEqual(self.state("GONE"), "pending")

    def test_empty_or_unreadable_lanes_settle_nothing(self):
        self.backlog(n6_deps.Item("X"))
        self.slices("X")
        done = b'{"X": {"finished": true, "status": "PASS"}'
        for raw in (b"", b"{}", b'["X"]', b"null", done, done + b', "\xff": 1}', b"[" * 200_000):
            with self.subTest(raw=raw[:60]):
                (self.root / "build" / "conveyor" / "lanes.json").write_bytes(raw)
                self.assertEqual((self.sync(), self.state("X")), ([], "pending"))

    def test_backfill_leaves_the_settled_rows_out(self):
        self.backlog(n6_deps.Item("X"), n6_deps.Item("Y"))
        good = {"finished": True, "status": "PASS"}
        self.lanes({"X": good})
        self.sync()
        self.lanes({"X": good, "Y": good})
        self.sync()
        settled = self.n6 / "settled.json"
        self.assertEqual(json.loads(settled.read_text(encoding="utf-8")), ["X", "Y"])
        self.assertEqual(lr.backfill(self.root), [
            "SETTLED: 2 left out (finished by the conveyor, not run by N6)", "EVIDENCED: 0 of 0"])
        settled.write_text("{", encoding="utf-8")
        out = lr.backfill(self.root)
        self.assertEqual((out[0], out[-1]), (
            "settled.json unreadable: rows the conveyor finished are counted too", "EVIDENCED: 0 of 2"))

    def test_the_settled_id_is_stored_before_the_record(self):
        self.backlog(n6_deps.Item("X"))
        self.lanes({"X": {"finished": True, "status": "PASS"}})
        settled = self.n6 / "settled.json"
        for raw in ("{", '{"X": 1}', "[7]", "null"):  # unreadable: nothing is recorded
            settled.write_text(raw, encoding="utf-8")
            self.assertEqual((self.sync(), self.state("X")), ([], "pending"))
        settled.unlink()
        with mock.patch.object(lr, "_put", side_effect=OSError):
            self.assertEqual((self.sync(), self.state("X")), ([], "pending"))
        with mock.patch.object(n6_deps, "record", side_effect=OSError), self.assertRaises(OSError):
            self.sync()
        for state in ("pending", "done"):  # the id once, also after the retry
            self.assertEqual((json.loads(settled.read_text("utf-8")), self.state("X")), (["X"], state))
            self.sync()

    def test_an_oversize_file_is_unreadable(self):
        self.backlog(n6_deps.Item("X"))
        self.lanes({"X": {"finished": True, "status": "PASS"}})
        size = (self.root / "build" / "conveyor" / "lanes.json").stat().st_size
        with mock.patch.object(lr, "_JSON_MAX", size - 1):
            self.assertEqual((self.sync(), self.state("X")), ([], "pending"))
        with mock.patch.object(lr, "_JSON_MAX", size):  # exactly the cap is fine
            self.assertEqual(self.sync(), ["X: done (finished by the conveyor)"])
        self.slices("X")
        with mock.patch.object(lr, "_JSON_MAX", 5), self.assertRaisesRegex(ValueError, "oversize"):
            self.sync()

    def test_int_row_is_untouched(self):
        for item in (n6_deps.Item("X", is_int=True), n6_deps.Item("INT-3"), n6_deps.Item("int9")):
            with self.subTest(item=item.slice_id):
                self.assertEqual(self.row({"finished": True, "status": "PASS"}, item), "pending")

    def test_started_done_and_blocked_rows_are_untouched(self):
        deps = self.n6 / "deps.json"
        self.backlog(*(n6_deps.Item(s) for s in "SDB"))
        n6_deps.mark_started(deps, "S", lambda sha: True)
        n6_deps.record(deps, "D", "done")
        n6_deps.record(deps, "B", "blocked")
        self.lanes({s: {"finished": True, "status": "PASS"} for s in "SDB"})
        before = deps.read_bytes()
        self.assertEqual((self.sync(), deps.read_bytes()), ([], before))

    def test_a_held_lock_or_lease_settles_nothing(self):
        self.backlog(n6_deps.Item("X"))
        self.lanes({"X": {"finished": True, "status": "PASS"}})
        lease = self.n6 / "lease.json"
        with n6_lease._locked(lease) as got:
            self.assertEqual((got, self.sync()), (True, []))
        lease.write_text("{", encoding="utf-8")
        self.assertEqual(self.sync(), [])
        lease.unlink()
        self.assertIsNotNone(n6_lease.acquire(lease, "t", "Z", 600.0, self.clock))
        self.assertEqual((self.sync(), self.state("X")), ([], "pending"))
        self.clock += 601.0  # the lease ran out
        free, real = [], n6_deps.record

        def record(*args, **kw):
            with n6_lease._locked(lease) as got:  # a second writer
                free.append(got)
            return real(*args, **kw)
        with mock.patch.object(n6_deps, "record", record):
            self.assertEqual(self.sync(), ["X: done (finished by the conveyor)"])
        self.assertEqual((free, self.state("X")), ([False], "done"))

    def test_real_size_lanes_file(self):
        """300 lanes with long prompts; one bad entry does not stop the rest."""
        entry = {"finished": True, "status": "PASS", "pid": 4242, "prompt": "satır\n" * 1500}
        self.backlog(n6_deps.Item("BAD"), n6_deps.Item("L7"))
        self.lanes({"BAD": 5, **{f"L{i}": entry for i in range(300)}})
        self.assertEqual(self.sync(), ["L7: done (finished by the conveyor)"])

    def held(self, notes):
        return [n for n in notes if ": held (" in n]

    def test_held_note_is_written_once_and_again_when_the_reason_changes(self):
        self.pair()
        deps = self.n6 / "deps.json"
        n6_deps.mark_started(deps, "A-1", lambda sha: True)
        for state in ("started", "blocked"):
            self.assertEqual(self.held(self.tick()), [f"C-4: held (dependency A-1 is {state})"])
            self.assertEqual(self.held(self.tick()), [])
            if state == "started":
                n6_deps.record(deps, "A-1", "blocked")

    def test_a_set_that_emptied_is_noted_again(self):
        held, lines = (("C-4", "r"), ("B-2", "r")), ["C-4: held (r)", "B-2: held (r)"]
        self.assertEqual(lr._held_notes(self.n6, ()), [])
        self.assertFalse((self.n6 / "held.json").exists())  # nothing held: no file
        for rows, want in ((held, lines), (held, []), (held[::-1], []), ((), []), (held, lines)):
            self.assertEqual(lr._held_notes(self.n6, rows), want)  # the row order is no news
        for raw in (b"", b"{", b"{}", b"null", b"[7]", b"\xff", b"[" * 200_000, b'"C-4: held (r)"'):
            with self.subTest(raw=raw[:20]):  # an unreadable last set means "write it"
                (self.n6 / "held.json").write_bytes(raw)
                self.assertEqual([lr._held_notes(self.n6, held) for _ in "12"], [lines, []])

    def test_an_unknown_dependency_is_noted_even_when_the_store_fails(self):
        self.on()
        self.backlog(n6_deps.Item("C-4", ("NOWHERE",)), n6_deps.Item("A-1"))
        self.lanes({"NOWHERE": {"finished": True, "status": "PASS"}})  # known to the conveyor only
        (self.n6 / "held.json").mkdir()  # cannot be read or replaced
        for _ in range(2):
            self.assertIn("C-4: held (dependency NOWHERE is unknown)", self.tick())
        self.assertEqual(self.ran, ["A-1"])  # and the tick went on

    def test_unreadable_deps_keep_the_last_set(self):
        self.on()
        (self.n6 / "held.json").write_text("[]", encoding="utf-8")
        with mock.patch.object(n6_deps, "pick", return_value=n6_deps.Pick((), (("C-4", "r"),), ("x",), True)):
            self.assertEqual(self.tick(), ["x"])
        self.assertEqual((self.n6 / "held.json").read_text(encoding="utf-8"), "[]")


class PaceLine(unittest.TestCase):
    """N6PACELINE1: a window older than pace.json "days" (line > 100) is open, not unknown."""

    setUp, on, backlog, run_port, states = (LimitedRun.setUp, LimitedRun.on, LimitedRun.backlog,
                                            LimitedRun.run_port, LimitedRun.states)
    ports, write_status = LimitedRun.ports, LimitedInputs.status

    def tick(self, line, **status):
        self.conv = self.root / "build" / "conveyor"
        self.conv.mkdir(parents=True, exist_ok=True)
        self.write_status(pace={"mode": "paced", "pace_line": line, "limit_pct": 95}, **status)
        self.on()
        self.backlog(n6_deps.Item("A-1"))
        sit = lambda sid: lr._situation(sid, self.root, sense=lambda: (T, HEALTHY), now=lambda: T)  # noqa: E731
        stop = lambda sid: lr._stop_check(sid, self.root)  # noqa: E731 - the real 95 % hold
        return lr.tick(self.root, self.ports(situation=sit, stop=stop)), lr.supervise(sit("A-1"))

    def test_a_line_above_100_starts_the_slice(self):
        for line in (100, 100.1, 250):
            with self.subTest(line=line):
                self.setUp()
                self.tick(line, usage_pct=2.0)
                self.assertEqual(self.ran, ["A-1"])
                self.assertFalse((self.n6 / "held_reason.json").exists())

    def test_an_unknown_line_starts_nothing(self):
        for line, rule in ((-1, "O23.unknown"), (float("nan"), None), (float("inf"), None),
                           ("100.1", "pace.unknown_line"), (None, "pace.unknown_line"),
                           (True, "pace.unknown_line"), ([100], "pace.unknown_line")):
            with self.subTest(line=line):
                self.setUp()
                _, decision = self.tick(line, usage_pct=2.0)
                self.assertEqual(self.ran, [])
                if rule:
                    self.assertEqual(decision.rule_id, rule)
                self.assertTrue((self.n6 / "held_reason.json").exists())

    def test_usage_95_with_line_100_is_still_paused(self):
        for line in (100, 250):
            with self.subTest(line=line):
                self.setUp()
                notes, _ = self.tick(line, usage_pct=95.0)
                self.assertEqual(self.ran, [])
                self.assertEqual(notes, ["A-1: handed back (n6 pause: quota_line)"])
                rec = json.loads((self.n6 / "held_reason.json").read_text(encoding="utf-8"))
                self.assertEqual((rec["slice_id"], rec["reason"]), ("A-1", "n6 pause: quota_line"))


class HeldReason(unittest.TestCase):
    """N6PACELINE1: held_reason.json says once per change why a tick started nothing."""

    setUp, on, backlog, run_port, states = (LimitedRun.setUp, LimitedRun.on, LimitedRun.backlog,
                                            LimitedRun.run_port, LimitedRun.states)
    ports, claim_ports, claimed = LimitedRun.ports, ClaimFlow.claim_ports, ClaimFlow.claimed
    state, answer = ClaimFlow.state, ClaimFlow.answer

    def record(self):
        path = self.n6 / "held_reason.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None

    def held(self, reason, **kw):
        """One tick whose stop check pauses with ``reason``."""
        return lr.tick(self.root, self.ports(stop=lambda *a, **k: V("PAUSE", reason), **kw))

    def ready(self, *items):
        self.on()
        self.backlog(*(items or (n6_deps.Item("A-1"),)))

    def test_written_once_and_again_only_on_another_reason(self):
        self.ready()
        self.assertEqual(self.held("one"), ["A-1: handed back (n6 pause: one)"])
        first = {"at": 1000.0, "slice_id": "A-1", "reason": "n6 pause: one"}
        self.assertEqual(self.record(), first)
        self.clock = 2000.0
        with mock.patch.object(lr, "_put", wraps=lr._put) as put:
            self.held("one")
        self.assertNotIn("held_reason.json", [c.args[0].name for c in put.call_args_list])
        self.assertEqual(self.record(), first)
        self.held("two")
        self.assertEqual(self.record(), {"at": 2000.0, "slice_id": "A-1", "reason": "n6 pause: two"})

    def test_the_same_reason_for_another_slice_is_a_change(self):
        self.ready()
        lr._put(self.n6 / "held_reason.json", {"at": 1.0, "slice_id": "C-4", "reason": "n6 pause: one"})
        self.held("one")
        self.assertEqual(self.record(), {"at": 1000.0, "slice_id": "A-1", "reason": "n6 pause: one"})

    def test_a_failing_write_changes_nothing(self):
        self.ready()
        real = lr._put

        def put(path, data):
            if path.name == "held_reason.json":
                raise OSError("disk full")
            return real(path, data)

        snap = self.states()
        with mock.patch.object(lr, "_put", put):
            self.assertEqual(self.held("one"), ["A-1: handed back (n6 pause: one)"])
        self.assertEqual(self.states(), snap)
        self.assertIsNone(self.record())
        (self.n6 / "held_reason.json").mkdir()  # and a real one: the target is a directory
        self.assertEqual(self.held("one"), ["A-1: handed back (n6 pause: one)"])
        self.assertEqual(self.states(), snap)
        lr.tick(self.root, self.ports())
        self.assertEqual(self.ran, ["A-1"])  # and the next tick starts it

    def test_a_damaged_record_is_written_again(self):
        good = {"at": 1.0, "slice_id": "A-1", "reason": "n6 pause: one"}
        odd = [json.dumps({**good, **kw}).encode() for kw in (
            {"at": 1}, {"at": "1"}, {"at": True}, {"at": None}, {"at": float("nan")}, {"at": 10**400},
            {"slice_id": ["A-1"]}, {"reason": None}, {"extra": 1})]
        for raw in (b"", b"{", b"{}", b"null", b"[7]", b"\xff", b"[" * 200_000, *odd):
            with self.subTest(raw=raw[:60]):
                self.setUp()
                self.ready()
                (self.n6 / "held_reason.json").write_bytes(raw)
                self.held("one")
                self.assertEqual(self.record(), {**good, "at": 1000.0})

    def test_a_started_slice_writes_nothing(self):
        self.ready()
        lr.tick(self.root, self.ports())
        self.assertEqual(self.ran, ["A-1"])
        self.assertIsNone(self.record())

    def test_a_started_slice_writes_nothing_although_another_row_waits(self):
        self.ready(n6_deps.Item("A-1"), n6_deps.Item("C-4"))
        lr.tick(self.root, self.ports())
        self.assertEqual((self.ran, self.state("C-4")), (["A-1"], "pending"))
        self.assertIsNone(self.record())

    def test_a_run_whose_bookkeeping_failed_is_not_a_hand_back(self):
        self.ready()
        with mock.patch.object(n6_deps, "record", side_effect=OSError("x")):
            notes = lr.tick(self.root, self.ports())
        self.assertEqual(self.ran, ["A-1"])
        self.assertIn("A-1: ran; bookkeeping failed (OSError)", notes)
        self.assertIsNone(self.record())

    def test_nothing_is_written_without_a_pending_t1_row(self):
        self.ready(n6_deps.Item("B-2"), n6_deps.Item("INT-3", is_int=True))
        self.assertEqual(self.held("one"), [])
        self.assertIsNone(self.record())

    def test_a_row_flagged_int_is_not_waited_for(self):
        self.ready(n6_deps.Item("A-1", is_int=True))  # INT by its flag, not by its name
        lr.tick(self.root, self.ports())
        self.assertEqual((self.ran, self.record()), ([], None))

    def test_a_waiting_row_that_is_not_t1_is_not_named(self):
        self.ready(n6_deps.Item("B-2"), n6_deps.Item("B-3", ("B-2",)), n6_deps.Item("A-1", ("B-2",)))
        lr.tick(self.root, self.ports())
        self.assertEqual((self.ran, self.record()["slice_id"]), ([], "A-1"))

    def test_a_waiting_claim_with_unreadable_rows_is_said_without_a_slice(self):
        self.claimed()
        (self.n6 / "deps.json").write_bytes(b"{")
        self.assertEqual(lr.tick(self.root, self.claim_ports()), ["A-1: claim pending"])
        self.assertEqual(self.record(), {"at": 1000.0, "slice_id": None, "reason": "A-1: claim pending"})

    def test_a_row_that_waits_on_another_is_named_with_its_reason(self):
        self.ready(n6_deps.Item("B-2"), n6_deps.Item("A-1", ("B-2",)))
        notes = lr.tick(self.root, self.ports())
        rec = self.record()
        self.assertEqual((self.ran, rec["slice_id"]), ([], "A-1"))
        self.assertTrue(any(rec["reason"] in n and "A-1" in n for n in notes), (rec, notes))

    def test_a_general_hold_names_the_first_pending_t1_row(self):
        rows = [n6_deps.Item(f"B-{i}") for i in range(300)]  # a real-size backlog
        self.ready(*rows, n6_deps.Item("INT-3", is_int=True), n6_deps.Item("A-1"), n6_deps.Item("C-4"))
        with mock.patch.object(n6_lease, "acquire", return_value=None):
            self.assertEqual(lr.tick(self.root, self.ports())[-1], "lease held: nothing started")
        self.assertEqual(self.record(), {"at": 1000.0, "slice_id": "A-1", "reason": "lease held: nothing started"})

    def test_an_unreadable_backlog_is_said_without_a_slice(self):
        self.on()
        (self.n6 / "deps.json").write_bytes(b"{")
        notes = lr.tick(self.root, self.ports())
        rec = self.record()
        self.assertIsNone(rec["slice_id"])
        self.assertIn(rec["reason"], "; ".join(notes))
        self.assertTrue(rec["reason"])

    def test_a_raising_tick_is_said(self):
        self.ready()
        with mock.patch.object(lr, "_step", side_effect=KeyError("x")):
            self.assertEqual(lr.tick(self.root, self.ports()), ["n6 held: KeyError"])
        self.assertEqual(self.record(), {"at": 1000.0, "slice_id": "A-1", "reason": "n6 held: KeyError"})

    def test_a_raising_tick_is_said_when_no_row_is_known(self):
        self.on()
        with mock.patch.object(lr, "_step", side_effect=KeyError("x")):
            lr.tick(self.root, self.ports())
        self.assertEqual(self.record(), {"at": 1000.0, "slice_id": None, "reason": "n6 held: KeyError"})

    def test_a_refused_claim_and_a_waiting_claim(self):
        claim = self.claimed()
        self.assertEqual(lr.tick(self.root, self.claim_ports()), ["A-1: claim pending"])
        self.assertIsNone(self.record())  # nothing else waits
        self.backlog(n6_deps.Item("C-4"))
        lr.tick(self.root, self.claim_ports())
        self.assertEqual(self.record(), {"at": 1000.0, "slice_id": "C-4", "reason": "A-1: claim pending"})
        self.answer(claim, "refused", "overlap")
        self.assertEqual(lr.tick(self.root, self.claim_ports()), ["A-1: handed back (overlap)"])
        self.assertEqual(self.record(), {"at": 1000.0, "slice_id": "A-1", "reason": "overlap"})


if __name__ == "__main__":
    unittest.main()
