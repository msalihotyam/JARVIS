"""DICTATE3A: the pure three-press core (start, stop, send); an injected clock, no Qt, no I/O."""

import unittest

from jarvis.face import dictate3
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def reviewing(before="önce", caret=5):
    """A core in review: pressed (start), pressed (stop), transcribing, the draft landed at caret."""
    clock = Clock()
    d = dictate3.Dictate3(clock)
    assert d.press(None, before) == "toggle" and d.state == "recording"
    assert d.press("listening", before) == "toggle"
    d.sync("transcribing")
    assert d.state == "transcribing"
    d.inserted(caret)
    clock.t += dictate3.DEBOUNCE
    return d, clock


class TransitionTest(unittest.TestCase):
    def test_idle_recording_transcribing_review_send(self):
        d, clock = reviewing()
        self.assertEqual(d.state, "review")
        self.assertEqual(d.press(None, "önce dikte"), "send")
        self.assertEqual((d.state, d.ignored, d.note), ("idle", 0, ""))

    def test_review_to_edit_by_edit_or_caret_and_the_key_is_then_plain(self):
        for move in ("edit", "caret", "selection"):
            with self.subTest(move=move):
                d, _ = reviewing(caret=5)
                d.caret(5, 5)  # the insert's own caret echo
                self.assertEqual(d.state, "review")
                {"edit": lambda: d.edited("önce x"), "caret": lambda: d.caret(2, 2),
                 "selection": lambda: d.caret(5, 3)}[move]()
                self.assertEqual(d.state, "edit")
                self.assertEqual(d.press(None, "önce x"), "key")  # never a send
                self.assertEqual(d.state, "edit")

    def test_emptied_edit_and_cancel_end_in_idle(self):
        d, _ = reviewing()
        d.edited("x")
        d.edited("")
        self.assertEqual(d.state, "idle")
        d, _ = reviewing()
        d.edited("x")
        self.assertIsNone(d.cancel())  # Esc in edit: the user's text stays
        self.assertEqual(d.state, "idle")

    def test_esc_in_recording_and_review_gives_back_the_text(self):
        for before in ("", "önce"):
            d = dictate3.Dictate3(Clock())
            d.press(None, before)
            self.assertEqual((d.cancel(), d.state), (before, "idle"))
            d, _ = reviewing(before)
            self.assertEqual((d.cancel(), d.state), (before, "idle"))
            self.assertIsNone(d.cancel())  # idle: nothing to give back
        d = dictate3.Dictate3(Clock())
        d.press(None, "a")
        d.edited("ab")  # typed while recording: that is the text to give back
        self.assertEqual(d.cancel(), "ab")

    def test_press_while_transcribing_is_ignored_and_counted(self):
        d = dictate3.Dictate3(Clock())
        d.press(None, "")
        d.sync("transcribing")
        self.assertEqual(d.press("transcribing", ""), "ignore")
        self.assertEqual((d.state, d.ignored), ("transcribing", 1))

    def test_empty_draft_gives_the_note_and_no_send(self):
        for text in ("", "  \n\t"):
            d, _ = reviewing("")
            self.assertEqual(d.press(None, text), "empty")
            self.assertEqual((d.note, d.state), ("Gönderilecek metin yok", "review"))
            d.edited("y")
            self.assertEqual(d.note, "")

    def test_debounce_window_ignores_and_counts(self):
        d, clock = reviewing()
        clock.t -= 0.01  # 0.29 s after the insert
        self.assertEqual(d.press(None, "metin"), "ignore")
        self.assertEqual((d.state, d.ignored), ("review", 1))
        clock.t += 0.01
        self.assertEqual(d.press(None, "metin"), "send")

    def test_a_bad_clock_never_sends(self):
        for bad in HOSTILE_NUMBERS + ("x", None):
            with self.subTest(bad=bad):
                d, clock = reviewing()
                clock.t = bad
                if type(bad) in (int, float) and -1e15 < bad < 1e15 and not 0 <= bad - 100.0 < 0.3:
                    continue  # a sane reading outside the window may send
                self.assertEqual(d.press(None, "metin"), "ignore")
        d = dictate3.Dictate3(lambda: 1 / 0)
        d.press(None, "")
        d.inserted(0)
        self.assertEqual(d.press(None, "metin"), "ignore")

    def test_failure_or_another_control_ends_the_session(self):
        d = dictate3.Dictate3(Clock())
        d.press(None, "")
        d.sync(None)  # the flow failed or was cancelled: the dict notice shows it
        self.assertEqual(d.state, "idle")
        d, _ = reviewing()
        d.sync("listening")  # the button started a new dictation
        self.assertEqual(d.state, "idle")

    def test_a_draft_without_a_key_session_stays_idle(self):  # button and ring sessions never enter review
        d = dictate3.Dictate3(Clock())
        d.inserted(3)
        d.sync("transcribing")
        self.assertEqual(d.state, "idle")

    def test_hostile_inputs_never_raise(self):  # COMMON
        d = dictate3.Dictate3(Clock())

        def poke(v):
            got = d.press(v, v)
            self.assertTrue(got == "toggle" or type(got) is dictate3.Refused, got)
            d.sync(v)
            d.inserted(v)
            d.edited(v)
            d.caret(v, v)
            d.cancel()
        each(self, HOSTILE_TEXT, poke)
        self.assertEqual(d.press(3, "x"), dictate3.Refused("bad_input"))
        self.assertEqual(d.press(None, b"x"), dictate3.Refused("bad_input"))
        d.ignored = None  # a broken counter inside: still a typed refusal, never a raise
        self.assertEqual(d.press(3, "x"), dictate3.Refused("internal"))
        with self.assertRaises(Exception):
            dictate3.Refused("x").reason = "y"  # frozen


if __name__ == "__main__":
    unittest.main()
