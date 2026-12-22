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

    def assert_went_back(self, result):
        self.assertEqual(result, Refused("clock_went_back"))
        self.assertEqual(self.clock.rows(), ())

    def test_refused_duplicate_text_moves_the_clock(self):
        self.clock.sent("a", T0)
        self.assertEqual(self.clock.text_shown("a", T0 + 10 * MS), 10)
        self.assertEqual(self.clock.text_shown("a", T0 + 30 * MS), Refused("already_stamped"))
        self.assert_went_back(self.clock.sound_started("a", T0 + 20 * MS))

    def test_refused_duplicate_sound_moves_the_clock(self):
        self.clock.sent("a", T0)
        self.assertEqual(self.clock.sound_started("a", T0 + 10 * MS), 10)
        self.assertEqual(self.clock.sound_started("a", T0 + 30 * MS), Refused("already_stamped"))
        self.assert_went_back(self.clock.text_shown("a", T0 + 20 * MS))

    def test_refused_second_send_moves_the_clock(self):
        self.clock.sent("a", T0)
        self.assertEqual(self.clock.sent("a", T0 + 40 * MS), Refused("already_sent"))
        self.assert_went_back(self.clock.text_shown("a", T0 + 30 * MS))

    def test_second_send_below_the_clock_drops_the_turn(self):
        self.clock.sent("a", T0)
        self.clock.text_shown("a", T0 + 10 * MS)
        self.assert_went_back(self.clock.sent("a", T0 + 5 * MS))

    def test_unknown_stamp_moves_the_clock_of_its_turn(self):
        for stamp in ("text_shown", "sound_started"):
            with self.subTest(stamp=stamp):
                self.clock = FirstAnswer()
                self.assertEqual(getattr(self.clock, stamp)("a", T0 + 30 * MS), Refused("unknown_turn"))
                self.assert_went_back(self.clock.sent("a", T0 + 20 * MS))

    def test_unknown_stamps_going_back_leave_no_number(self):
        self.clock.text_shown("a", T0 + 30 * MS)
        self.assert_went_back(self.clock.text_shown("a", T0 + 20 * MS))
        self.assert_went_back(self.clock.sent("a", T0 + 40 * MS))

    def test_stamp_below_the_clock_of_a_turn_not_running_went_back(self):
        def never_sent():
            self.clock.text_shown("a", T0 + 30 * MS)

        def cancelled():
            self.clock.sent("a", T0)
            self.clock.text_shown("a", T0 + 30 * MS)
            self.clock.cancel("a")

        def pushed_out():
            self.clock.sent("a", T0 + 30 * MS)
            for n in range(50):
                self.clock.sent(f"n{n}", T0)

        for not_running in (never_sent, cancelled, pushed_out):
            for stamp in ("text_shown", "sound_started"):
                with self.subTest(turn=not_running.__name__, stamp=stamp):
                    self.clock = FirstAnswer()
                    not_running()
                    rows = self.clock.rows()
                    call = getattr(self.clock, stamp)
                    self.assertEqual(call("a", T0 + 30 * MS), Refused("unknown_turn"))
                    self.assertEqual(call("a", T0 + 30 * MS - 1), Refused("clock_went_back"))
                    self.assertEqual(self.clock.sent("a", T0 + 40 * MS), Refused("clock_went_back"))
                    self.assertEqual(self.clock.rows(), rows)

    def test_second_send_going_back_keeps_the_clock(self):
        self.clock.sent("a", T0)
        self.assert_went_back(self.clock.sent("a", T0 - 2))
        self.assert_went_back(self.clock.text_shown("a", T0 - 1))
        self.assertEqual(self.clock.text_shown("a", T0), Refused("unknown_turn"))

    def test_send_below_the_clock_of_a_cancelled_turn_keeps_the_clock(self):
        self.clock.sent("a", T0 + 30 * MS)
        self.clock.cancel("a")
        self.assert_went_back(self.clock.sent("a", T0 + 10 * MS))
        self.assert_went_back(self.clock.text_shown("a", T0 + 20 * MS))

    def test_turn_whose_clock_went_back_keeps_its_clock(self):
        self.clock.sent("a", T0)
        for stamp in (self.clock.text_shown, self.clock.sound_started, self.clock.text_shown):
            self.assert_went_back(stamp("a", T0 - 1))  # the clock stays at T0
        self.assertEqual(self.clock.text_shown("a", T0), Refused("unknown_turn"))
        self.assertEqual(self.clock.text_shown("a", T0 + 10 * MS), Refused("unknown_turn"))
        self.assert_went_back(self.clock.text_shown("a", T0 + 5 * MS))
        self.assert_went_back(self.clock.sent("a", T0 + 40 * MS))  # refused, but it moves the clock
        self.assert_went_back(self.clock.sound_started("a", T0 + 30 * MS))
        self.assert_went_back(self.clock.sent("a", T0 + 20 * MS))  # refused and below: the clock stays
        self.assert_went_back(self.clock.sound_started("a", T0 + 30 * MS))
        self.assertEqual(self.clock.sound_started("a", T0 + 40 * MS), Refused("unknown_turn"))

    def test_turn_whose_clock_went_back_cannot_be_sent_again(self):
        self.clock.sent("a", T0)
        self.assert_went_back(self.clock.text_shown("a", T0 - 1))
        self.assertEqual(self.clock.text_shown("a", T0 + 10 * MS), Refused("unknown_turn"))
        for ms in (40, 5, 50):
            self.assert_went_back(self.clock.sent("a", T0 + ms * MS))

    def test_cancelled_turn_keeps_its_clock(self):
        for ms, result in ((20, Refused("clock_went_back")), (30, None)):
            with self.subTest(ms=ms):
                self.clock = FirstAnswer()
                self.clock.sent("a", T0)
                self.clock.text_shown("a", T0 + 30 * MS)
                self.clock.cancel("a")
                self.assertEqual(self.clock.sent("a", T0 + ms * MS), result)

    def test_bad_time_or_bad_turn_does_not_move_the_clock(self):
        self.clock.sent("a", T0)
        self.clock.text_shown("a", T0 + 10 * MS)
        for at in (float(T0 + 90 * MS), str(T0 + 90 * MS), None):
            self.assertEqual(self.clock.text_shown("a", at), Refused("bad_time"))
            self.assertEqual(self.clock.sent("a", at), Refused("bad_time"))
        self.assertEqual(self.clock.text_shown(None, T0 + 90 * MS), Refused("bad_turn"))
        self.assertEqual(self.clock.sound_started("a", T0 + 20 * MS), 20)

    def test_stamp_equal_to_the_clock_counts(self):
        self.clock.text_shown("a", T0)
        self.assertIsNone(self.clock.sent("a", T0))
        self.clock.text_shown("a", T0 + 10 * MS)
        self.clock.text_shown("a", T0 + 30 * MS)
        self.assertEqual(self.clock.sound_started("a", T0 + 30 * MS), 30)

    def test_refused_stamp_does_not_move_another_turns_clock(self):
        self.clock.sent("a", T0)
        self.clock.text_shown("a", T0 + 10 * MS)
        self.clock.text_shown("a", T0 + 100 * MS)
        self.assertIsNone(self.clock.sent("b", T0 + 40 * MS))
        self.assertEqual(self.clock.text_shown("b", T0 + 90 * MS), 50)

    def test_unknown_stamps_stay_capped_and_push_out_no_turn(self):
        self.clock.sent("a", T0)
        for n in range(51):
            self.clock.text_shown(f"u{n}", T0 + 30 * MS)
        self.assertIsNone(self.clock.sent("u0", T0))  # the oldest of 51 is forgotten
        self.assertEqual(self.clock.sent("u1", T0), Refused("clock_went_back"))
        self.assertEqual(self.clock.text_shown("a", T0 + 40 * MS), 40)

    def test_turn_pushed_out_by_newer_ones_keeps_its_clock(self):
        self.clock.sent("a", T0)
        self.clock.text_shown("a", T0 + 30 * MS)
        for n in range(50):
            self.clock.sent(f"n{n}", T0 + 40 * MS)
        self.assertEqual(len(self.clock.rows()), 50)
        self.assertEqual(self.clock.sent("a", T0 + 20 * MS), Refused("clock_went_back"))
        self.assertEqual(len(self.clock.rows()), 50)

    def test_new_stamp_of_an_unknown_turn_keeps_it_among_the_last_ids(self):
        for n in range(50):
            self.clock.text_shown(f"u{n}", T0 + 30 * MS)
        self.clock.text_shown("u0", T0 + 30 * MS)
        self.clock.text_shown("u50", T0 + 30 * MS)  # pushes out u1, not u0
        self.assertEqual(self.clock.sent("u0", T0), Refused("clock_went_back"))
        self.assertIsNone(self.clock.sent("u1", T0))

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
