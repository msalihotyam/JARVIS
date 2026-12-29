"""APICREDIT3: credit freshness from the ledger, the 14-day snapshot rule, the margin and the nag.

Fakes only: fake ledger rows, a fixed clock (self.t), temp dirs; no network, no key store, no data/jarvis.db."""
import json
from datetime import date, datetime, timezone
from unittest import mock

from tests.test_api_lane_launch import KEY, MARK, NOW, ApiLane, api, cost_mod, pol, usage_line
from tests.test_api_lane_policy import state

TOPIC = "topic-xyz-credit3"  # a fake ntfy topic that must never reach any output


def day(d):
    return datetime(2026, 12, d, tzinfo=timezone.utc).timestamp()


def jan(d):  # APICREDIT4: the grant of 24 December 2026 ends in January 2027
    return datetime(2027, 1, d, tzinfo=timezone.utc).timestamp()


def row(path, ts):
    """One broker ledger row stamped `ts`."""
    m = cost_mod.Meter(cap=5.0, session="s", clock=lambda: 0.0)
    m.feed(json.loads(usage_line(100)))
    cost_mod.write(path, "OLD", m.final({"type": "result", "total_cost_usd": 0.1}), clock=lambda: ts)


class Margin(ApiLane):
    def test_margin_values_and_mirror(self):
        self.assertEqual((api.margin(30), api.margin(100)), (2.00, 5.00))
        for v in (0.0, 30.0, 39.99, 40.0, 100.0, 230.14):
            self.assertEqual(api.margin(v), pol.margin(v))

    def credits(self, max_left):
        (self.base / api.CREDITS_NAME).write_text(json.dumps(
            {"version": 1, "at": "2026-12-09T23:55:00Z", "remaining": {"max": max_left, "ultra": 0.0}}))

    def check(self, est):
        api._check_credits(self.base, NOW, [], api._credits(self.base, NOW), est)

    def test_check_credits_refuses_what_fits_only_before_the_margin(self):
        self.credits(30.0)  # 30 left, margin 2.00: 28 usable
        with self.assertRaises(api.ApiRefused) as cm:
            self.check(29.0)  # fits 30, not 28
        self.assertIn("credit exhausted", str(cm.exception))
        try:
            self.check(28.0)
        except api.ApiRefused as e:  # another gate (2x daily target) may refuse; never the credit one
            self.assertNotIn("credit exhausted", str(e))

    def test_policy_closes_what_fits_only_before_the_margin(self):
        st = state(credits=[{"remaining_usd": 21.0, "expires": date(2027, 3, 1)}], per_slice_cap_usd=20.0)
        self.assertEqual(pol.decide(st).kind, "CLOSED")  # 21 - 2.00 = 19 < 20
        with mock.patch.object(pol, "margin", return_value=0.0):
            self.assertEqual(pol.decide(st).kind, "OPEN")


class Freshness(ApiLane):
    def no_launch(self, reason):
        self.assertFalse(self.c.api_launch(self.lanes, [self.slice_()], {"S1": "ready"}, set()))
        self.assertEqual(self.spawned, [])
        self.assertEqual(self.c.api_last, ("CLOSED", reason))

    def ledger(self, text):
        (self.base / api.LEDGER_NAME).write_text(text, encoding="utf-8")

    def test_bad_row_closes(self):
        self.ledger("{\n")
        self.no_launch("ledger unreadable")

    def test_unreadable_ledger_closes(self):
        (self.base / api.LEDGER_NAME).mkdir()
        self.no_launch("ledger unreadable")

    def test_future_row_closes(self):
        m = cost_mod.Meter(cap=5.0, session="s", clock=lambda: 0.0)
        m.feed(json.loads(usage_line(100)))
        cost_mod.write(self.base / api.LEDGER_NAME, "OLD", m.final({"type": "result", "total_cost_usd": 0.1}),
                       clock=lambda: NOW + 60)
        self.no_launch("clock went backwards")

    def test_absent_ledger_with_snapshot_is_fresh(self):
        st = self.c.api_state(self.lanes, [], 5.0)
        self.assertIs(st["ledger_ok"], True)

    def test_15_day_snapshot_closes(self):
        self.snapshot("2026-11-25T00:00:00Z")
        self.no_launch("credit snapshot older than 14 days")

    def test_row_appended_during_the_read_is_not_future(self):  # APICREDIT3FIX F1
        real, hits = api.read_ledger, []

        def racing(path):  # the broker appends (and the clock moves) while the conveyor reads
            if not hits:
                hits.append(1)
                self.t = NOW + 1
                row(path, NOW + 1)
            return real(path)
        with mock.patch.object(api, "read_ledger", racing):
            st = self.c.api_state(self.lanes, [], 5.0)
        self.assertIsNotNone(st)
        self.assertNotEqual(self.c.api_last, ("CLOSED", "clock went backwards"))


class Nag(ApiLane):
    def setUp(self):
        super().setUp()
        self.envelope()

    def pending(self):
        return self.c.load_pager().get("pending", []).count("Console bakiyesini oku")

    def decide(self):
        st = self.c.api_state(self.lanes, [self.slice_()], 5.0)
        return pol.decide({**st, "subscription_blocked": "yes"})

    def test_8_day_snapshot_open_and_one_nag_per_utc_day(self):
        self.snapshot("2026-12-02T00:00:00Z")
        self.assertEqual(self.decide().kind, "OPEN")
        self.assertEqual(self.pending(), 1)
        self.t = NOW + 3600
        self.decide()
        self.assertEqual(self.pending(), 1)  # no second ntfy the same UTC day
        ids = [i for i, _, _ in self.c.attention(self.lanes)]
        self.assertEqual(ids.count("credit-nag"), 1)
        self.t = NOW + 86400
        self.decide()
        self.assertEqual(self.pending(), 2)

    def test_fresh_snapshot_no_nag(self):
        self.assertEqual(self.decide().kind, "OPEN")
        self.assertEqual(self.pending(), 0)
        self.assertNotIn("credit-nag", [i for i, _, _ in self.c.attention(self.lanes)])

    def test_credit_one_day_before_expiry_nags_still_open(self):
        self.t = day(17)  # the "max" credit expires 2026-12-18
        self.snapshot("2026-12-16T23:00:00Z")
        self.assertEqual(self.decide().kind, "OPEN")
        self.assertEqual(self.pending(), 1)

    def ids(self):
        return [i for i, _, _ in self.c.attention(self.lanes)]

    def test_unreadable_ledger_does_not_page_twice_a_day(self):  # APICREDIT3FIX F2 as found
        self.t = day(17)  # expiry-only nag: "max" ends 2026-12-18, the snapshot is 1 h old
        self.snapshot("2026-12-16T23:00:00Z")
        p = self.base / api.LEDGER_NAME
        good = p.read_bytes() if p.exists() else None
        self.decide()
        self.assertEqual(self.pending(), 1)
        p.write_text("{\n", encoding="utf-8")
        self.c.api_state(self.lanes, [self.slice_()], 5.0)
        if good is None:
            p.unlink()
        else:
            p.write_bytes(good)
        self.decide()
        self.assertEqual(self.pending(), 1)
        self.assertIn("credit-nag", self.ids())

    def test_nag_cleared_and_raised_again_same_day_pages_once(self):  # APICREDIT3FIX F2: clearing keeps the day
        self.snapshot("2026-12-02T00:00:00Z")
        self.decide()
        self.snapshot("2026-12-09T23:55:00Z")
        self.decide()
        self.assertNotIn("credit-nag", self.ids())
        self.snapshot("2026-12-02T00:00:00Z")
        self.decide()
        self.assertEqual(self.pending(), 1)
        self.assertIn("credit-nag", self.ids())

    def test_pager_without_the_paged_day_does_not_page_again(self):  # APICREDIT3FIX F2: pager file from before
        self.snapshot("2026-12-02T00:00:00Z")
        self.c.pager_flag("credit_nag", ["2026-12-10", NOW])
        self.decide()
        self.assertEqual(self.pending(), 0)
        self.assertIn("credit-nag", self.ids())

    def test_nag_clears_after_the_last_expiry(self):  # APICREDIT3FIX F3
        self.t = jan(23)  # APICREDIT4: "ultra" (today's grant) ends 2027-01-24: its last day is today
        self.snapshot("2027-01-22T00:00:00Z")
        self.assertIsNotNone(self.c.api_state(self.lanes, [self.slice_()], 5.0))
        self.assertIn("credit-nag", self.ids())
        self.t = jan(25)  # period over, snapshot 3 days old: nothing is due
        self.assertIsNone(self.c.api_state(self.lanes, [self.slice_()], 5.0))
        self.assertNotIn("credit-nag", self.ids())

    def test_future_row_still_updates_the_nag(self):  # APICREDIT3FIX F3
        self.snapshot("2026-12-02T00:00:00Z")
        row(self.base / api.LEDGER_NAME, NOW + 60)
        self.assertIsNone(self.c.api_state(self.lanes, [self.slice_()], 5.0))
        self.assertEqual(self.c.api_last, ("CLOSED", "clock went backwards"))
        self.assertEqual(self.pending(), 1)
        self.assertIn("credit-nag", self.ids())

    def test_an_old_grant_reading_closes_the_lane_under_its_own_name(self):  # APICREDIT4FIX2 (F2)
        self.t = datetime(2026, 12, 29, 12, tzinfo=timezone.utc).timestamp()
        self.snapshot("2026-12-19T17:14:18Z")  # the review's repro: read five days before the grant began
        with mock.patch.object(api, "CREDIT_STARTS", {"ultra": datetime(2026, 12, 24, tzinfo=timezone.utc)}):
            self.assertIsNone(self.c.api_state(self.lanes, [self.slice_()], 5.0))
            self.assertEqual(self.c.api_last, ("CLOSED", "state unreadable: OldReading"))
            self.snapshot("2026-12-29T13:00:00Z")  # any other snapshot fault keeps the general name
            self.assertIsNone(self.c.api_state(self.lanes, [self.slice_()], 5.0))
            self.assertEqual(self.c.api_last, ("CLOSED", "state unreadable: ApiRefused"))
        self.assertEqual(self.spawned, [])

    def test_no_secret_in_outputs(self):
        self.snapshot("2026-12-02T00:00:00Z")
        with mock.patch.dict("os.environ", {"JARVIS_NTFY_TOPIC": TOPIC}):
            self.decide()
            self.c.write_status(self.lanes, self.c.attention(self.lanes))
        self.assertNotIn(TOPIC, self.c.load_pager().get("pending", []))
        text = self.disk_text()
        self.assertIn("Console bakiyesini oku", text)
        for s in (KEY, MARK, TOPIC):
            self.assertNotIn(s, text)
