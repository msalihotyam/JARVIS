"""E3PLAN1: the pure attention ladder. Every time is a fixed integer; no clock, no I/O."""
import ast
import copy
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from jarvis import attn_focus, attn_ledger
from jarvis import attn_plan as ap
from jarvis.attn_plan import Alert, Plan, Refusal, Refused, Step
from jarvis.work_controls import ISTANBUL
from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, HOSTILE_TEXT, each

MIDNIGHT = 20000 * 86400 - 3 * 3600  # 00:00 in Istanbul
MIN = 60


def at(hour, minute=0):
    return MIDNIGHT + hour * 3600 + minute * MIN


NOON = at(12)


def run(alerts, focus="active", now=NOON, told=0):
    got = ap.plan(alerts, focus, now, told)
    if type(got) is not Plan:
        raise AssertionError(f"no plan: {got!r:.80}")
    return got


def channels(got, alert_id="a1"):
    return [s.channel for s in got.steps if s.alert_id == alert_id]


def climbed(raised, alert_id="a1"):
    """An urgent alert whose first steps are done; the Telegram repeat is what is left."""
    return Alert(alert_id, "A", raised, sent={"ring": raised, "toast": raised, "telegram": raised})


class TestNeverDoes(unittest.TestCase):
    def test_neg_seen_alert_gets_no_more_steps(self):
        for tier in ap.TIERS:
            for focus in ap.FOCUS:
                for now in (NOON, NOON + 11 * MIN, at(26), at(33)):
                    with self.subTest(tier=tier, focus=focus, now=now):
                        got = run([Alert("a1", tier, NOON, seen=True)], focus, now)
                        self.assertEqual(got, Plan("shadow", (), None, ()))

    def test_neg_b_never_makes_a_sound(self):
        for focus in ap.FOCUS:
            for now in range(NOON, NOON + 86400, 7 * MIN):
                for sent in ({}, {"ring": NOON}, {"telegram": NOON}):
                    for step in run([Alert("a1", "B", NOON, sent=sent)], focus, now).steps:
                        self.assertIn(step.channel, ("ring", "toast", "telegram"))
                        self.assertFalse(step.sound)

    def test_neg_meeting_gives_no_sound(self):
        rows = [Alert("a1", "A", NOON), climbed(NOON, "a2"), Alert("b1", "B", NOON), Alert("c1", "C", NOON)]
        for now in range(NOON, NOON + 86400, 7 * MIN):
            for step in run(rows, "meeting", now).steps:
                self.assertFalse(step.sound)
                self.assertIn(step.channel, ap.CHANNELS)
        # the urgent one is still shown, and still goes to a silent Telegram at once
        self.assertEqual(channels(run(rows[:1], "meeting", NOON)), ["ring", "toast", "telegram"])

    def test_neg_night_holds_b(self):
        for focus in ap.FOCUS:
            for now in (at(2), at(5), at(8), at(10) - 1):
                with self.subTest(focus=focus, now=now):
                    got = run([Alert("a1", "B", at(1))], focus, now)
                    self.assertEqual((got.steps, got.wake_at), ((), at(10)))
        for now in (at(2) - 1, at(10)):
            self.assertEqual(channels(run([Alert("a1", "B", at(1))], "active", now)),
                             ["ring", "toast", "telegram"])

    def test_neg_b_over_daily_cap_goes_to_summary(self):
        row = [Alert("a1", "B", NOON)]
        for focus in ("active", "away"):
            for told in (ap.B_PER_DAY, ap.B_PER_DAY + 3):
                got = run(row, focus, told=told)
                self.assertEqual((channels(got), got.wake_at), (["summary"], None))
        self.assertEqual(channels(run(row, told=ap.B_PER_DAY - 1)), ["ring", "toast", "telegram"])

    def test_neg_cap_counts_the_alerts_of_the_same_plan(self):
        rows = [Alert(f"b{i}", "B", NOON - 10 + i) for i in range(6)]
        got = run(rows, "away", told=1)
        self.assertEqual([s.channel for s in got.steps], ["telegram"] * 3 + ["summary"] * 3)
        # a B that is not told uses up nothing
        rows = [Alert("b0", "B", NOON - 9, sent={"ring": NOON - 9}), Alert("a1", "B", NOON)]
        self.assertEqual(channels(run(rows, told=ap.B_PER_DAY - 1)), ["ring", "toast", "telegram"])

    def test_neg_unknown_focus_holds_b_and_repeats_a(self):
        for focus in ("unknown", "ACTIVE", "", *HOSTILE_TEXT):
            with self.subTest(focus=repr(focus)[:80]):
                got = run([climbed(NOON), Alert("b1", "B", NOON), Alert("c1", "C", NOON)],
                          focus, NOON + 30 * MIN)
                self.assertEqual(got.steps, (Step("a1", "telegram", True), Step("c1", "summary", False)))
                self.assertEqual(got.wake_at, NOON + 30 * MIN + ap.RECHECK_S)
        got = run([Alert("a1", "A", NOON)], "unknown", NOON + 30 * MIN)
        self.assertEqual(got.steps, (Step("a1", "ring", False), Step("a1", "toast", False),
                                     Step("a1", "telegram", True)))

    def test_neg_focus_that_is_not_a_word_is_refused(self):
        class Yes:
            __hash__ = object.__hash__

            def __eq__(self, other):
                return True
        for focus in (None, 1, True, b"active", ["active"], attn_focus.Focus("active", "x"), Yes()):
            with self.subTest(focus=type(focus).__name__):
                got = ap.plan([Alert("a1", "A", NOON)], focus, NOON, 0)
                self.assertEqual(got, ap.Refusal("bad_focus"))

    def test_neg_talking_gives_a_silent_toast(self):
        got = run([Alert("a1", "A", NOON), Alert("b1", "B", NOON)], "talking", NOON + 30 * MIN)
        self.assertEqual(got.steps, (Step("a1", "ring", False), Step("a1", "toast", False),
                                     Step("a1", "telegram", True)))
        self.assertEqual(got.wake_at, NOON + 31 * MIN)

    def test_neg_night_repeats_a_on_the_phone_only(self):
        for focus in ap.FOCUS:
            for now in (at(2) - 1, at(2), at(8), at(10) - 1, at(10)):
                got = run([climbed(at(1))], focus, now)
                self.assertEqual(got.steps, (Step("a1", "telegram", focus != "meeting"),))
                self.assertEqual(got.wake_at, now + 5 * MIN)
        got = run([Alert("a1", "A", at(3))], "active", at(3, 5))
        self.assertEqual(got.steps, (Step("a1", "ring", False), Step("a1", "toast", False),
                                     Step("a1", "telegram", True)))

    def test_neg_b_told_on_any_channel_is_never_told_again(self):
        for channel in ap.CHANNELS:
            for focus in ap.FOCUS:
                got = run([Alert("a1", "B", NOON, sent={channel: NOON})], focus, NOON + 3600)
                self.assertEqual((got.steps, got.wake_at), ((), None))

    def test_played_ring_is_not_repeated(self):
        """A ring that stands in the ledger was played: whatever else is missing, it does not ring again."""
        every = ("ring", "toast", "telegram")
        for tier, route in (("A", ()), ("B", every), ("C", ())):
            for focus in ap.FOCUS:
                for now in (NOON, NOON + 5 * MIN, at(26), at(36)):
                    with self.subTest(tier=tier, focus=focus, now=now):
                        got = run([Alert("a1", tier, NOON, sent={"ring": NOON}, route=route)], focus, now)
                        self.assertNotIn("ring", channels(got))
        got = run([Alert("a1", "B", NOON, sent={"ring": NOON}, route=every)])
        self.assertEqual(channels(got), ["toast", "telegram"])


class TestLadder(unittest.TestCase):
    def test_urgent_repeats_every_five_minutes_until_seen(self):
        """A caller that does each step and sleeps until wake_at, for 26 minutes."""
        sent, log, now = {}, [], NOON
        while now < NOON + 26 * MIN:
            got = run([Alert("a1", "A", NOON, sent=dict(sent))], "active", now)
            for step in got.steps:
                log.append((step.channel, (now - NOON) // MIN, step.sound))
                sent[step.channel] = now
            self.assertGreater(got.wake_at, now)
            now = got.wake_at
        self.assertEqual(log, [("ring", 0, False), ("toast", 0, True), ("telegram", 0, True),
                               ("telegram", 5, True), ("telegram", 10, True), ("telegram", 15, True),
                               ("telegram", 20, True), ("telegram", 25, True)])
        self.assertEqual(run([Alert("a1", "A", NOON, True, sent)], "active", now).steps, ())

    def test_telegram_repeat_is_not_early_and_does_not_stop_for_the_night(self):
        row = climbed(NOON)
        row.sent["telegram"] = NOON + 10 * MIN
        got = run([row], "active", NOON + 15 * MIN - 1)
        self.assertEqual((got.steps, got.wake_at), ((), NOON + 15 * MIN))
        self.assertEqual(channels(run([row], "active", NOON + 15 * MIN)), ["telegram"])
        got = run([climbed(at(1))], "active", at(1, 57))
        self.assertEqual((channels(got), got.wake_at), (["telegram"], at(2, 2)))

    def test_away_goes_to_telegram_only(self):
        got = run([Alert("a1", "A", NOON)], "away")
        self.assertEqual(got.steps, (Step("a1", "telegram", True),))
        self.assertEqual(got.wake_at, NOON + ap.RECHECK_S)  # ring and toast wait for his return
        got = run([Alert("a1", "B", NOON)], "away")
        self.assertEqual((got.steps, got.wake_at), ((Step("a1", "telegram", False),), None))
        back = run([Alert("a1", "A", NOON, sent={"telegram": NOON})], "active", NOON + MIN)
        self.assertEqual(channels(back), ["ring", "toast"])

    def test_urgent_goes_to_telegram_at_once_also_at_the_pc(self):
        got = run([Alert("a1", "A", NOON)])
        self.assertEqual(got.steps, (Step("a1", "ring", False), Step("a1", "toast", True),
                                     Step("a1", "telegram", True)))
        self.assertEqual(got.wake_at, NOON + 5 * MIN)
        for focus in ap.FOCUS:
            for now in (NOON, at(3), at(9, 59)):
                self.assertIn("telegram", channels(run([Alert("a1", "A", now)], focus, now)))

    def test_b_and_c_wait_for_a_natural_pause(self):
        for focus in ("talking", "meeting", "unknown"):
            got = run([Alert("a1", "B", NOON)], focus)
            self.assertEqual((got.steps, got.wake_at), ((), NOON + ap.RECHECK_S))
        for focus in ("talking", "meeting", "unknown", "away"):
            got = run([Alert("a1", "C", NOON)], focus)
            self.assertEqual((channels(got), got.wake_at), (["summary"], NOON + ap.RECHECK_S))

    def test_c_is_one_ring_and_one_summary_line(self):
        got = run([Alert("a1", "C", NOON)])
        self.assertEqual(got.steps, (Step("a1", "ring", False), Step("a1", "summary", False)))
        self.assertIsNone(got.wake_at)
        self.assertEqual(channels(run([Alert("a1", "C", NOON, sent={"ring": NOON})])), ["summary"])
        self.assertEqual(channels(run([Alert("a1", "C", NOON, sent={"summary": NOON})])), ["ring"])
        both = run([Alert("a1", "C", NOON, sent={"ring": NOON, "summary": NOON})], "away")
        self.assertEqual((both.steps, both.wake_at), ((), None))
        night = run([Alert("a1", "C", at(3))], "active", at(3))
        self.assertEqual((channels(night), night.wake_at), (["summary"], at(10)))

    def test_urgent_first_then_oldest_whatever_the_input_order(self):
        rows = [Alert("c1", "C", NOON - 9), Alert("b2", "B", NOON - 1), Alert("b1", "B", NOON - 1),
                Alert("b9", "B", NOON - 5), Alert("a1", "A", NOON)]
        want = run(rows)
        self.assertEqual(list(dict.fromkeys(s.alert_id for s in want.steps)), ["a1", "b9", "b1", "b2", "c1"])
        self.assertEqual(run(tuple(reversed(rows))), want)

    def test_nothing_open_means_no_wake(self):
        self.assertEqual(run([]), Plan("shadow", (), None, ()))


class TestDecided(unittest.TestCase):
    """E3NIGHT1: what Salih decided on 23 Dec 2026."""

    def test_neg_seen_urgent_is_not_repeated(self):
        for focus in ap.FOCUS:
            for now in (NOON + 5 * MIN, at(26), at(33)):
                row = climbed(NOON)
                self.assertIn("telegram", channels(run([row], focus, now)))
                got = run([Alert("a1", "A", NOON, True, row.sent)], focus, now)
                self.assertEqual((got.steps, got.wake_at), ((), None))

    def test_neg_voice_is_no_channel(self):
        self.assertEqual(ap.CHANNELS, ("ring", "toast", "telegram", "summary"))
        got = run([Alert("a1", "A", NOON, sent={"ring": NOON, "voice": NOON})])
        self.assertEqual((got.steps, got.refused), ((), (Refused(0, "bad_sent"),)))

    def test_b_goes_to_telegram_once(self):
        got = run([Alert("a1", "B", NOON)])
        self.assertEqual(got.steps, (Step("a1", "ring", False), Step("a1", "toast", False),
                                     Step("a1", "telegram", False)))
        self.assertIsNone(got.wake_at)
        for focus in ap.FOCUS:
            again = run([Alert("a1", "B", NOON, sent={"telegram": NOON})], focus, NOON + 5 * MIN)
            self.assertEqual((again.steps, again.wake_at), ((), None))

    def test_neg_b_that_began_gives_its_missing_steps_outside_the_cap(self):
        old = Alert("old", "B", NOON - 9, sent={"telegram": NOON - 9}, route=("ring", "toast", "telegram"))
        rows = [old, *(Alert(f"b{i}", "B", NOON) for i in range(ap.B_PER_DAY))]
        got = run(rows)
        self.assertEqual(channels(got, "old"), ["ring", "toast"])
        for i in range(ap.B_PER_DAY):
            self.assertEqual(channels(got, f"b{i}"), ["ring", "toast", "telegram"])
        self.assertEqual(channels(ap.plan([old], "active", NOON, ap.B_PER_DAY), "old"), ["ring", "toast"])
        away = ap.plan([old], "away", NOON, 0)
        self.assertEqual((away.steps, away.wake_at), ((), NOON + ap.RECHECK_S))
        held = ap.plan([old], "meeting", NOON, 0)
        self.assertEqual((held.steps, held.wake_at), ((), NOON + ap.RECHECK_S))
        whole = Alert("old", "B", NOON - 9, sent={"telegram": NOON - 9}, route=("telegram",))
        self.assertEqual((run([whole]).steps, run([whole]).wake_at), ((), None))

    def test_recorded_unplayed_ring_resumed(self):
        """The ring was written down and did not sound: its claim is given back, and the next plan has it again."""
        def rows():
            return [Alert(a.key, a.tier, a.raised_at, sent={step: when for (step, _), when in a.steps.items()},
                          route=a.route) for a in attn_ledger.load(path).values()]
        for tier in "ABC":
            with self.subTest(tier=tier), tempfile.TemporaryDirectory() as tmp:
                path = Path(os.path.realpath(tmp)) / "alerts.jsonl"
                self.assertIs(attn_ledger.raise_alert(path, "a1", tier, NOON), True)
                steps = channels(run(rows()))
                self.assertEqual(steps[0], "ring")
                if tier == "B":
                    self.assertIs(attn_ledger.plan_route(path, "a1", tuple(steps), NOON), True)
                for step in steps:
                    self.assertIs(attn_ledger.claim_step(path, "a1", step, 1, NOON), True)
                self.assertEqual(run(rows()).steps, ())
                self.assertIs(attn_ledger.release_step(path, "a1", "ring", 1, NOON, NOON + 1), True)
                self.assertEqual(channels(run(rows(), now=NOON + MIN)), ["ring"])

    def test_neg_b_with_a_written_route_only_competes_for_a_place(self):
        def old(raised, route=("telegram",)):
            return Alert("old", "B", raised, route=route, begun=False)
        new = [Alert(f"b{i}", "B", NOON - 5) for i in range(ap.B_PER_DAY)]
        first, last = run([*new, old(NOON - 9)]), run([*new, old(NOON - 1)])
        self.assertEqual((channels(first, "old"), channels(first, "b3")), (["telegram"], ["summary"]))
        self.assertEqual((channels(last, "old"), channels(last, "b3")), (["summary"], ["ring", "toast", "telegram"]))
        self.assertEqual(channels(ap.plan([old(NOON)], "active", NOON, ap.B_PER_DAY), "old"), ["summary"])
        line = run([*new, old(NOON - 9, ("summary",))])
        self.assertEqual((channels(line, "old"), channels(line, "b3")), (["summary"], ["ring", "toast", "telegram"]))
        away = run([old(NOON, ("ring", "toast", "telegram"))], "away")
        self.assertEqual((channels(away, "old"), away.wake_at), (["telegram"], NOON + ap.RECHECK_S))
        held = ap.plan([old(NOON)], "meeting", NOON, ap.B_PER_DAY)
        self.assertEqual((held.steps, held.wake_at), ((), NOON + ap.RECHECK_S))

    def test_b_waits_until_ten(self):
        row = [Alert("a1", "B", at(3))]
        for focus, want in (("active", ["ring", "toast", "telegram"]), ("away", ["telegram"])):
            held = run(row, focus, at(9, 59))
            self.assertEqual((held.steps, held.wake_at), ((), at(10)))
            self.assertEqual(channels(run(row, focus, at(10))), want)

    def test_neg_toast_makes_no_sound_at_nine_fifty_nine(self):
        for now, heard in ((at(9, 59), False), (at(10), True)):
            got = run([Alert("a1", "A", now)], "active", now)
            self.assertEqual(got.steps, (Step("a1", "ring", False), Step("a1", "toast", heard),
                                         Step("a1", "telegram", True)))


class TestRefusals(unittest.TestCase):
    def refused(self, got, reason):
        self.assertIs(type(got), Refusal)
        self.assertEqual(got.reason, reason)
        self.assertTrue(got.message.isascii())
        self.assertEqual(got.message, ap.REASONS[reason])

    def row(self, raw, reason, now=NOON):
        """A bad row is listed; the urgent alert next to it is still planned."""
        got = run([raw, Alert("ok", "A", NOON)], now=now)
        self.assertEqual(got.refused, (Refused(0, reason),))
        self.assertEqual(channels(got, "ok"), ["ring", "toast", "telegram"])
        self.assertEqual({s.alert_id for s in got.steps}, {"ok"})
        self.assertEqual(got.wake_at, now + ap.RECHECK_S)

    def test_neg_only_shadow_mode(self):
        for mode in ("on", "LIVE", "live ", "SHADOW", "shadow ", "", None, True, ["shadow"]):
            self.refused(ap.plan([], "active", NOON, 0, mode), "bad_mode")
        self.assertEqual(ap.MODES, ("shadow", "live"))
        self.assertEqual(ap.plan([], "active", NOON, 0), ap.plan([], "active", NOON, 0, "shadow"))

    def test_neg_bad_now(self):
        for now in (-1, ap.MAX_TIME + 1, True, 1.0, "1", None, float("nan")):
            self.refused(ap.plan([], "active", now, 0), "bad_time")
        self.assertIs(type(ap.plan([], "active", 0, 0)), Plan)
        self.assertIs(type(ap.plan([], "active", ap.MAX_TIME, 0)), Plan)

    def test_neg_bad_told_count(self):
        for told in (-1, True, 1.0, "1", None):
            self.refused(ap.plan([], "active", NOON, told), "bad_count")

    def test_neg_bad_alerts_container(self):
        for alerts in (None, "ab", {}, {"a": 1}, {1}, iter([]), 3):
            self.refused(ap.plan(alerts, "active", NOON, 0), "bad_alerts")

    def test_neg_too_many_alerts(self):
        rows = [Alert(f"a{i}", "A", NOON) for i in range(ap.MAX_ALERTS + 1)]
        self.refused(ap.plan(rows, "active", NOON, 0), "too_many")
        self.assertEqual(len(run(rows[:-1]).steps), 3 * ap.MAX_ALERTS)

    def test_neg_row_that_is_not_an_alert(self):
        class Sub(Alert):
            pass
        for raw in (None, {"id": "x"}, "x", ("x", "A", NOON), Sub("x", "A", NOON)):
            self.row(raw, "bad_alert")

    def test_neg_bad_id(self):
        for aid in ("", "a b", "a\n", "x" * 129, "ş", 1, None, *HOSTILE_TEXT):
            self.row(Alert(aid, "A", NOON), "bad_id")
        self.assertEqual(run([Alert("x" * 128, "A", NOON)]).refused, ())

    def test_neg_bad_tier(self):
        for tier in ("D", "a", "", "AB", None, 1, ["A"]):
            self.row(Alert("x", tier, NOON), "bad_tier")

    def test_neg_bad_seen(self):
        for seen in (1, 0, None, "false", []):
            self.row(Alert("x", "A", NOON, seen=seen), "bad_seen")

    def test_neg_bad_raised_time(self):
        for when in (-1, ap.MAX_TIME + 1, True, 1.5, "1", None):
            self.row(Alert("x", "A", when), "bad_time")

    def test_neg_bad_sent(self):
        for sent in (None, [], [("ring", 1)], {"email": 1}, {"voice": 1}, {"RING": 1}, {1: 1}, {("ring",): 1}):
            self.row(Alert("x", "A", NOON, sent=sent), "bad_sent")
        for when in (-1, True, 1.5, None, "1"):
            self.row(Alert("x", "A", NOON, sent={"ring": when}), "bad_time")

    def test_neg_bad_route(self):
        for route in (None, [], ["ring"], "ring", ("voice",), ("ring", "ring"), (1,), (["ring"],)):
            self.row(Alert("x", "B", NOON, route=route), "bad_route")

    def test_neg_bad_begun(self):
        for begun in (0, 1, None, "false", []):
            self.row(Alert("x", "B", NOON, route=("ring",), begun=begun), "bad_begun")
        self.row(Alert("x", "B", NOON, sent={"ring": NOON}, route=("ring", "toast"), begun=False), "bad_begun")

    def test_neg_time_later_than_now_is_not_planned(self):
        self.row(Alert("x", "A", NOON + 1), "time_ahead")
        self.row(Alert("x", "A", NOON, sent={"ring": NOON, "telegram": NOON + 1}), "time_ahead")

    def test_neg_phone_and_order_of_a_wrong_type_are_refused(self):
        for value in (0, 1, "x", None, [True]):
            self.row(Alert("x", "B", NOON, phone=value), "bad_phone")
        for value in (-1, True, 1.0, "1", None):
            self.row(Alert("x", "B", NOON, order=value), "bad_order")

    def test_neg_an_alert_without_a_phone_takes_no_place_for_it(self):
        rows = [Alert(f"a{n}", "B", NOON, phone=False, order=n) for n in range(ap.B_PER_DAY)]
        last = Alert("z", "B", NOON, order=9)
        self.assertEqual(channels(run([*rows, last], "away"), "z"), ["telegram"])
        self.assertEqual(channels(run([*rows, last], "active"), "z"), ["summary"])  # they ring at the PC
        told = [Alert(f"a{n}", "B", NOON, order=n) for n in range(ap.B_PER_DAY)]
        self.assertEqual(channels(run([*told, last], "away"), "z"), ["summary"])

    def test_the_order_decides_between_equal_times(self):
        rows = [Alert(f"a{n}", "B", NOON, order=9 - n) for n in range(ap.B_PER_DAY + 1)]
        got = run(rows, "away")
        self.assertEqual(channels(got, "a0"), ["summary"])
        self.assertEqual(channels(got, f"a{ap.B_PER_DAY}"), ["telegram"])

    def test_neg_every_copy_of_a_double_id_is_refused(self):
        got = run([Alert("x", "A", NOON, seen=True), Alert("ok", "A", NOON), None, Alert("x", "A", NOON)])
        self.assertEqual(got.refused, (Refused(0, "duplicate_id"), Refused(2, "bad_alert"),
                                       Refused(3, "duplicate_id")))
        self.assertEqual({s.alert_id for s in got.steps}, {"ok"})

    def test_unsound_plan_input_refused(self):
        class Yes:
            __hash__ = None

            def __eq__(self, other):
                return True

            def __ne__(self, other):
                return False

        class Boom(Yes):
            def __eq__(self, other):
                raise ValueError("private")
            __ne__ = __eq__

        good = {"tier": "A", "channel": "telegram", "focus": "active", "now": NOON}
        for channel in ("telegram", "toast"):
            self.assertIs(ap.sound(**{**good, "channel": channel}), True)
        for now in (0, ap.MAX_TIME):
            self.assertIs(ap.sound(**{**good, "now": now}), True)
        words = (None, 1, "", "x", ["A"], Yes(), Boom(), *HOSTILE_TEXT, *HOSTILE_JSON)
        times = (-1, ap.MAX_TIME + 1, True, 1.0, "1", None, float("nan"), Yes(), Boom(), *HOSTILE_TEXT, *HOSTILE_JSON)
        for name, values in (("tier", words), ("channel", words), ("focus", words), ("now", times)):
            for n, value in enumerate(values):
                with self.subTest(name=name, n=n):
                    if name == "now" and type(value) is int and 0 <= value <= ap.MAX_TIME:
                        continue
                    self.assertIs(ap.sound(**{**good, name: value}), False)

    def test_neg_half_made_alert_does_not_raise(self):
        self.refused(ap.plan([object.__new__(Alert)], "active", NOON, 0), "internal")
        self.assertEqual(Refusal("no such reason").message, ap.REASONS["internal"])

    def test_neg_hostile_values_never_raise(self):
        def check(value):
            for args in ((value, "active", NOON, 0), ([value], "active", NOON, 0), ([], value, NOON, 0),
                         ([], "active", value, 0), ([], "active", NOON, value), ([], "active", NOON, 0, value),
                         ([Alert(value, value, value, value, value)], "active", NOON, 0)):
                self.assertIn(type(ap.plan(*args)), (Plan, Refusal))
        for values in (HOSTILE_TEXT, HOSTILE_NUMBERS, HOSTILE_JSON):
            each(self, values, check)


class TestContract(unittest.TestCase):
    def test_the_block_holds_the_decided_values(self):
        self.assertEqual((ap.SHADOW_TRIAL_DAYS, ap.TELEGRAM_EVERY_S, ap.B_PER_DAY), (3, 300, 4))
        self.assertEqual((ap.NIGHT_START_S, ap.NIGHT_END_S), (7200, 36000))
        for gone in ("TELEGRAM_AFTER_S", "VOICE_AFTER_S", "VOICE_EVERY_S"):
            self.assertFalse(hasattr(ap, gone), gone)

    def test_istanbul_offset_is_the_one_of_the_house(self):
        self.assertEqual(ap.ISTANBUL_OFFSET_S, ISTANBUL.utcoffset(None).total_seconds())
        self.assertEqual(datetime.fromtimestamp(at(2), ISTANBUL).strftime("%H:%M"), "02:00")

    def test_plan_leaves_its_input_alone(self):
        rows = [Alert("b1", "B", NOON), Alert("a1", "A", NOON, sent={"ring": NOON}), None]
        before = copy.deepcopy(rows)
        run(rows, "away")
        self.assertEqual(rows, before)

    def test_module_imports_only_pure_stdlib(self):
        tree = ast.parse(Path(ap.__file__).read_text(encoding="utf-8"))
        names = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        names |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        self.assertEqual(names, {"__future__", "re", "collections", "dataclasses", "typing"})


if __name__ == "__main__":
    unittest.main()
