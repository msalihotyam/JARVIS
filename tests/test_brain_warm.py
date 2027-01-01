"""The warm-session state: who gets the open session, when it closes, when a ping is due."""

import ast
import pathlib
import unittest

from jarvis import brain_port, brain_warm as warm, talk_topics_src
from jarvis.brain_warm import OFF, Refused, State

A = "topic:aa"
B = "topic:bb"
SID = "0b1c2d3e-aaaa-4bbb-8ccc-123456789012"
MIN = 60.0


class _Raises:
    def __eq__(self, other):
        raise RuntimeError("compared")

    __hash__ = None


class _Str(str):
    pass


def begin(state, chat, now, turn=1):
    return warm.begin(state, chat, now, turn)


def finish(state, chat, ok, session_id, now, turn=1):
    return warm.finish(state, chat, ok, session_id, now, turn)


def pinged(state, ok, now, session=SID):
    return warm.pinged(state, ok, now, session)


def opened(now=0.0, chat=A, session=SID):
    """Warm on in `chat`, one good turn done, answer ended at `now`."""
    state = begin(warm.turn_on(OFF, chat, now), chat, now)
    return finish(state, chat, True, session, now)


class NegativeTests(unittest.TestCase):
    def test_neg_default_is_off(self):
        self.assertEqual(State(), OFF)
        self.assertIs(OFF.on, False)
        self.assertEqual(warm.session_for(OFF, A, 0.0), "")
        self.assertIsNone(warm.next_ping(OFF, 0.0))
        self.assertIsNone(warm.closes_at(OFF))
        self.assertEqual(warm.tick(OFF, 0.0), OFF)

    def test_neg_a_turn_never_opens_warm(self):
        self.assertEqual(begin(OFF, A, 0.0), OFF)
        self.assertEqual(finish(OFF, A, True, SID, 0.0), OFF)
        self.assertEqual(pinged(OFF, True, 0.0), OFF)
        self.assertEqual(warm.hold(OFF, A, 10, 0.0), Refused("warm_off"))

    def test_neg_other_chat_never_gets_this_session(self):
        state = opened()
        self.assertEqual(warm.session_for(state, B, 1.0), "")
        self.assertEqual(begin(state, B, 1.0), OFF)
        other = warm.turn_on(state, B, 1.0)
        self.assertEqual((other.on, other.chat, other.session), (True, B, ""))
        self.assertEqual(warm.hold(state, B, 10, 1.0), Refused("other_chat"))

    def test_neg_other_chat_cannot_end_the_turn(self):
        running = begin(opened(), A, 1.0)
        self.assertEqual(finish(running, B, True, "other", 2.0), Refused("other_chat"))

    def test_neg_failed_turn_drops_session(self):
        running = begin(opened(), A, 1.0)
        state = finish(running, A, False, SID, 2.0)
        self.assertEqual((state.on, state.busy, state.session), (True, False, ""))
        self.assertEqual(warm.session_for(state, A, 2.0), "")
        self.assertIsNone(warm.next_ping(state, 2.0))

    def test_neg_failed_ping_drops_session(self):
        state = pinged(opened(), False, 270.0)
        self.assertEqual((state.on, state.session), (True, ""))

    def test_neg_hold_is_capped_at_25_minutes(self):
        state = opened()
        capped = warm.hold(state, A, 26, 0.0)
        self.assertEqual(capped, warm.hold(state, A, 25, 0.0))
        self.assertEqual(warm.hold(state, A, 10 ** 400, 0.0), capped)
        self.assertEqual(capped.hold_s, 25 * MIN)
        late = capped._replace(touched=20 * MIN)
        self.assertEqual(warm.next_ping(late, 21 * MIN), 24.5 * MIN)
        self.assertIsNone(warm.next_ping(late, 25 * MIN))
        self.assertEqual(warm.closes_at(capped), 30 * MIN)

    def test_neg_no_ping_after_safety_cut(self):
        # A 20 minute turn: the idle limit alone would allow pings until minute 35.
        state = finish(begin(opened(), A, 0.0), A, True, SID, 20 * MIN)
        self.assertEqual(warm.next_ping(state, 20 * MIN), 24.5 * MIN)
        self.assertEqual(warm.closes_at(state), 30 * MIN)
        state = pinged(state, True, 26 * MIN)
        self.assertIsNone(warm.next_ping(state, 26 * MIN))   # would be due at 30.5
        self.assertIsNone(warm.next_ping(state, 30 * MIN))

    def test_neg_safety_cut_counts_during_a_turn(self):
        running = begin(opened(), A, 0.0)
        self.assertEqual(warm.tick(running, 30 * MIN - 1), running)
        self.assertEqual(warm.tick(running, 30 * MIN), OFF)
        self.assertEqual(finish(running, A, True, SID, 30 * MIN), OFF)

    def test_neg_no_ping_after_ping_limit(self):
        state = opened()._replace(touched=11 * MIN)
        self.assertIsNone(warm.next_ping(state, 11 * MIN))   # would be due at 15.5
        self.assertIsNone(warm.next_ping(opened(), 15 * MIN))

    def test_neg_ping_does_not_extend_the_session(self):
        state = opened()
        self.assertEqual(warm.closes_at(pinged(state, True, 270.0)), warm.closes_at(state))

    def test_neg_nothing_while_a_turn_runs(self):
        running = begin(opened(), A, 1.0)
        self.assertEqual(warm.session_for(running, A, 2.0), "")
        self.assertIsNone(warm.next_ping(running, 2.0))
        self.assertEqual(pinged(running, True, 2.0), Refused("turn_running"))
        self.assertEqual(begin(running, A, 2.0), Refused("turn_running"))

    def test_neg_finish_without_a_turn_is_refused(self):
        self.assertEqual(finish(opened(), A, True, "other", 1.0), Refused("no_turn"))

    def test_neg_ping_without_a_session_is_refused(self):
        state = warm.turn_on(OFF, A, 0.0)
        self.assertIsNone(warm.next_ping(state, 0.0))
        self.assertEqual(pinged(state, True, 1.0), Refused("no_session"))

    def test_neg_clock_going_back_closes(self):
        state = opened(now=100.0)
        self.assertEqual(warm.session_for(state, A, 99.0), "")
        self.assertIsNone(warm.next_ping(state, 99.0))
        self.assertEqual(warm.tick(state, 99.0), OFF)
        self.assertEqual(warm.tick(pinged(state, True, 200.0), 199.0), OFF)

    def test_neg_bad_session_id_is_refused(self):
        running = begin(warm.turn_on(OFF, A, 0.0), A, 0.0)
        for bad in ("", "--resume", "-a", "a b", "a_b", "a\n", "ş1", "a" * 65, None, 5, b"abc",
                    ["a"], _Str("abc"), _Raises()):
            with self.subTest(bad=type(bad).__name__):
                self.assertEqual(finish(running, A, True, bad, 1.0),
                                 Refused("session_id_invalid"))

    def test_neg_bad_minutes_are_refused(self):
        for bad in (0, -5, True, 10.0, float("nan"), "10", None, _Raises()):
            with self.subTest(bad=type(bad).__name__):
                self.assertEqual(warm.hold(opened(), A, bad, 1.0), Refused("minutes_invalid"))

    def test_neg_bad_ok_is_refused(self):
        running = begin(opened(), A, 1.0)
        for bad in (1, 0, None, "yes", _Raises()):
            with self.subTest(bad=type(bad).__name__):
                self.assertEqual(finish(running, A, bad, SID, 2.0), Refused("ok_invalid"))
                self.assertEqual(pinged(opened(), bad, 2.0), Refused("ok_invalid"))

    def _calls(self, state, chat, now):
        return (warm.turn_on(state, chat, now), warm.hold(state, chat, 10, now),
                begin(state, chat, now), finish(state, chat, True, SID, now))

    def test_neg_bad_chat_is_refused(self):
        for bad in ("", "a b", "a\n", "ş", "a" * 65, None, 5, b"a", ["a"], _Str(A), _Raises()):
            with self.subTest(bad=type(bad).__name__):
                for got in self._calls(opened(), bad, 1.0):
                    self.assertEqual(got, Refused("chat_invalid"))
                self.assertEqual(warm.session_for(opened(), bad, 1.0), "")

    def test_neg_bad_time_is_refused(self):
        state = opened()
        for bad in (-1, float("nan"), float("inf"), 10 ** 400, True, "1", None, _Raises()):
            with self.subTest(bad=type(bad).__name__):
                for got in (*self._calls(state, A, bad), pinged(state, True, bad),
                            warm.tick(state, bad)):
                    self.assertEqual(got, Refused("now_invalid"))
                self.assertEqual(warm.session_for(state, A, bad), "")
                self.assertIsNone(warm.next_ping(state, bad))

    def test_neg_bad_state_is_refused(self):
        good = opened()
        forged = [good._replace(**{field: value}) for field, values in {
            "on": (1, None, _Raises()), "busy": (0, None, _Raises()),
            "chat": ("", "a b", None, _Raises()), "session": ("--x", None, _Raises()),
            "spoke": (None, float("nan")), "idle_from": ("0", -1), "touched": (True, _Raises()),
            "hold_s": (None, float("inf"), 25 * MIN + 1, 10 ** 11),
            "turn": (None, True, 1.0, -1, 10 ** 13, _Raises()),
        }.items() for value in values]
        for bad in (None, "on", {}, tuple(good), OFF._replace(chat=A),
                    OFF._replace(chat=_Raises()), *forged):
            with self.subTest(bad=type(bad).__name__):
                for got in (*self._calls(bad, A, 1.0), pinged(bad, True, 1.0),
                            warm.tick(bad, 1.0)):
                    self.assertEqual(got, Refused("state_invalid"))
                self.assertEqual(warm.session_for(bad, A, 1.0), "")
                self.assertIsNone(warm.next_ping(bad, 1.0))
                self.assertIsNone(warm.closes_at(bad))

    def test_neg_hold_above_the_cap_is_no_state(self):
        at_cap = opened()._replace(hold_s=25 * MIN)
        self.assertEqual(warm.tick(at_cap, 1.0), at_cap)
        self.assertEqual(warm.tick(at_cap._replace(hold_s=25 * MIN + 0.5), 1.0),
                         Refused("state_invalid"))

    def test_neg_old_turn_cannot_end_a_newer_one(self):
        # A turn 1 -> B turn 2 -> A turn 3; then the end of turn 1 arrives.
        state = begin(opened(), A, 1.0, 1)
        state = begin(warm.turn_on(state, B, 2.0), B, 2.0, 2)
        state = begin(warm.turn_on(state, A, 3.0), A, 3.0, 3)
        for ok in (True, False):
            self.assertEqual(finish(state, A, ok, "old-id", 4.0, 1), Refused("other_turn"))
        self.assertEqual(finish(state, A, True, "new-id", 4.0, 3).session, "new-id")

    def test_neg_bad_turn_number_is_refused(self):
        running = begin(opened(), A, 1.0, 5)
        for bad in (0, -1, True, 5.0, "5", None, 10 ** 13, _Raises()):
            with self.subTest(bad=type(bad).__name__):
                self.assertEqual(begin(opened(), A, 1.0, bad), Refused("turn_invalid"))
                self.assertEqual(finish(running, A, True, SID, 2.0, bad), Refused("turn_invalid"))

    def test_neg_late_ping_result_of_another_session_is_dropped(self):
        state = opened(chat=B, session="b-session")
        for ok in (True, False):
            for session in (SID, "", None, _Str("b-session"), _Raises()):
                with self.subTest(ok=ok, session=type(session).__name__):
                    self.assertEqual(pinged(state, ok, 1.0, session), Refused("other_session"))
        self.assertEqual(pinged(state, True, 1.0, "b-session").touched, 1.0)

    def test_neg_clock_behind_the_last_message_closes(self):
        state = opened()._replace(spoke=100.0)     # only `spoke` is later than now
        self.assertEqual(warm.tick(state, 99.0), OFF)
        self.assertEqual(warm.tick(state, 100.0), state)

    def test_neg_ping_due_exactly_at_the_safety_cut_is_none(self):
        state = opened()._replace(idle_from=25 * MIN, touched=30 * MIN - 270.0)
        self.assertIsNone(warm.next_ping(state, 26 * MIN))
        earlier = state._replace(touched=30 * MIN - 271.0)
        self.assertEqual(warm.next_ping(earlier, 26 * MIN), 30 * MIN - 1)

    def test_neg_still_never_passes_now_or_the_safety_cut(self):
        self.assertEqual(warm.still(opened(), 500.0, 60.0).idle_from, 60.0)
        state = warm.still(opened(), 19 * MIN, 19 * MIN)
        self.assertEqual(warm.closes_at(state), 30 * MIN)
        self.assertEqual(warm.still(opened(), 0.0, 20 * MIN), OFF)
        self.assertEqual(warm.still(opened(), 1.0, 20 * MIN + 1.0), OFF)
        self.assertEqual(warm.still(opened(), 25 * MIN, 30 * MIN), OFF)  # the safety cut counts through a job
        self.assertEqual(warm.still(OFF, 1.0, 1.0), OFF)
        for bad in (-1, True, None, float("nan"), "1", _Raises()):
            with self.subTest(bad=type(bad).__name__):
                self.assertEqual(warm.still(opened(), bad, 1.0), Refused("seconds_invalid"))
        self.assertEqual(warm.still(None, 1.0, 1.0), Refused("state_invalid"))

    def test_neg_job_time_is_counted_before_the_silence_is_judged(self):
        """F5: a job began at 1199 s and the next step is at 1201 s: the silence is 1199 s, so warm stays."""
        state = warm.still(warm.tick(opened(), 1199.0), 2.0, 1201.0)
        self.assertTrue(state.on)
        self.assertEqual(state.idle_from, 2.0)
        self.assertEqual(warm.closes_at(state), 1202.0)

    def test_neg_module_has_no_file_clock_or_process(self):
        tree = ast.parse(pathlib.Path(warm.__file__).read_text(encoding="utf-8"))
        names = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        names |= {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        self.assertEqual(names, {"re", "typing"})
        called = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        self.assertFalse(called & {"open", "eval", "exec", "__import__"})

    def test_neg_id_forms_match_their_sources(self):
        self.assertEqual(warm._SESSION_ID.pattern, brain_port.SESSION_ID)
        self.assertEqual(warm._CHAT_ID.pattern, talk_topics_src._ID.pattern)


class WarmTests(unittest.TestCase):
    def test_same_chat_gets_its_session(self):
        state = opened()
        self.assertEqual(warm.session_for(state, A, 1.0), SID)
        state = finish(begin(state, A, 1.0), A, True, "next-id", 2.0)
        self.assertEqual(warm.session_for(state, A, 3.0), "next-id")

    def test_idle_closes_session(self):
        state = opened()
        self.assertEqual(warm.closes_at(state), 20 * MIN)
        self.assertEqual(warm.session_for(state, A, 20 * MIN - 1), SID)
        self.assertEqual(warm.session_for(state, A, 20 * MIN), "")
        self.assertEqual(warm.tick(state, 20 * MIN - 1), state)
        self.assertEqual(warm.tick(state, 20 * MIN), OFF)
        self.assertEqual(begin(state, A, 20 * MIN), OFF)

    def test_turn_on_again_keeps_the_session_only_while_open(self):
        again = warm.turn_on(warm.hold(opened(), A, 25, 0.0), A, 10 * MIN)
        self.assertEqual((again.session, again.hold_s), (SID, 0.0))
        self.assertEqual(warm.closes_at(again), 30 * MIN)
        self.assertEqual(warm.turn_on(opened(), A, 20 * MIN).session, "")

    def test_counter_stands_still_while_a_job_runs(self):
        state = warm.still(opened(), 5 * MIN, 10 * MIN)   # 10 minutes of silence, 5 of them a job
        self.assertEqual(state.idle_from, 5 * MIN)
        self.assertEqual(warm.closes_at(state), 25 * MIN)

    def test_turn_off_closes(self):
        self.assertEqual(warm.turn_off(), OFF)

    def test_ping_times(self):
        state = opened()
        self.assertEqual(warm.next_ping(state, 0.0), 270.0)
        self.assertEqual(warm.next_ping(state, 300.0), 300.0)   # overdue = now
        self.assertEqual(warm.next_ping(pinged(state, True, 300.0), 300.0), 570.0)

    def test_hold_lasts_until_the_next_message(self):
        state = warm.hold(opened(), A, 18, MIN)
        self.assertEqual(warm.closes_at(state), 24 * MIN)
        back = finish(begin(state, A, 22 * MIN), A, True, SID, 22 * MIN)
        self.assertEqual(back.hold_s, 0.0)
        self.assertEqual(warm.closes_at(back), 42 * MIN)

    def test_short_hold_never_shortens(self):
        self.assertEqual(warm.closes_at(warm.hold(opened(), A, 1, 0.0)), 20 * MIN)

    def test_hold_said_during_a_turn_starts_at_the_answer(self):
        state = warm.hold(begin(opened(), A, 0.0), A, 20, MIN)
        state = finish(state, A, True, SID, 3 * MIN)
        self.assertEqual(warm.closes_at(state), 28 * MIN)


if __name__ == "__main__":
    unittest.main()
