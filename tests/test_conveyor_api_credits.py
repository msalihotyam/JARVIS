"""APICREDIT2: the broker budgets against the two promotional credits in api_credits.json (hard
stop at what is left, a daily target that drains each credit before it expires, a stop at 2x it).
Fake transports + a fake credential reader, temp roots, an injected clock; no network, no real
ledger, never data/jarvis.db."""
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

_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
_SPEC = importlib.util.spec_from_file_location("conveyor_api_credits_under_test", _SCRIPTS / "conveyor_api.py")
api = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(api)
_LC_SPEC = importlib.util.spec_from_file_location("api_lane_cost_credits_under_test", _SCRIPTS / "api_lane_cost.py")
lc = importlib.util.module_from_spec(_LC_SPEC)
_LC_SPEC.loader.exec_module(lc)

KEY = "sk-ant-api03-TESTONLY_secret-0123456789"
HAIKU, SONNET, OPUS, FABLE = "claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5", "claude-fable-5-2"
MSG = [{"role": "user", "content": "hi"}]
AT = "2026-12-01T00:00:00Z"
TOTAL = 230.14


def d(day, hour=12):
    return datetime(2026, 12, day, hour, tzinfo=timezone.utc).timestamp()


NOW = d(3)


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
                    mock.patch.object(api, "cut_set", lambda: False)):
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


if __name__ == "__main__":
    unittest.main()
