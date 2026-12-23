"""E3PLAN1: the pure attention ladder. Every time is a fixed integer; no clock, no I/O."""
import ast
import copy
import unittest
from datetime import datetime
from pathlib import Path

from jarvis import attn_plan as ap
from jarvis import attn_tiers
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
    """An urgent alert whose silent steps are done; the voice is what is left."""
    return Alert(alert_id, "A", raised, sent={"ring": raised, "toast": raised, "telegram": raised})


class TestNeverDoes(unittest.TestCase):
    def test_neg_seen_alert_gets_no_more_steps(self):
        for tier in ap.TIERS:
            for focus in ap.FOCUS:
                for now in (NOON, NOON + 11 * MIN, at(26), at(33)):
                    with self.subTest(tier=tier, focus=focus, now=now):
                        got = run([Alert("a1", tier, NOON, seen=True)], focus, now)
                        self.assertEqual(got, Plan("shadow", (), None, ()))

    def test_neg_b_never_gets_voice(self):
        for focus in ap.FOCUS:
            for now in range(NOON, NOON + 86400, 7 * MIN):
                for sent in ({}, {"ring": NOON}, {"telegram": NOON}):
                    for step in run([Alert("a1", "B", NOON, sent=sent)], focus, now).steps:
                        self.assertNotEqual(step.channel, "voice")
                        self.assertFalse(step.sound)

    def test_neg_meeting_gives_no_sound(self):
        rows = [Alert("a1", "A", NOON), climbed(NOON, "a2"), Alert("b1", "B", NOON), Alert("c1", "C", NOON)]
        for now in range(NOON, NOON + 86400, 7 * MIN):
            for step in run(rows, "meeting", now).steps:
                self.assertFalse(step.sound)
                self.assertNotEqual(step.channel, "voice")
        # the urgent one is still shown, and still climbs to a silent Telegram
        got = run(rows[:1], "meeting", NOON + 5 * MIN)
        self.assertEqual(channels(got), ["ring", "toast", "telegram"])

    def test_neg_night_holds_b(self):
        for focus in ap.FOCUS:
            for now in (at(2), at(5), at(8) - 1):
                with self.subTest(focus=focus, now=now):
                    got = run([Alert("a1", "B", at(1))], focus, now)
                    self.assertEqual((got.steps, got.wake_at), ((), at(8)))
        for now in (at(2) - 1, at(8)):
            self.assertEqual(channels(run([Alert("a1", "B", at(1))], "active", now)), ["ring", "toast"])

    def test_neg_b_over_daily_cap_goes_to_summary(self):
        row = [Alert("a1", "B", NOON)]
        for focus in ("active", "away"):
            for told in (ap.B_PER_DAY, ap.B_PER_DAY + 3):
                got = run(row, focus, told=told)
                self.assertEqual((channels(got), got.wake_at), (["summary"], None))
        self.assertEqual(channels(run(row, told=ap.B_PER_DAY - 1)), ["ring", "toast"])

    def test_neg_cap_counts_the_alerts_of_the_same_plan(self):
        rows = [Alert(f"b{i}", "B", NOON - 10 + i) for i in range(6)]
        got = run(rows, "away", told=1)
        self.assertEqual([s.channel for s in got.steps], ["telegram"] * 3 + ["summary"] * 3)
        # a B that is not told uses up nothing
        rows = [Alert("b0", "B", NOON - 9, sent={"ring": NOON - 9}), Alert("a1", "B", NOON)]
        self.assertEqual(channels(run(rows, told=ap.B_PER_DAY - 1)), ["ring", "toast"])

    def test_neg_unknown_focus_starts_no_voice(self):
        for focus in ("unknown", "ACTIVE", "", None, 1, ["active"], *HOSTILE_TEXT):
            with self.subTest(focus=repr(focus)[:80]):
                got = run([climbed(NOON), Alert("b1", "B", NOON), Alert("c1", "C", NOON)],
                          focus, NOON + 30 * MIN)
                self.assertEqual(got.steps, (Step("c1", "summary", False),))
                self.assertEqual(got.wake_at, NOON + 30 * MIN + ap.RECHECK_S)
        got = run([Alert("a1", "A", NOON)], "unknown", NOON + 30 * MIN)
        self.assertEqual(got.steps, (Step("a1", "ring", False), Step("a1", "toast", False),
                                     Step("a1", "telegram", True)))

    def test_neg_focus_object_equal_to_everything_is_unknown(self):
        class Yes:
            __hash__ = object.__hash__

            def __eq__(self, other):
                return True
        got = run([climbed(NOON), Alert("b1", "B", NOON)], Yes(), NOON + 30 * MIN)
        self.assertEqual((got.steps, got.wake_at), ((), NOON + 31 * MIN))

    def test_neg_talking_gives_no_voice_and_a_silent_toast(self):
        got = run([Alert("a1", "A", NOON), Alert("b1", "B", NOON)], "talking", NOON + 30 * MIN)
        self.assertEqual(got.steps, (Step("a1", "ring", False), Step("a1", "toast", False),
                                     Step("a1", "telegram", True)))
        self.assertEqual(got.wake_at, NOON + 31 * MIN)

    def test_neg_no_room_voice_at_night(self):
        for focus in ("active", "away"):
            for now in (at(2), at(8) - 1):
                got = run([climbed(at(1))], focus, now)
                self.assertEqual((got.steps, got.wake_at), ((), at(8)))
            for now in (at(2) - 1, at(8)):
                self.assertEqual(channels(run([climbed(at(1))], focus, now)), ["voice"])
        got = run([Alert("a1", "A", at(3))], "active", at(3, 5))
        self.assertEqual(got.steps, (Step("a1", "ring", False), Step("a1", "toast", False),
                                     Step("a1", "telegram", True)))

    def test_neg_b_told_on_any_channel_is_never_told_again(self):
        for channel in ap.CHANNELS:
            for focus in ap.FOCUS:
                got = run([Alert("a1", "B", NOON, sent={channel: NOON})], focus, NOON + 3600)
                self.assertEqual((got.steps, got.wake_at), ((), None))


class TestLadder(unittest.TestCase):
    def test_a_repeats_until_seen(self):
        """A caller that does each step and sleeps until wake_at, for 26 minutes."""
        sent, log, now = {}, [], NOON
        while now < NOON + 26 * MIN:
            got = run([Alert("a1", "A", NOON, sent=dict(sent))], "active", now)
            for step in got.steps:
                log.append((step.channel, (now - NOON) // MIN, step.sound))
                sent[step.channel] = now
            self.assertGreater(got.wake_at, now)
            now = got.wake_at
        self.assertEqual(log, [("ring", 0, False), ("toast", 0, True), ("telegram", 5, True),
                               ("voice", 10, True), ("voice", 15, True), ("voice", 20, True),
                               ("voice", 25, True)])
        self.assertEqual(run([Alert("a1", "A", NOON, True, sent)], "active", now).steps, ())

    def test_voice_repeat_is_not_early_and_wakes_after_the_night(self):
        row = climbed(NOON)
        row.sent["voice"] = NOON + 10 * MIN
        got = run([row], "active", NOON + 15 * MIN - 1)
        self.assertEqual((got.steps, got.wake_at), ((), NOON + 15 * MIN))
        got = run([climbed(at(1))], "active", at(1, 57))
        self.assertEqual((channels(got), got.wake_at), (["voice"], at(8)))

    def test_away_goes_to_telegram_first(self):
        got = run([Alert("a1", "A", NOON)], "away")
        self.assertEqual(got.steps, (Step("a1", "telegram", True),))
        self.assertEqual(got.wake_at, NOON + ap.RECHECK_S)  # ring and toast wait for his return
        got = run([Alert("a1", "B", NOON)], "away")
        self.assertEqual((got.steps, got.wake_at), ((Step("a1", "telegram", False),), None))
        back = run([Alert("a1", "A", NOON, sent={"telegram": NOON})], "active", NOON + MIN)
        self.assertEqual(channels(back), ["ring", "toast"])

    def test_active_a_waits_five_minutes_for_telegram(self):
        self.assertEqual(run([Alert("a1", "A", NOON)]).wake_at, NOON + 5 * MIN)
        self.assertNotIn("telegram", channels(run([Alert("a1", "A", NOON)], now=NOON + 5 * MIN - 1)))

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
        self.assertEqual((channels(night), night.wake_at), (["summary"], at(8)))

    def test_urgent_first_then_oldest_whatever_the_input_order(self):
        rows = [Alert("c1", "C", NOON - 9), Alert("b2", "B", NOON - 1), Alert("b1", "B", NOON - 1),
                Alert("b9", "B", NOON - 5), Alert("a1", "A", NOON)]
        want = run(rows)
        self.assertEqual(list(dict.fromkeys(s.alert_id for s in want.steps)), ["a1", "b9", "b1", "b2", "c1"])
        self.assertEqual(run(tuple(reversed(rows))), want)

    def test_nothing_open_means_no_wake(self):
        self.assertEqual(run([]), Plan("shadow", (), None, ()))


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
        self.assertEqual(channels(got, "ok"), ["ring", "toast"])
        self.assertEqual({s.alert_id for s in got.steps}, {"ok"})
        self.assertEqual(got.wake_at, now + ap.RECHECK_S)

    def test_neg_only_shadow_mode(self):
        for mode in ("on", "live", "SHADOW", "shadow ", "", None, True, ["shadow"]):
            self.refused(ap.plan([], "active", NOON, 0, mode), "bad_mode")
        self.assertEqual(ap.MODES, ("shadow",))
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
        self.assertEqual(len(run(rows[:-1]).steps), 2 * ap.MAX_ALERTS)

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
        for sent in (None, [], [("ring", 1)], {"email": 1}, {"RING": 1}, {1: 1}, {("ring",): 1}):
            self.row(Alert("x", "A", NOON, sent=sent), "bad_sent")
        for when in (-1, True, 1.5, None, "1"):
            self.row(Alert("x", "A", NOON, sent={"ring": when}), "bad_time")

    def test_neg_time_later_than_now_is_not_planned(self):
        self.row(Alert("x", "A", NOON + 1), "time_ahead")
        self.row(Alert("x", "A", NOON, sent={"ring": NOON, "voice": NOON + 1}), "time_ahead")

    def test_neg_every_copy_of_a_double_id_is_refused(self):
        got = run([Alert("x", "A", NOON, seen=True), Alert("ok", "A", NOON), None, Alert("x", "A", NOON)])
        self.assertEqual(got.refused, (Refused(0, "duplicate_id"), Refused(2, "bad_alert"),
                                       Refused(3, "duplicate_id")))
        self.assertEqual({s.alert_id for s in got.steps}, {"ok"})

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
    def test_open_questions_hold_the_proposals_of_the_map(self):
        self.assertEqual((ap.SHADOW_TRIAL_DAYS, ap.TELEGRAM_AFTER_S, ap.VOICE_AFTER_S, ap.VOICE_EVERY_S),
                         (3, 300, 600, 300))
        self.assertEqual((ap.NIGHT_START_S, ap.NIGHT_END_S, attn_tiers.LOW_DISK_TIER), (7200, 28800, "A"))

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
        self.assertEqual(names, {"__future__", "re", "collections", "collections.abc", "dataclasses", "typing"})


if __name__ == "__main__":
    unittest.main()
