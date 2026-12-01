"""N6-05 usage reader: fixtures are inline, no file, network, wall clock or data/jarvis.db."""

from __future__ import annotations

import ast
import inspect
import json
import math
import re
import textwrap
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from jarvis import n6_usage as u
from jarvis.work_controls import quota_verdict
from tests import adversarial

WS = "2026-11-05T22:00:00+03:00"  # window 2026-11-05T19:00Z .. 2026-11-12T19:00Z
NOW = datetime(2026, 11, 7, 12, 0, tzinfo=timezone.utc).timestamp()


def iso(offset_s: float) -> str:
    return datetime.fromtimestamp(NOW + offset_s, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def ledger_row(pct: object, end: object, key: str = "end") -> str:
    return json.dumps({"slice": "X", "end": end, "seven_day": {key: pct}})


class UsageReaderTests(unittest.TestCase):
    # ---- negatives first
    def test_malformed_input_is_unknown_never_zero(self) -> None:
        for text in ("", "not json", "[]", "{", "null", '{"seven_pct": "12"}', '{"usage_pct": true}'):
            self.assertIsNone(u.parse_ledger(text, now=NOW), text)
            self.assertIsNone(u.parse_live(text, family="a", now=NOW), text)
            self.assertIsNone(u.parse_status(text, now=NOW), text)
        for bad in (None, True, "40", -1, 101, float("nan"), float("inf"), [40]):
            self.assertIsNone(u.parse_live(json.dumps({"seven_pct": bad, "updated_at": iso(-60)}),
                                           family="a", now=NOW), bad)
            self.assertIsNone(u.parse_ledger(ledger_row(bad, iso(-60), "end"), now=NOW), bad)
        self.assertIsNone(u.parse_live(json.dumps({"seven_pct": 5, "updated_at": "garbage"}), family="a", now=NOW))
        # unknown stays unknown all the way into the quota function: it pauses
        self.assertIsNone(u.resolve([None, None], now=NOW, window_start=WS).pct)
        self.assertIsNone(u.resolve([], now=NOW, window_start=WS).pct)

    def test_stale_or_future_reading_is_unknown(self) -> None:
        old = iso(-u.USAGE_FRESH_S - 1)
        self.assertIsNone(u.parse_ledger(ledger_row(10, old), now=NOW))
        self.assertIsNone(u.parse_live(json.dumps({"seven_pct": 10, "updated_at": old}), family="a", now=NOW))
        self.assertIsNone(u.parse_status(json.dumps({"usage_pct": 10, "updated_at": iso(-u.STATUS_FRESH_S - 1)}), now=NOW))
        self.assertIsNone(u.parse_live(json.dumps({"seven_pct": 10, "updated_at": iso(+3600)}), family="a", now=NOW))
        # a stale newest ledger row is not replaced by an older row
        self.assertIsNone(u.parse_ledger(ledger_row(10, iso(-86400 * 8)) + "\n" + ledger_row(5, iso(-86400 * 9)), now=NOW))

    def test_reading_from_before_the_window_is_not_current(self) -> None:
        before = u.Reading(80.0, NOW - 4 * 86400, "ledger")  # 2026-11-03, previous window
        self.assertIsNone(u.resolve([before], now=NOW, window_start=WS).pct)

    def test_unreadable_or_ended_window_is_unknown(self) -> None:
        r = u.Reading(10.0, NOW - 60, "ledger")
        for ws in (None, "", "garbage", 7):
            self.assertIsNone(u.resolve([r], now=NOW, window_start=ws).pct, ws)  # type: ignore[arg-type]
        self.assertIsNone(u.resolve([r], now=NOW + 6 * 86400, window_start=WS).pct)  # window over

    def test_reset_drop_inside_the_window_is_not_current(self) -> None:
        r = u.Reading(5.0, NOW - 60, "live:a")
        ok = (60.0, NOW - 3600, NOW - 3600, "live:a")
        self.assertIsNone(u.resolve([r], now=NOW, window_start=WS, last_ok=ok).pct)

    def test_unconfirmed_jump_up_is_held_back(self) -> None:
        r = u.Reading(90.0, NOW - 60, "live:a")
        ok = (10.0, NOW - 3600, NOW - 3600, "ledger")
        got = u.resolve([r], now=NOW, window_start=WS, last_ok=ok)
        self.assertEqual((got.pct, got.source), (10.0, "ledger"))
        # confirmed by another source, or by the same source a later poll
        other = u.Reading(88.0, NOW - 30, "live:b")
        self.assertEqual(u.resolve([r, other], now=NOW, window_start=WS, last_ok=ok).pct, 88.0)  # newest wins
        self.assertEqual(u.resolve([r], now=NOW, window_start=WS, last_ok=ok,
                                   spike=("live:a", r.ts - u.SPIKE_CONFIRM_S)).pct, 90.0)
        # a jump after the spike window is taken
        late = (10.0, NOW - 3600, NOW - u.SPIKE_WINDOW_S - 1, "ledger")
        self.assertEqual(u.resolve([r], now=NOW, window_start=WS, last_ok=late).pct, 90.0)

    def test_tests_never_open_the_live_db(self) -> None:
        import builtins
        real, seen = builtins.open, []

        def spy(file, *a, **k):  # type: ignore[no-untyped-def]
            seen.append(str(file))
            return real(file, *a, **k)

        builtins.open = spy  # type: ignore[assignment]
        try:
            u.resolve([u.parse_live(json.dumps({"seven_pct": 3, "updated_at": iso(-5)}), family="a", now=NOW)],
                      now=NOW, window_start=WS)
        finally:
            builtins.open = real
        self.assertFalse([p for p in seen if "jarvis.db" in p], seen)

    # ---- the three formats
    def test_ledger_row_parses_end_then_start_newest_wins(self) -> None:
        text = ledger_row(10, iso(-7200)) + "\ngarbage\n" + ledger_row(33.5, iso(-60)) + "\n"
        r = u.parse_ledger(text, now=NOW)
        assert r is not None
        self.assertEqual((r.pct, r.source, r.ts), (33.5, "ledger", NOW - 60))
        row = json.dumps({"end": iso(-60), "seven_day": {"start": 21, "end": None}})
        self.assertEqual(getattr(u.parse_ledger(row, now=NOW), "pct", None), 21.0)

    def test_live_lane_file_parses(self) -> None:
        r = u.parse_live(json.dumps({"seven_pct": 42, "updated_at": iso(-120), "other": 1}), family="claude", now=NOW)
        assert r is not None
        self.assertEqual((r.pct, r.source, r.ts), (42.0, "live:claude", NOW - 120))

    def test_status_json_parses_with_window(self) -> None:
        doc = {"usage_pct": 55, "updated_at": iso(-30), "pace": {"window_start": WS, "mode": "x"}}
        r = u.parse_status(json.dumps(doc), now=NOW)
        assert r is not None
        self.assertEqual((r.pct, r.source, r.window_start), (55.0, "status", WS))

    def test_resolve_feeds_the_quota_function(self) -> None:
        led = u.parse_ledger(ledger_row(30, iso(-3600)), now=NOW)
        live = u.parse_live(json.dumps({"seven_pct": 35, "updated_at": iso(-60)}), family="a", now=NOW)
        got = u.resolve([led, live], now=NOW, window_start=WS)
        self.assertEqual((got.pct, got.window_start, got.source), (35.0, WS, "live:a"))
        self.assertEqual(quota_verdict(now=NOW, usage_pct=got.pct, exhausted=False, keep_pct=20,
                                       keep_window=WS, window_start=WS), "continue")
        # nothing fresh: unknown pauses, never continues
        none = u.resolve([None], now=NOW, window_start=WS)
        self.assertEqual(quota_verdict(now=NOW, usage_pct=none.pct, exhausted=False, keep_pct=20,
                                       keep_window=WS, window_start=WS), "pause")


IST = timezone(timedelta(hours=3))


def at(y: int, mo: int, d: int, h: int, mi: int, s: int = 0) -> float:
    return datetime(y, mo, d, h, mi, s, tzinfo=IST).timestamp()


class NaiveLocalTimeTests(unittest.TestCase):
    """The conveyor writes iso() = host-local naive time (+03:00 here); never read it as UTC."""

    def status(self, stamp: str) -> str:
        return json.dumps({"usage_pct": 55, "updated_at": stamp})

    # ---- negatives first
    def test_naive_local_reading_four_hours_later_is_stale_unknown(self) -> None:
        text = self.status("2026-11-07T09:43:49")
        self.assertIsNone(u.parse_status(text, now=at(2026, 11, 7, 13, 44)))
        # read 3 h BEFORE it by the local clock: from the future, unknown (UTC misreading would pass)
        self.assertIsNone(u.parse_status(text, now=at(2026, 11, 7, 6, 44)))

    def test_injected_tz_moves_the_naive_reading(self) -> None:
        text = self.status("2026-11-07T09:43:49")
        utc = timezone.utc
        self.assertIsNone(u.parse_status(text, now=at(2026, 11, 7, 9, 44), tz=utc))  # 09:43 UTC = 12:43 local
        self.assertIsNotNone(u.parse_status(text, now=at(2026, 11, 7, 12, 44), tz=utc))

    def test_aware_offset_is_kept_not_replaced_by_host_tz(self) -> None:
        text = self.status("2026-11-07T09:43:49+00:00")  # 12:43 local
        self.assertIsNone(u.parse_status(text, now=at(2026, 11, 7, 9, 44)))
        self.assertIsNotNone(u.parse_status(text, now=at(2026, 11, 7, 12, 44)))

    # ---- positives
    def test_real_shaped_naive_status_is_fresh_at_09_44_local(self) -> None:
        r = u.parse_status(self.status("2026-11-07T09:43:49"), now=at(2026, 11, 7, 9, 44))
        assert r is not None
        self.assertEqual(r.ts, at(2026, 11, 7, 9, 43, 49))

    def test_naive_aware_offset_and_z_agree_on_one_instant(self) -> None:
        want = at(2026, 11, 7, 9, 43, 49)
        for stamp in ("2026-11-07T09:43:49", "2026-11-07T09:43:49+03:00", "2026-11-07T06:43:49Z",
                      "2026-11-07T06:43:49.107Z"):
            r = u.parse_live(json.dumps({"seven_pct": 3, "updated_at": stamp}), family="a",
                             now=want + 60)
            assert r is not None, stamp
            self.assertAlmostEqual(r.ts, want, delta=1, msg=stamp)
        row = json.dumps({"end": "2026-11-07T09:43:49", "seven_day": {"end": 9}})
        got = u.parse_ledger(row, now=want + 60)
        self.assertEqual(getattr(got, "ts", None), want)

    def test_midnight_and_thursday_2200_boundaries(self) -> None:
        # naive local just before / after local midnight, and across the Thursday 22:00 reset
        a = u.parse_status(self.status("2026-11-07T23:59:59"), now=at(2026, 11, 8, 0, 0, 5))
        b = u.parse_status(self.status("2026-11-08T00:00:01"), now=at(2026, 11, 8, 0, 0, 5))
        assert a is not None and b is not None
        self.assertEqual((a.ts, b.ts), (at(2026, 11, 7, 23, 59, 59), at(2026, 11, 8, 0, 0, 1)))
        ws = "2026-11-05T22:00:00+03:00"  # Thursday 22:00; the window ends Thursday 2026-11-12 22:00
        before = u.parse_status(json.dumps({"usage_pct": 40, "updated_at": "2026-11-12T21:59:30",
                                            "pace": {"window_start": ws}}), now=at(2026, 11, 12, 21, 59, 50))
        assert before is not None
        self.assertEqual(u.resolve([before], now=at(2026, 11, 12, 21, 59, 50)).pct, 40.0)
        # at 22:00 the old window is over: the same reading is unknown, not carried into the next
        self.assertIsNone(u.resolve([before], now=at(2026, 11, 12, 22, 0, 0)).pct)


MB = 1 << 20
ARABIC_40 = "٤٠"  # Arabic-Indic "40"


def live_text(pct: object) -> str:
    return json.dumps({"seven_pct": pct, "updated_at": iso(-60)})


def status_text(pct: object) -> str:
    return json.dumps({"usage_pct": pct, "updated_at": iso(-60)})


PARSERS = (  # (name, parse(text), a valid text for a pct)
    ("ledger", lambda t: u.parse_ledger(t, now=NOW), lambda p: ledger_row(p, iso(-60))),
    ("live", lambda t: u.parse_live(t, family="a", now=NOW), live_text),
    ("status", lambda t: u.parse_status(t, now=NOW), status_text),
)


class ParserNegativeTests(unittest.TestCase):
    """G04 negatives: every parser gives None (unknown) on hostile text and never raises."""

    def check_none(self, texts: list[str]) -> None:
        for name, parse, _ in PARSERS:
            for i, text in enumerate(texts):
                with self.subTest(parser=name, i=i, text=ascii(text[:60])):
                    self.assertIsNone(parse(text))

    def test_the_valid_baseline_parses(self) -> None:
        for name, parse, make in PARSERS:
            self.assertEqual(getattr(parse(make(40)), "pct", None), 40.0, name)

    def test_empty_and_truncated(self) -> None:
        for name, parse, make in PARSERS:
            good = make(40)
            for text in ("", " ", "\n", good[:-1], good[: len(good) // 2], good[:1]):
                with self.subTest(parser=name, text=ascii(text)):
                    self.assertIsNone(parse(text))

    def test_two_values_on_one_line(self) -> None:
        for name, parse, make in PARSERS:
            for text in (make(40) + make(41), make(40) + " " + make(41), make(40) + " 7", "40 41"):
                with self.subTest(parser=name, text=ascii(text)):
                    self.assertIsNone(parse(text))

    def test_one_megabyte_text(self) -> None:
        self.check_none(["9" * MB, "x" * MB, '{"seven_pct": ' + "1" * MB + "}",
                         "\n".join(["{"] * (MB // 2)), adversarial.deep_json(MB // 2)])

    def test_arabic_indic_digits(self) -> None:
        for name, parse, make in PARSERS:
            raw = make(40).replace("40", ARABIC_40, 1)  # a bare non-ASCII number is not JSON
            stamp = make(40).replace(iso(-60)[:4], "٢٠٢٦")  # non-ASCII year
            for text in (raw, make(ARABIC_40), stamp):
                with self.subTest(parser=name, text=ascii(text)):
                    self.assertNotEqual(text, make(40))
                    self.assertIsNone(parse(text))

    def test_huge_int_reaches_pct_and_is_unknown(self) -> None:
        for name, parse, make in PARSERS:
            for big in (10**400, -(10**400), 10**4000):
                with self.subTest(parser=name, digits=len(str(big))):
                    self.assertIsNone(parse(make(big)))  # a fresh, otherwise valid reading
        self.assertIsNone(u._pct(10**400))  # pyright: ignore[reportPrivateUsage]

    def test_hostile_numbers_and_json(self) -> None:
        numbers = [n for n in adversarial.HOSTILE_NUMBERS if not (isinstance(n, float) and n == 0)]
        for name, parse, make in PARSERS:
            adversarial.each(self, numbers, lambda n, p=parse, m=make, k=name: self.assertIsNone(p(m(n)), k))
        self.check_none(list(adversarial.HOSTILE_JSON))


WS0 = datetime.fromisoformat(WS).timestamp()
DAY = 86400


class ResetAgeGateTests(unittest.TestCase):
    """G04: a RESET_DROP fall is refused in a young window, a reset from RESET_MIN_AGE_S on."""

    def drop(self, age: float, before: float = 80.0, after: float = 20.0) -> float | None:
        now = WS0 + age
        ok = (before, now - 3600, now - 3600, "live:a")  # last_ok inside the window
        return u.resolve([u.Reading(after, now - 60, "live:a")], now=now, window_start=WS, last_ok=ok).pct

    # ---- negatives first
    def test_young_window_drop_is_refused_unknown(self) -> None:
        for age in (3 * DAY, 5.9 * DAY, u.RESET_MIN_AGE_S - 1):  # the row's day-3 example; day 5.9
            self.assertIsNone(self.drop(age), age)

    def test_drop_of_exactly_reset_drop_is_gated_and_one_less_is_a_reading(self) -> None:
        self.assertIsNone(self.drop(3 * DAY, 80, 80 - u.RESET_DROP))
        self.assertEqual(self.drop(3 * DAY, 80, 80 - u.RESET_DROP + 1), 80.0 - u.RESET_DROP + 1)

    # ---- positives
    def test_old_enough_window_drop_is_a_reset(self) -> None:
        for age in (u.RESET_MIN_AGE_S, u.RESET_MIN_AGE_S + 1, 6.5 * DAY):  # boundary is a reset
            self.assertEqual(self.drop(age), 20.0, age)
        now = WS0 + 6.5 * DAY
        got = u.resolve([u.Reading(20.0, now - 60, "live:a")], now=now, window_start=WS,
                        last_ok=(80.0, now - 3600, now - 3600, "live:a"))
        self.assertEqual((got.pct, got.window_start, got.source), (20.0, WS, "live:a"))

    def test_constants_match_the_row(self) -> None:
        self.assertEqual((u.RESET_DROP, u.RESET_MIN_AGE_S, u.SPIKE_CONFIRM_S, u.USAGE_FRESH_S),
                         (40, 6 * DAY, 1800, 7 * DAY))


CONVEYOR = Path(__file__).resolve().parents[1] / "scripts" / "conveyor.py"


class ConveyorParityTests(unittest.TestCase):
    """The mirrored thresholds equal scripts/conveyor.py's, read as text (never imported)."""

    def test_mirrored_constants_equal_the_conveyor(self) -> None:
        text = CONVEYOR.read_text(encoding="utf-8")
        pairs = {"RESET_DROP": u.RESET_DROP, "RESET_MIN_AGE_S": u.RESET_MIN_AGE_S,
                 "SPIKE_WINDOW_S": u.SPIKE_WINDOW_S, "SPIKE_CONFIRM_S": u.SPIKE_CONFIRM_S,
                 "USAGE_FRESH_S": u.USAGE_FRESH_S, "STATUS_STALE_S": u.STATUS_FRESH_S}
        for name, mine in pairs.items():
            found = re.findall(rf"^{name} = ([\d *]+?)\s*(?:#.*)?$", text, re.MULTILINE)
            self.assertEqual(len(found), 1, name)
            self.assertEqual(math.prod(int(p) for p in found[0].split("*")), mine, name)


class ParserPurityTests(unittest.TestCase):
    """parse_* and their helpers open nothing, start nothing and read no clock (static check)."""

    BANNED_NAMES = frozenset({"open", "time", "subprocess", "os", "sys", "socket", "urllib", "eval", "exec",
                              "input"})
    BANNED_ATTRS = frozenset({"now", "utcnow", "today", "time", "monotonic", "perf_counter", "getenv",
                              "environ", "read_text", "read_bytes", "open", "run", "Popen", "system"})

    def test_parsers_are_pure(self) -> None:
        for fn in (u.parse_ledger, u.parse_live, u.parse_status, u._obj, u._ts, u._pct,  # pyright: ignore[reportPrivateUsage]
                   u._fresh, u._dict):  # pyright: ignore[reportPrivateUsage]
            tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
            names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
            attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
            self.assertFalse(names & self.BANNED_NAMES, fn.__name__)
            self.assertFalse(attrs & self.BANNED_ATTRS, fn.__name__)

    def test_module_imports_no_io(self) -> None:
        tree = ast.parse(Path(u.__file__).read_text(encoding="utf-8"))
        mods = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        mods |= {(n.module or "").split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        self.assertFalse(mods & {"os", "time", "subprocess", "socket", "urllib", "pathlib", "io"}, mods)


if __name__ == "__main__":
    unittest.main()
