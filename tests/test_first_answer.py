"""FIRSTANS1: the pure first-answer clock. Every stamp is a literal; no real clock is read."""
import unittest

from jarvis.first_answer import FirstAnswer, Refused, Row

MS = 1_000_000
T0 = 7_000 * MS
BAD_TURNS = (None, "", 5, True, b"a", ["a"], {"a": 1})
BAD_TIMES = (None, "5", 1.5, float("nan"), float("inf"), True, [1])


class FirstAnswerTests(unittest.TestCase):
    def setUp(self):
        self.clock = FirstAnswer()

    def test_reply_to_another_turn_does_not_stop_the_clock(self):
        self.clock.sent("a", T0)
        self.assertEqual(self.clock.text_shown("b", T0 + 10 * MS), Refused("unknown_turn"))
        self.assertEqual(self.clock.rows(), (Row(None, None),))
        self.clock.sent("b", T0 + 20 * MS)
        self.assertEqual(self.clock.text_shown("b", T0 + 50 * MS), 30)
        self.assertEqual(self.clock.rows(), (Row(None, None), Row(30, None)))
        self.assertEqual(self.clock.text_shown("a", T0 + 90 * MS), 90)

    def test_cancelled_turn_gives_no_number(self):
        self.clock.sent("a", T0)
        self.clock.text_shown("a", T0 + 5 * MS)
        self.assertIsNone(self.clock.cancel("a"))
        self.assertEqual(self.clock.rows(), ())
        self.assertEqual(self.clock.text_shown("a", T0 + 10 * MS), Refused("unknown_turn"))
        self.assertEqual(self.clock.sound_started("a", T0 + 10 * MS), Refused("unknown_turn"))
        self.assertEqual(self.clock.rows(), ())

    def test_clock_going_back_gives_no_number(self):
        self.clock.sent("a", T0)
        self.assertEqual(self.clock.text_shown("a", T0 - 1), Refused("clock_went_back"))
        self.assertEqual(self.clock.rows(), ())
        self.assertEqual(self.clock.text_shown("a", T0 + 10 * MS), Refused("unknown_turn"))

    def test_clock_going_back_between_text_and_sound_drops_both(self):
        self.clock.sent("a", T0)
        self.assertEqual(self.clock.text_shown("a", T0 + 500 * MS), 500)
        self.assertEqual(self.clock.sound_started("a", T0 + 300 * MS), Refused("clock_went_back"))
        self.assertEqual(self.clock.rows(), ())

    def test_sound_without_send_ignored(self):
        self.assertEqual(self.clock.sound_started("a", T0), Refused("unknown_turn"))
        self.assertEqual(self.clock.rows(), ())

    def test_cancel_without_send_refused(self):
        self.assertEqual(self.clock.cancel("a"), Refused("unknown_turn"))

    def test_bad_turn_refused(self):
        for turn in BAD_TURNS:
            with self.subTest(turn=turn):
                for call in (self.clock.sent, self.clock.text_shown, self.clock.sound_started):
                    self.assertEqual(call(turn, T0), Refused("bad_turn"))
                self.assertEqual(self.clock.cancel(turn), Refused("bad_turn"))
        self.assertEqual(self.clock.rows(), ())

    def test_bad_time_refused(self):
        for at in BAD_TIMES:
            with self.subTest(at=at):
                self.assertEqual(self.clock.sent("new", at), Refused("bad_time"))
        self.clock.sent("a", T0)
        for at in BAD_TIMES:
            with self.subTest(at=at):
                self.assertEqual(self.clock.text_shown("a", at), Refused("bad_time"))
                self.assertEqual(self.clock.sound_started("a", at), Refused("bad_time"))
        self.assertEqual(self.clock.rows(), (Row(None, None),))

    def test_second_send_of_a_turn_does_not_restart_the_clock(self):
        self.clock.sent("a", T0)
        self.assertEqual(self.clock.sent("a", T0 + 40 * MS), Refused("already_sent"))
        self.assertEqual(self.clock.text_shown("a", T0 + 50 * MS), 50)

    def test_only_the_first_text_and_the_first_sound_count(self):
        self.clock.sent("a", T0)
        self.assertEqual(self.clock.text_shown("a", T0), 0)  # 0 ms is a number, not "not seen"
        self.assertEqual(self.clock.text_shown("a", T0 + 9 * MS), Refused("already_stamped"))
        self.assertEqual(self.clock.sound_started("a", T0 + 20 * MS), 20)
        self.assertEqual(self.clock.sound_started("a", T0 + 30 * MS), Refused("already_stamped"))
        self.assertEqual(self.clock.rows(), (Row(0, 20),))

    def test_text_and_sound_times_in_ms(self):
        self.clock.sent("a", T0 + 1)
        self.assertEqual(self.clock.text_shown("a", T0 + 1 + 812 * MS + 999_999), 812)
        self.assertEqual(self.clock.sound_started("a", T0 + 1 + 1_430 * MS), 1_430)
        self.assertEqual(self.clock.rows(), (Row(812, 1_430),))

    def test_keeps_only_last_50(self):
        for n in range(51):
            self.assertIsNone(self.clock.sent(f"t{n}", T0))
            self.clock.text_shown(f"t{n}", T0 + n * MS)
        self.assertEqual([r.text_ms for r in self.clock.rows()], list(range(1, 51)))
        self.assertEqual(self.clock.sound_started("t0", T0 + 99 * MS), Refused("unknown_turn"))


if __name__ == "__main__":
    unittest.main()
