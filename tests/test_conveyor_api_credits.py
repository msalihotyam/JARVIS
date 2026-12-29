"""APICREDIT2: the broker budgets against the two promotional credits in api_credits.json (hard
stop at what is left, a daily target that drains each credit before it expires, a stop at 2x it).
Fake transports + a fake credential reader, temp roots, an injected clock; no network, no real
ledger, never data/jarvis.db."""
import ast
import contextlib
import importlib.util
import inspect
import io
import json
import os
import re
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest import mock

from tests import adversarial

_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
_SPEC = importlib.util.spec_from_file_location("conveyor_api_credits_under_test", _SCRIPTS / "conveyor_api.py")
api = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(api)
_LC_SPEC = importlib.util.spec_from_file_location("api_lane_cost_credits_under_test", _SCRIPTS / "api_lane_cost.py")
lc = importlib.util.module_from_spec(_LC_SPEC)
_LC_SPEC.loader.exec_module(lc)

KEY = "sk-ant-api03-TESTONLY_secret-0123456789"
HAIKU, SONNET, OPUS, FABLE = "claude-haiku-5-5", "claude-sonnet-5-6", "claude-opus-5-6", "claude-fable-5-2"
MSG = [{"role": "user", "content": "hi"}]
AT = "2026-12-01T00:00:00Z"
TOTAL = 230.14
# APICREDIT4: this module is about the two December 2026 grants on its own December clock (AT, d()); the
# module's real table moved on to the grant of 24 December, so Base pins the December one (as FIXTURE_END does).
DEC_GRANTS = {"max": (100.00, datetime(2026, 12, 18, tzinfo=timezone.utc)),
              "ultra": (130.14, datetime(2026, 12, 27, tzinfo=timezone.utc))}


def d(day, hour=12):
    return datetime(2026, 12, day, hour, tzinfo=timezone.utc).timestamp()


NOW = d(3)


def ticks(*ts):  # an injected clock: each reading the next value, the last one repeats
    ts = list(ts)
    return lambda: ts.pop(0) if len(ts) > 1 else ts[0]


def ok_body():
    return json.dumps({"content": [{"type": "text", "text": "hello"}],
                       "usage": {"input_tokens": 10, "output_tokens": 5}}).encode()


def good(**kw):
    o = {"version": 1, "at": AT, "remaining": {"max": 100.0, "ultra": 130.14}}
    o.update(kw)
    return o


def rem(**kw):
    return good(remaining={**{"max": 100.0, "ultra": 130.14}, **kw})


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "build" / "conveyor"
        self.root.mkdir(parents=True)
        self.ledger = self.root / api.LEDGER_NAME
        self.sent, self.got = [], []
        self.reply = (200, ok_body())
        for pin in (mock.patch.object(api, "ROOT", self.root), mock.patch.object(api, "IMAGE_ROOT", self.root.parent),
                    mock.patch.object(api, "cut_set", lambda: False),
                    mock.patch.object(api, "CREDIT_GRANTS", DEC_GRANTS),
                    mock.patch.object(api, "CREDIT_STARTS", {})):  # APICREDIT4FIX: the December table has no start
            pin.start()
            self.addCleanup(pin.stop)

    def reader(self):
        return KEY

    def post(self, url, headers, body, timeout):
        self.sent.append(url)
        return self.reply

    def get(self, url, headers, body, timeout):
        self.got.append(url)
        return 200, json.dumps({"processing_status": "in_progress"}).encode()

    def snap(self, o=None):
        self.raw(json.dumps(good() if o is None else o))

    def raw(self, text):
        (self.root / api.CREDITS_NAME).write_text(text, encoding="utf-8")

    def caps(self, **o):
        (self.root / api.CAPS_NAME).write_text(json.dumps(o), encoding="utf-8")

    def spend(self, *rows):  # (ts, usd)
        with open(self.ledger, "a", encoding="utf-8") as f:
            for t, usd in rows:
                f.write(json.dumps({"ts": t, "usd": usd, "purpose": "night"}) + "\n")

    def rows(self):
        return api.read_ledger(self.ledger)

    def send(self, model=HAIKU, now=NOW):
        return api.send("prescreen", model, "sys", MSG, 100, root=self.root, clock=lambda: now,
                        reader=self.reader, post=self.post)

    def submit(self, model=HAIKU, now=NOW):
        return api.submit("night", [{"custom_id": "a", "model": model, "messages": MSG, "max_tokens": 100}],
                          root=self.root, clock=lambda: now, reader=self.reader, post=self.post)

    def call(self, model=HAIKU, now=NOW):
        return api.call(model, "sys", MSG, 100, "orch test", root=self.root, clock=lambda: now,
                        reader=self.reader, post=self.post)

    def envelope(self, usd=1.0, now=NOW):
        return api.open_envelope(usd, "orch test", root=self.root, clock=lambda: now)

    def bookings(self, now=NOW):
        return {"send": lambda: self.send(now=now), "submit": lambda: self.submit(now=now),
                "call": lambda: self.call(now=now), "envelope": lambda: self.envelope(now=now)}

    def refused(self, fn, needle):
        with self.assertRaises(api.ApiRefused) as cm:
            fn()
        self.assertIn(needle, str(cm.exception))
        self.assertEqual(self.sent, [], "a refusal must come before any request")
        return str(cm.exception)

    def check(self, now, est, today=0.0):  # the credit budget alone, as _guard runs it
        return api._check_credits(self.root, now, self.rows(), api._credits(self.root, now), est)


class SnapshotShapeTest(Base):
    BAD = {
        "missing key": json.dumps({"version": 1, "at": AT}),
        "extra key": json.dumps(good(note="x")),
        "version 2": json.dumps(good(version=2)),
        "version true": json.dumps(good(version=True)),
        "version str": json.dumps(good(version="1")),
        "unknown credit": json.dumps(good(remaining={"max": 1, "ultra": 1, "pro": 1})),
        "missing credit": json.dumps(good(remaining={"max": 1})),
        "remaining list": json.dumps(good(remaining=[1, 2])),
        "bool": json.dumps(rem(max=True)),
        "str": json.dumps(rem(ultra="5")),
        "nan": json.dumps(rem(max=float("nan"))),
        "inf": json.dumps(rem(ultra=float("inf"))),
        "negative": json.dumps(rem(max=-1)),
        "huge int": json.dumps(rem(ultra=10 ** 400)),
        "max above grant": json.dumps(rem(max=100.01)),
        "ultra above grant": json.dumps(rem(ultra=130.15)),
        "at unparsable": json.dumps(good(at="yesterday")),
        "at naive": json.dumps(good(at="2026-12-01T00:00:00")),
        "at offset no Z": json.dumps(good(at="2026-12-01T00:00:00+00:00")),
        "at double offset": json.dumps(good(at="2026-12-01T00:00:00+01:00Z")),
        "at number": json.dumps(good(at=1764547200)),
        "at future": json.dumps(good(at="2026-12-04T00:00:00Z")),
        "invalid json": "{",
        "empty": "",
        "list": "[]",
        "deep": "[" * 5000 + "]" * 5000,
        # APICREDIT2FIX F1: a duplicate key at any level refuses (json last-wins would take the 100)
        "dup nested credit": '{"version": 1, "at": "%s", "remaining": {"max": 5, "ultra": 0, "max": 100}}' % AT,
        "dup escaped credit": '{"version": 1, "at": "%s", "remaining": {"max": 5, "ultra": 0, "m\\u0061x": 100}}' % AT,
        "dup top remaining": ('{"version": 1, "at": "%s", "remaining": {"max": 5, "ultra": 0}, '
                              '"remaining": {"max": 100, "ultra": 130.14}}' % AT),
        "dup version": '{"version": 1, "version": 1, "at": "%s", "remaining": {"max": 5, "ultra": 0}}' % AT,
        "dup at": ('{"version": 1, "at": "2026-11-01T00:00:00Z", "at": "%s", '
                   '"remaining": {"max": 5, "ultra": 0}}' % AT),
        # APICREDIT2FIX2 F1: a date-only "at" parses naive (local midnight), so it refuses
        "at date only": json.dumps(good(at="2026-12-01Z")),
        "at week date": json.dumps(good(at="2026-W49-2Z")),
        "at basic date": json.dumps(good(at="20261201Z")),
    }

    def test_aware_at_forms_still_book(self):
        for at in ("2026-12-01T00Z", "20261201T000000Z", "2026-12-01 00:00Z"):
            with self.subTest(at=at):
                self.snap(good(at=at))
                self.assertEqual(api._credits(self.root, NOW)["at"], d(1, 0))

    def test_neg_duplicate_keys_refuse_in_every_hand_written_config(self):
        for name, text in {"caps top": '{"daily_usd": 1, "daily_usd": 100}',
                           "caps top callers": '{"callers": {}, "callers": {}}',
                           "caps nested": '{"callers": {"orch": 1, "orch": 100}}',
                           "caps escaped": '{"monthly_usd": 1, "monthly_\\u0075sd": 100}'}.items():
            with self.subTest(file=name):
                (self.root / api.CAPS_NAME).write_text(text, encoding="utf-8")
                with self.assertRaisesRegex(api.ApiRefused, re.escape(api.CAPS_NAME) + " unreadable"):
                    api._override(self.root)
        env = json.dumps(api.ENVELOPES_DEFAULT)
        (self.root / api.ENVELOPES_NAME).write_text(env[:-1] + ', "monthly_usd": 0}', encoding="utf-8")
        with self.assertRaisesRegex(api.ApiRefused, "envelope config unreadable"):
            api._envelope_config(self.root)

    def test_neg_every_booking_refuses_a_bad_snapshot(self):
        self.snap()
        self.reply = (200, json.dumps({"id": "msgbatch_01"}).encode())
        ref = self.submit()
        self.reply, self.sent = (200, ok_body()), []
        before = self.ledger.read_text(encoding="utf-8")
        for name, text in self.BAD.items():
            self.raw(text)
            for what, fn in {**self.bookings(), "collect": lambda: api.collect(
                    ref, root=self.root, clock=lambda: NOW + 60, reader=self.reader, get=self.get)}.items():
                with self.subTest(snapshot=name, booking=what):
                    msg = self.refused(fn, api.CREDITS_NAME)
                    self.assertNotIn("cap", msg)
        self.assertEqual(self.got, [])
        self.assertEqual(self.ledger.read_text(encoding="utf-8"), before)

    def test_good_snapshot_books_and_ledger_format_is_unchanged(self):
        self.send()
        plain = set(self.rows()[-1])
        self.snap()
        with mock.patch.object(api, "check_budget", wraps=api.check_budget) as cb:
            self.send()
        cb.assert_not_called()
        self.assertEqual(set(self.rows()[-1]), plain)

    def test_absent_file_keeps_the_old_budget(self):
        with mock.patch.object(api, "check_budget", wraps=api.check_budget) as cb:
            self.send()
        cb.assert_called_once()
        with self.assertRaisesRegex(api.ApiRefused, "absent"):
            api.credit_left(self.root, NOW, [])


class DrawOrderTest(Base):
    def left(self, now, rows):
        return {k: round(v, 6) for k, v, _ in api.credit_left(self.root, now, rows)}

    def test_max_drains_first_then_ultra(self):
        self.snap()
        r = lambda t, usd, **kw: {"ts": t, "usd": usd, **kw}  # noqa: E731
        self.assertEqual(self.left(d(10), [r(d(5), 30)]), {"max": 70.0, "ultra": 130.14})
        self.assertEqual(self.left(d(10), [r(d(5), 120)]), {"max": 0.0, "ultra": 110.14})
        self.assertEqual(self.left(d(10), [r(d(5), 10), r(d(5), 20, release=10)]), {"max": 80.0, "ultra": 130.14})
        self.assertEqual(self.left(d(10), [r(d(5), 30, release=10)]), {"max": 70.0, "ultra": 130.14})  # no reserve
        self.assertEqual(self.left(d(10), [r(datetime(2026, 11, 30, 12, tzinfo=timezone.utc).timestamp(), 50)]),
                         {"max": 100.0, "ultra": 130.14})  # spend before the snapshot is in it already

    def test_max_leftover_is_lost_at_expiry(self):
        self.snap()
        self.assertEqual(self.left(d(17, 23), []), {"max": 100.0, "ultra": 130.14})
        self.assertEqual(self.left(d(18, 0), []), {"max": 0.0, "ultra": 130.14})

    def test_spend_after_max_expiry_draws_ultra_only(self):
        self.snap()
        rows = [{"ts": d(10), "usd": 60}, {"ts": d(20), "usd": 50}]
        self.assertEqual(self.left(d(21), rows), {"max": 0.0, "ultra": 80.14})
        self.assertEqual(self.left(d(17), rows[:1]), {"max": 40.0, "ultra": 130.14})

    # APICREDIT2FIX F2: a release only offsets the reserve booked at its own ts (what every writer does)
    def test_neg_release_across_the_max_expiry_does_not_cancel_ultra_spend(self):
        self.snap()
        rows = [{"ts": d(17, 20), "usd": 10}, {"ts": d(18, 8), "usd": 4, "release": 10}, {"ts": d(20), "usd": 6}]
        left = self.left(d(21), rows)
        self.assertLessEqual(left["ultra"], 124.14)  # was 130.14
        self.assertEqual(left, {"max": 0.0, "ultra": 120.14})
        honest = [{"ts": d(17, 20), "usd": 10}, {"ts": d(17, 20), "usd": 4, "release": 10}, {"ts": d(20), "usd": 6}]
        self.assertEqual(self.left(d(21), honest), {"max": 0.0, "ultra": 124.14})

    def test_neg_release_across_the_snapshot_at_does_not_cancel_later_spend(self):
        self.snap(good(at="2026-12-03T11:27:00Z"))
        rows = [{"ts": d(3, 10), "usd": 10}, {"ts": d(3, 13), "usd": 4, "release": 10}, {"ts": d(4), "usd": 6}]
        left = self.left(d(5), rows)
        self.assertLessEqual(left["max"], 90.49)  # was 100.0
        self.assertEqual(left, {"max": 90.0, "ultra": 130.14})

    def test_neg_a_reserve_is_released_once(self):
        self.snap()
        rows = [{"ts": d(5), "usd": 10}, {"ts": d(5), "usd": 4, "release": 10}, {"ts": d(5), "usd": 0, "release": 10}]
        self.assertEqual(self.left(d(10), rows), {"max": 96.0, "ultra": 130.14})

    def test_neg_release_across_midnight_and_month_start(self):
        self.snap()
        rows = [{"ts": d(3, 23), "usd": 10}, {"ts": d(4, 1), "usd": 4, "release": 10}]
        self.assertEqual(api._day(d(4, 12), rows, api._credits(self.root, d(4, 12)))[1], 4)  # was -6
        self.caps(monthly_usd=10)
        self.spend((datetime(2026, 11, 30, 23, tzinfo=timezone.utc).timestamp(), 10), (d(2), 5))
        with open(self.ledger, "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": d(1, 1), "usd": 4, "release": 10, "purpose": "night"}) + "\n")
        self.refused(lambda: self.check(d(3), 1.5), "monthly cap: spent 9.0000")  # was -1 + 1.5: booked


class TargetTest(Base):
    def test_target_math_by_day(self):
        self.snap()
        for now, t in ((d(3), TOTAL / 24), (d(10), TOTAL / 17), (d(17), 100.0), (d(18), 130.14 / 9),
                       (d(18, 0), 130.14 / 9), (d(26), 130.14)):
            with self.subTest(day=datetime.fromtimestamp(now, timezone.utc).isoformat()):
                today, target, _ = api.daily_target(self.root, now)
                self.assertEqual(today, 0.0)
                self.assertAlmostEqual(target, t, places=9)
        _, _, lefts = api.daily_target(self.root, d(3))
        self.assertEqual(lefts, [("max", 100.0, date(2026, 12, 17)), ("ultra", 130.14, date(2026, 12, 26))])

    def test_light_day_raises_tomorrows_target(self):
        self.snap()
        t10 = api.daily_target(self.root, d(10))[1]
        self.assertAlmostEqual(api.daily_target(self.root, d(11))[1], TOTAL / 16, places=9)
        self.assertGreater(api.daily_target(self.root, d(11))[1], t10)
        self.spend((d(10, 1), t10))
        self.assertAlmostEqual(api.daily_target(self.root, d(10, 20))[0], t10, places=9)
        self.assertAlmostEqual(api.daily_target(self.root, d(11))[1], t10, places=9)

    def test_neg_target_never_negative(self):
        self.snap(rem(max=0, ultra=0))
        self.assertEqual(api.daily_target(self.root, d(3))[1], 0.0)
        self.snap()
        self.spend((d(2), 500.0))
        _, target, lefts = api.daily_target(self.root, d(3))
        self.assertEqual(target, 0.0)
        self.assertEqual([v for _, v, _ in lefts], [0.0, 0.0])
        self.refused(self.send, "credit exhausted")

    def test_neg_period_over_refuses_every_booking(self):
        self.snap()
        for when in (d(27, 0), d(30)):
            for what, fn in self.bookings(when).items():
                with self.subTest(booking=what, when=when):
                    self.refused(fn, "credit period over")
        self.refused(lambda: api.daily_target(self.root, d(27, 0)), "credit period over")


class HardStopTest(Base):
    def setUp(self):
        super().setUp()
        self.snap()
        self.spend((d(20), 100.0))  # ultra left 30.14 on 12-26, target 30.14, stop 60.28
        self.now = d(26)

    def test_exactly_left_fits_and_a_micro_dollar_more_refuses(self):
        self.check(self.now, 28.14)  # APICREDIT3: 30.14 left less the 2.00 margin
        self.refused(lambda: self.check(self.now, 28.140001), "credit exhausted")

    def test_todays_open_envelope_holds_count(self):
        self.envelope(20.0, now=self.now)
        self.refused(lambda: self.envelope(8.15, now=self.now), "credit exhausted")
        self.envelope(8.14, now=self.now)

    def test_neg_api_caps_never_lift_the_hard_stop(self):
        self.caps(monthly_usd=1000, daily_usd=1000)
        self.refused(lambda: self.check(self.now, 28.140001), "credit exhausted")


class DailyStopTest(Base):
    def setUp(self):
        super().setUp()
        self.snap()
        self.stop = 2 * TOTAL / 24

    def test_exactly_2x_target_fits_and_above_refuses(self):
        self.check(NOW, self.stop)
        self.refused(lambda: self.check(NOW, self.stop + 1e-6), "daily stop: 2x target")

    def test_todays_spend_counts(self):
        self.spend((d(3, 1), self.stop - 1))
        self.check(NOW, 1.0)
        self.refused(lambda: self.check(NOW, 1.000001), "daily stop: 2x target")

    def test_smaller_api_caps_daily_binds(self):
        self.caps(daily_usd=5)
        self.check(NOW, 5.0)
        self.refused(lambda: self.check(NOW, 5.000001), "daily stop")

    def test_neg_api_caps_never_raise_the_stop(self):
        self.caps(daily_usd=1000, monthly_usd=1000)
        self.refused(lambda: self.check(NOW, self.stop + 1e-6), "daily stop: 2x target")

    def test_smaller_api_caps_monthly_binds(self):
        self.caps(monthly_usd=3)
        self.spend((d(1), 1.0))
        self.check(NOW, 2.0)
        self.refused(lambda: self.check(NOW, 2.000001), "monthly cap")


class ModelTest(Base):
    def test_neg_opus_refused_by_send_submit_call_but_metered(self):
        self.snap()
        for what, fn in {"send": lambda: self.send(OPUS), "submit": lambda: self.submit(OPUS),
                         "call": lambda: self.call(OPUS)}.items():
            with self.subTest(booking=what):
                self.refused(fn, "model")
        self.assertNotIn(OPUS, api.PRICES)
        self.assertEqual(api.METER_PRICES[OPUS], (4.0, 20.0))
        self.assertEqual(lc.Meter().prices, api.METER_PRICES)

    def test_neg_fable_refused_everywhere(self):
        for what, fn in {"send": lambda: self.send(FABLE), "submit": lambda: self.submit(FABLE),
                         "call": lambda: self.call(FABLE)}.items():
            with self.subTest(booking=what):
                self.refused(fn, "model not allowed")
        self.assertFalse(any("fable" in k for k in (*api.PRICES, *api.METER_PRICES, *lc.Meter().prices)))


class CliTest(Base):
    def run_cli(self):
        out = io.StringIO()
        with mock.patch.object(api.time, "time", lambda: NOW), \
                mock.patch.object(api, "read_credential", side_effect=AssertionError("credential read")), \
                contextlib.redirect_stdout(out):
            rc = api.main(["credits"])
        return rc, out.getvalue()

    def test_credits_line(self):
        self.snap()
        self.spend((d(3, 1), 1.5))
        rc, out = self.run_cli()
        self.assertEqual(rc, 0)
        self.assertEqual(out, "today 1.50 / target 9.59 USD | margin 11.43 | max 98.50 to 2026-12-17 | ultra 130.14 to 2026-12-26\n")
        self.assertIsNone(api.KEY_RE.search(out))

    def test_neg_absent_or_bad_exits_2(self):
        for name, setup in (("absent", lambda: None), ("bad", lambda: self.raw("{"))):
            with self.subTest(name):
                setup()
                rc, out = self.run_cli()
                self.assertEqual(rc, 2)
                self.assertTrue(out.startswith("refused: api_credits.json"))
                self.assertIsNone(api.KEY_RE.search(out))


class PresentButUnreadableTest(Base):
    """APICREDIT2FIX2 F2/F3: a present file that cannot be read refuses; it never reads as absent/empty."""

    def dangle(self, path):
        try:
            os.symlink(self.root / "nowhere", path)
        except OSError:  # no symlink right on this host: a directory is present and unreadable too
            path.mkdir()

    def every_booking_refuses(self, needle):
        for what, fn in self.bookings().items():
            with self.subTest(booking=what):
                self.refused(fn, needle)

    def test_neg_dangling_snapshot_link_refuses(self):
        self.dangle(self.root / api.CREDITS_NAME)
        self.every_booking_refuses(api.CREDITS_NAME)

    def test_neg_snapshot_link_loop_refuses(self):
        p = self.root / api.CREDITS_NAME
        try:
            os.symlink(p, p)
        except OSError:
            p.mkdir()
        self.every_booking_refuses(api.CREDITS_NAME)

    def test_neg_unreadable_ledger_refuses_bookings_and_cli(self):
        self.snap()
        for name, setup in (("non-utf8 mid", lambda: self.ledger.write_bytes(b'{"ts": 1, "usd": 0}\n\xff\n')),
                            ("non-utf8 first", lambda: self.ledger.write_bytes(b"\x80")),
                            ("directory", self.ledger.mkdir)):
            with self.subTest(ledger=name):
                setup()
                with self.assertRaisesRegex(api.ApiRefused, "ledger unreadable"):
                    self.rows()
                self.every_booking_refuses("ledger unreadable")
                rc, out = CliTest.run_cli(self)
                self.assertEqual((rc, out), (2, "refused: ledger unreadable\n"))
                if self.ledger.is_dir():
                    self.ledger.rmdir()
                else:
                    self.ledger.unlink()

    def test_neg_dangling_ledger_link_is_not_an_empty_ledger(self):
        self.dangle(self.ledger)
        # the live-database guard in tests/__init__.py refuses any open() through a dangling link,
        # so the open fails here the way the OS fails it
        with mock.patch.object(api, "open", side_effect=FileNotFoundError, create=True), \
                self.assertRaisesRegex(api.ApiRefused, "ledger unreadable"):
            self.rows()


class SnapshotDayTest(Base):
    """APICREDITFIX4 F1, APICREDITFIX7 K84: nothing is ever put back. Spend after the snapshot's day
    start always lowers the credit; the stop may come early (fail closed), never late."""

    NOW20 = d(20, 14)  # only ultra alive: 12-20..12-27, 7 days

    def noon(self, max_=0.0, ultra=40.0, day=20):
        self.snap(good(at=f"2026-12-{day}T12:00:00Z", remaining={"max": max_, "ultra": ultra}))

    def target(self, now=None):
        return api.daily_target(self.root, now or self.NOW20)[1]

    def test_neg_review_example_no_put_back_stop_11_43(self):
        self.noon()
        self.spend((d(20, 8), 10.0))
        today, target, _ = api.daily_target(self.root, self.NOW20)
        self.assertEqual(today, 10.0)
        self.assertAlmostEqual(target, 40 / 7, places=9)
        self.assertEqual(f"{2 * target:.2f}", "11.43")  # 14.29 when the 10 was put back
        self.refused(lambda: self.check(self.NOW20, 2 * 40 / 7 - 10 + 1e-5), "daily stop: 2x target")
        self.check(self.NOW20, 2 * 40 / 7 - 10)

    def test_neg_exact_never_looser_than_a_midnight_snapshot(self):
        self.snap(good(at="2026-12-20T00:00:00Z", remaining={"max": 0.0, "ultra": 50.0}))
        self.spend((d(20, 8), 10.0))
        exact = self.target()
        self.noon()
        self.assertLessEqual(self.target(), exact + 1e-12)
        self.assertAlmostEqual(self.target(), 40 / 7, places=9)

    def test_snapshot_today_without_earlier_spend_is_unchanged(self):
        self.noon()
        self.assertAlmostEqual(self.target(), 40 / 7, places=9)
        self.spend((d(20, 13), 1.0))  # after "at": today's spend, never put back
        today, target, _ = api.daily_target(self.root, self.NOW20)
        self.assertEqual(today, 1.0)
        self.assertAlmostEqual(target, 40 / 7, places=9)

    def test_neg_snapshot_on_an_earlier_day_is_unchanged(self):
        self.noon(day=19)
        self.spend((d(19, 8), 10.0), (d(20, 8), 3.0))
        today, target, _ = api.daily_target(self.root, self.NOW20)
        self.assertEqual(today, 3.0)
        self.assertAlmostEqual(target, 40 / 7, places=9)  # the 19th's pre-"at" spend is in the snapshot

    def test_neg_settled_net_before_at_is_not_put_back(self):
        self.noon()
        with open(self.ledger, "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": d(20, 8), "usd": 10.0, "purpose": "night"}) + "\n")
            f.write(json.dumps({"ts": d(20, 8), "usd": 3.0, "release": 10.0, "purpose": "night"}) + "\n")
            f.write(json.dumps({"ts": d(20, 9), "usd": 0.0, "release": 5.0, "purpose": "night"}) + "\n")
        self.assertAlmostEqual(self.target(), 40 / 7, places=9)

    def test_neg_k84_no_put_back_toward_the_grant(self):
        now = d(10, 14)
        self.noon(max_=0.0, ultra=125.0, day=10)
        self.spend((d(10, 8), 10.0))
        self.assertAlmostEqual(self.target(now), max(0 / 8, 125 / 17), places=9)
        self.noon(max_=95.0, ultra=130.14, day=10)
        self.assertAlmostEqual(self.target(now), max(95 / 8, 225.14 / 17), places=9)

    def test_neg_hard_stop_still_uses_the_snapshot(self):
        self.noon(ultra=4.0)
        self.spend((d(20, 8), 10.0))
        self.refused(lambda: self.check(self.NOW20, 2.000001), "credit exhausted")  # 4.00 less 2.00 margin

    def put(self, *rows, day=20, ultra=40.0):
        self.ledger.write_text("".join(json.dumps({"purpose": "night", **r}) + "\n" for r in rows),
                               encoding="utf-8")
        self.noon(ultra=ultra, day=day)
        return self.target(d(day, 14))

    def test_neg_review_pending_batch_stop_11_43_refuses_8_usd(self):
        sent = {"ts": d(20, 8), "usd": 4.105801, "status": "sent", "batch": "b1"}
        target = self.put(sent, {"ts": d(20, 8), "usd": 0.0, "server": "x", "status": "batch submitted"})
        self.assertEqual(f"{2 * target:.4f}", "11.4286")
        self.refused(lambda: self.check(self.NOW20, 8.0), "daily stop: 2x target")

    def test_neg_review_dec25_pending_3_leaves_1_usd(self):
        self.assertAlmostEqual(self.put({"ts": d(25, 8), "usd": 3.0, "status": "sent"}, day=25, ultra=4.0),
                               2.0, places=9)  # stop 4, today 3: 1 USD free (3.5 / 2 USD before)

    def test_neg_open_or_unpriced_reserve_is_not_put_back(self):
        sent = {"ts": d(20, 8), "usd": 10.0, "status": "sent"}
        for what, rows in {
                "transport failed": [sent],
                "unpriced answer": [sent, {"ts": d(20, 8), "usd": 0.0, "release": 0.0, "status": 200}],
                "batch unaccepted": [sent, {"ts": d(20, 8), "usd": 0.0, "status": "batch unaccepted", "final": True}],
                "batch expired": [sent, {"ts": d(20, 8), "at": d(20, 9), "usd": 0.0, "release": 0.0,
                                         "status": "batch expired", "final": True}],
                "settle may land after at": [{**sent, "ts": d(20, 12) - 30},
                                             {"ts": d(20, 12) - 30, "usd": 3.0, "release": 10.0, "status": 200}],
                "settle without at": [sent, {"ts": d(20, 8), "usd": 3.0, "release": 10.0, "status": 200}],
        }.items():
            with self.subTest(what):
                self.assertAlmostEqual(self.put(*rows), 40 / 7, places=9)

    def test_neg_billed_before_at_is_not_put_back(self):
        sent = {"ts": d(20, 8), "usd": 10.0, "status": "sent"}
        for what, settle in {"priced call": {"at": d(20, 9), "status": 200},
                             "batch ended before at": {"at": d(20, 11), "status": "batch ended", "final": True}}.items():
            with self.subTest(what):
                self.assertAlmostEqual(self.put(sent, {"ts": d(20, 8), "usd": 3.0, "release": 10.0, **settle}),
                                       40 / 7, places=9)

    def test_neg_batch_settled_at_or_after_at_is_not_put_back(self):
        for at in (d(20, 12), d(20, 13)):
            with self.subTest(at=at):
                self.assertAlmostEqual(self.put({"ts": d(20, 8), "usd": 10.0, "status": "sent", "batch": "b1"},
                                                {"ts": d(20, 8), "at": at, "usd": 3.0, "release": 10.0,
                                                 "status": "batch ended", "final": True}), 40 / 7, places=9)

    def test_neg_settle_time_never_puts_back(self):
        # reserved 11:58, settled before, at or after noon: never put back
        noon = d(20)
        book = {"call": lambda c: api.call(HAIKU, "sys", MSG, 100, "orch test", root=self.root, clock=c,
                                           reader=self.reader, post=self.post),
                "send": lambda c: api.send("prescreen", HAIKU, "sys", MSG, 100, root=self.root, clock=c,
                                           reader=self.reader, post=self.post)}
        for what, fn in book.items():
            for settled in (noon + 60, noon, noon - 60):
                with self.subTest(what, settled=settled - noon):
                    self.ledger.write_text("", encoding="utf-8")
                    self.snap()
                    fn(ticks(noon - 120, settled))
                    self.assertGreater(self.rows()[-1]["usd"], 0)
                    self.noon()
                    self.assertAlmostEqual(self.target(), 40 / 7, places=9)

    def test_neg_k84_spend_before_at_refills_no_credit(self):
        # Dec 17, max (Dec 18) empty at noon, 40 spent at 08: no credit is refilled
        now = d(17, 14)
        self.noon(max_=0.0, ultra=40.0, day=17)
        self.spend((d(17, 8), 40.0))
        put = self.target(now)
        self.ledger.write_text("", encoding="utf-8")
        self.assertAlmostEqual(put, self.target(now), places=9)

    def test_neg_k84_nothing_is_put_back_cdx_f1_to_f4(self):
        sent = {"ts": d(20, 8), "usd": 10.0, "status": "sent"}
        for what, rows in {
                "F1 overflow row": [{"ts": d(20, 8), "usd": 10.0, "purpose": "overflow", "status": "overflow"}],
                "F2 settle with at before at": [sent, {"ts": d(20, 8), "at": d(20, 9), "usd": 3.0,
                                                       "release": 10.0, "status": 200}],
                "F3 batch final before at": [{**sent, "batch": "b1"},
                                             {"ts": d(20, 8), "at": d(20, 11), "usd": 3.0, "release": 10.0,
                                              "batch": "b1", "status": "batch ended", "final": True}],
                "F4 two reserves one ts": [{**sent, "usd": 5.0}, {**sent, "usd": 5.0},
                                           {"ts": d(20, 8), "at": d(20, 9), "usd": 2.0, "release": 5.0,
                                            "status": 200}],
                "plain spend": [{"ts": d(20, 8), "usd": 10.0}],
        }.items():
            with self.subTest(what):
                self.assertAlmostEqual(self.put(*rows), 40 / 7, places=9)
                self.assertGreater(api.daily_target(self.root, self.NOW20)[0], 0)

    def test_neg_k84_spend_after_at_always_lowers_the_credit(self):
        now = d(21, 14)
        self.put()
        full = self.target(now)
        self.put({"ts": d(20, 13), "usd": 10.0})
        spent = self.target(now)
        self.assertLess(spent, full)
        self.put()
        self.noon(ultra=30.0)
        self.assertAlmostEqual(spent, self.target(now), places=9)
        self.put({"ts": d(20, 8), "usd": 10.0}, {"ts": d(20, 13), "usd": 10.0})
        self.assertAlmostEqual(self.target(now), spent, places=9)


class DamagedLedgerTest(Base):
    """APICREDITFIX4 F2: a nesting bomb, an over-range number or an oversized ledger refuses
    (bookings and the credits CLI, exit 2); never a traceback."""

    def setUp(self):
        super().setUp()
        self.snap()

    def write(self, text):
        self.ledger.write_text(text, encoding="utf-8")

    def cli_refuses(self, needle):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc, out = CliTest.run_cli(self)
        self.assertEqual((rc, err.getvalue()), (2, ""))
        self.assertTrue(out.startswith(f"refused: {needle}"), out)
        for what, fn in self.bookings().items():
            with self.subTest(booking=what):
                self.refused(fn, needle)

    def test_neg_nesting_bomb_row_refuses(self):
        for row in (adversarial.deep_json(), '{"ts": 1, "usd": ' + adversarial.deep_json(100000) + "}"):
            with self.subTest(len=len(row)):
                self.write('{"ts": 1, "usd": 0}\n' + row + "\n")
                self.cli_refuses("ledger row unreadable")

    def test_neg_huge_number_in_any_field_refuses(self):
        for field in ("ts", "usd", "release", "ceiling"):
            with self.subTest(field=field):
                row = {"ts": 1, "usd": 0, field: 0}
                self.write(json.dumps(row).replace(f'"{field}": 0', f'"{field}": 1{"0" * 400}') + "\n")
                self.cli_refuses("ledger row invalid")

    def test_neg_hostile_numbers_and_json_refuse(self):
        def usd(v):
            self.write(json.dumps({"ts": 1, "usd": v}) + "\n")
            self.cli_refuses("ledger row")
        adversarial.each(self, [v for v in adversarial.HOSTILE_NUMBERS if not (type(v) is float and v == 0)], usd)  # -0.0 is 0 USD

        def line(text):
            self.write(text + "\n")
            self.cli_refuses("ledger row")
        adversarial.each(self, adversarial.HOSTILE_JSON, line)

    def test_neg_oversized_ledger_refuses_and_the_cap_itself_reads(self):
        data = b'{"ts": 1, "usd": 0.5}\r\n{"ts": 2, "usd": 0.25}\r'
        self.ledger.write_bytes(data)
        size = len(data)
        with mock.patch.object(api, "LEDGER_MAX_BYTES", size):
            self.assertEqual([r["usd"] for r in self.rows()], [0.5, 0.25])  # CRLF / CR lines as before
        with mock.patch.object(api, "LEDGER_MAX_BYTES", size - 1):
            self.cli_refuses(f"ledger over {size - 1} bytes")

    def test_neg_two_rows_whose_sum_overflows_refuse(self):
        # APICREDITFIX5 F2: each 10**308 is finite, their sum is not
        self.write('{"ts": 1, "usd": 1' + "0" * 308 + '}\n{"ts": 2, "usd": 1' + "0" * 308 + "}\n")
        self.cli_refuses("ledger row invalid")
        for field in ("usd", "release", "ceiling"):
            with self.subTest(field=field):
                self.write(json.dumps({"ts": 1, "usd": 0, field: api.LEDGER_MAX_USD * 1.0000001}) + "\n")
                self.cli_refuses("ledger row invalid")
        self.write(json.dumps({"ts": 1, "usd": api.LEDGER_MAX_USD}) + "\n")
        self.assertEqual(self.rows()[0]["usd"], api.LEDGER_MAX_USD)  # the bound itself reads

    def test_neg_ledger_at_the_cap_refuses_a_booking_it_could_not_settle(self):
        # APICREDITFIX5 F4: a booking that reads fine but whose settle row would pass the cap
        self.write('{"ts": 1, "usd": 0}\n')
        with mock.patch.object(api, "LEDGER_MAX_BYTES", self.ledger.stat().st_size):
            self.assertEqual(len(self.rows()), 1)
            for what, fn in self.bookings().items():
                with self.subTest(booking=what):
                    self.refused(fn, "no room to settle")
            self.assertEqual(self.ledger.stat().st_size, api.LEDGER_MAX_BYTES)  # nothing reserved

    def test_neg_cap_fits_the_reserve_but_not_its_settle_row(self):
        # APICREDITFIX6 F4: room for the reserve row alone is not room to book
        base = '{"ts": 1, "usd": 0}\n'
        for what, fn in self.bookings().items():
            with self.subTest(booking=what):
                self.write(base)
                size = self.ledger.stat().st_size
                with contextlib.suppress(api.ApiError):
                    fn()
                reserve = len(self.ledger.read_bytes()[size:].splitlines(keepends=True)[0])
                self.write(base)
                self.sent = []
                with mock.patch.object(api, "LEDGER_MAX_BYTES", size + reserve + 1):
                    self.refused(fn, "no room to settle")
                self.assertEqual(self.ledger.stat().st_size, size)  # nothing written

    def test_neg_room_keeps_space_for_pending_batch_finals(self):
        # APICREDITFIX6 F3: a submitted, unsettled batch still owes its final row
        big = {"ts": 1, "usd": 0.0, "purpose": "night", "batch": "b1", "server": "msgbatch_x",
               "status": "batch submitted", "models": {f"c{i}": HAIKU for i in range(2000)}}
        for pending in (False, True):
            final = {"ts": 1, "usd": 0.0, "release": 0.0, "purpose": "night", "batch": "b2" if pending else "b1",
                     "status": "batch ended", "final": True}  # same size either way
            text = json.dumps(big) + "\n" + json.dumps(final) + "\n"
            for what, fn in self.bookings().items():
                with self.subTest(pending=pending, booking=what):
                    self.write(text)
                    self.sent = []
                    size = self.ledger.stat().st_size
                    with mock.patch.object(api, "LEDGER_MAX_BYTES", size + 20000):  # the booking alone fits
                        if pending:
                            self.refused(fn, "no room to settle")
                            self.assertEqual(self.ledger.stat().st_size, size)
                        else:
                            with contextlib.suppress(api.ApiError):
                                fn()
                            self.assertGreater(self.ledger.stat().st_size, size)

    def test_neg_call_token_counts_out_of_bound_keep_the_reserve(self):
        # APICREDITFIX6 F2: call() bounds counts like send and batch; the reserve stays booked
        for bad in (True, -1, 10**12 + 1, 10**15, 10**400, 1.5, None):
            for field in ("input_tokens", "output_tokens"):
                with self.subTest(bad=str(bad)[:16], field=field):
                    self.write("")
                    usage = {"input_tokens": 10, "output_tokens": 5, field: bad}
                    self.reply = (200, json.dumps({"content": [], "usage": usage}).encode())
                    with self.assertRaises(api.ApiError):
                        self.call()
                    sent, settle = self.rows()
                    self.assertGreater(sent["usd"], 0)
                    self.assertEqual((settle["usd"], settle["release"], settle["in"]), (0.0, 0.0, 0))
        self.write("")
        self.reply = (200, json.dumps({"content": [], "usage": {"input_tokens": 10**12, "output_tokens": 0}}).encode())
        self.assertEqual(self.call(), "")  # the bound itself prices
        self.assertEqual(self.rows()[-1]["in"], 10**12)
        self.write("")
        self.reply = (200, b"[" * 100000)  # nested past the recursion limit: unpriced, reserve kept
        with self.assertRaises(api.ApiError):
            self.call()
        sent, settle = self.rows()
        self.assertEqual((sent["status"], settle["status"], settle["usd"], settle["release"]), ("sent", 200, 0.0, 0.0))

    def test_neg_append_never_passes_the_cap(self):
        # APICREDITFIX7 F5: every writer goes through _append, which refuses past the reader's cap
        self.write('{"ts": 1, "usd": 0}\n')
        size = self.ledger.stat().st_size
        with mock.patch.object(api, "LEDGER_MAX_BYTES", size + 5):
            with self.assertRaises(api.ApiRefused):
                api._append(self.ledger, {"ts": 2, "usd": 0.0})
        self.assertEqual(self.ledger.stat().st_size, size)

    def test_neg_batch_final_never_passes_the_cap(self):
        # APICREDITFIX7 F5: a batch opened before the upgrade owes a final the room check never saw
        self.write("")
        self.reply = (200, json.dumps({"id": "msgbatch_01"}).encode())
        ref = self.submit()
        size = self.ledger.stat().st_size
        with mock.patch.object(api, "LEDGER_MAX_BYTES", size + 5):
            with contextlib.suppress(api.ApiRefused, api.ApiError):
                api.collect(ref, root=self.root, clock=ticks(NOW + api.BATCH_EXPIRE_S + 1),
                            reader=self.reader, get=self.get)
        self.assertEqual(self.ledger.stat().st_size, size)
        self.assertTrue(self.rows())

    def test_neg_overflow_row_is_bounded_and_capped(self):
        # APICREDITFIX7 F5: api_lane_cost.write books at most the reader's bound and honours the cap
        tokens = {"in": 0, "out": 0, "cache_read": 0, "cache_write": 0}
        for i, bad in enumerate((1e12, float("inf"), float("nan"))):
            with self.subTest(bad=bad):
                self.assertTrue(lc.write(self.ledger, "s", lc.Cost(bad, tokens, HAIKU, 1.0, 0.0, None, f"s{i}", ())))
                self.assertEqual(self.rows()[-1]["usd"], api.LEDGER_MAX_USD)
        size = self.ledger.stat().st_size
        with mock.patch.object(lc.ca, "LEDGER_MAX_BYTES", size + 5):
            with self.assertRaises(lc.ca.ApiRefused):
                lc.write(self.ledger, "s", lc.Cost(1.0, tokens, HAIKU, 1.0, 1.0, None, "s9", ()))
        self.assertEqual(self.ledger.stat().st_size, size)

    def test_neg_room_too_deep_to_size_refuses(self):
        # APICREDITFIX7 F6: a pending row that cannot be re-serialized refuses, never a RecursionError
        dumps = json.dumps

        def deep(o, *a, **k):
            if isinstance(o, dict) and o.get("server") == "msgbatch_x":
                raise RecursionError("maximum recursion depth exceeded")
            return dumps(o, *a, **k)
        text = json.dumps({"ts": 1, "usd": 0.0, "purpose": "night", "batch": "b1", "server": "msgbatch_x",
                           "status": "batch submitted"}) + "\n"
        for what, fn in self.bookings().items():
            with self.subTest(booking=what):
                self.write(text)
                self.sent = []
                size = self.ledger.stat().st_size
                with mock.patch.object(api.json, "dumps", deep):
                    self.refused(fn, "too deep")
                self.assertEqual(self.ledger.stat().st_size, size)


class StaticTest(unittest.TestCase):
    def test_no_new_host_or_credential_site(self):
        src = (_SCRIPTS / "conveyor_api.py").read_text(encoding="utf-8")
        for url in re.findall(r"https?://[^\s\"']+", src):
            self.assertTrue(url.startswith("https://api.anthropic.com/"), url)
        self.assertEqual(src.count("def read_credential"), 1)
        self.assertEqual(src.count("read_credential)()"), 2)
        for f in (api._credits, api._lefts, api.credit_left, api._day, api._check_credits, api.daily_target):
            body = inspect.getsource(f)
            for word in ("read_credential", "reader", "_key(", "post", "https"):
                self.assertNotIn(word, body, f.__name__)


    def test_clrev_f1_no_lambda_bound_to_a_name(self):
        """CLREV-APICREDITFIX6 F1 (E731): _room's size was a lambda bound to a name; no owned script binds one."""
        for name in ("conveyor_api.py", "api_lane_cost.py"):
            self.assertEqual(_bound_lambdas((_SCRIPTS / name).read_text(encoding="utf-8")), [], name)

    def test_neg_clrev_f1_every_binding_form_is_caught(self):
        bad = {"plain": "f = lambda r: r", "annotated": "f: object = lambda r: r", "chained": "a = b = lambda: 0",
               "parenthesised": "f = (lambda: 0)", "walrus": "(f := lambda: 0)", "attribute": "o.f = lambda: 0",
               "nested": "def g():\n    def h():\n        size = lambda r: 1\n", "in class": "class C:\n    f = lambda s: 0\n"}
        for case, src in bad.items():
            with self.subTest(case):
                self.assertEqual(len(_bound_lambdas(src)), 1, case)
        self.assertEqual(_bound_lambdas("sorted(x, key=lambda k: k)\ndef s(r):\n    return 1\n"), [])


def _bound_lambdas(src):
    return [n.lineno for n in ast.walk(ast.parse(src))
            if isinstance(n, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) and isinstance(n.value, ast.Lambda)]


if __name__ == "__main__":
    unittest.main()
