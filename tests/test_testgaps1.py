"""TESTGAPS1: VP8L height decoding, phone title cleaning, player job reset."""

import unittest

from jarvis import image_header
from jarvis import talk_tg_in as tti
from jarvis.face import speak_player as sp
from tests.adversarial import HOSTILE_TEXT, each
from tests.test_face_speak_player import FakeAdapter
from tests.test_image_header import vp8l
from tests.test_talk_tg_card_in import Client, Core, box, press

HEAD = "Onaylandı (telefondan): "


class VP8LHeightTest(unittest.TestCase):  # T1
    def test_height_above_one_uses_the_shifted_field_plus_one(self):
        for width, height in ((5, 7), (16384, 3), (1, 16384), (16384, 16384), (2, 2)):
            with self.subTest(width=width, height=height):
                self.assertEqual(image_header.read_header(vp8l(width, height)),
                                 image_header.ImageHeader("webp", width, height))


class CardTitleCleanTest(unittest.TestCase):  # T2
    def shown(self, title):
        client = Client([press(7, "card-1:a")])
        box(client, Core(), decide=lambda req: ("approved", title, False)).take(10)
        return [m["text"] for m in client.sent("sendMessage")]

    def test_bidi_and_control_characters_become_spaces(self):
        self.assertEqual(self.shown("Plan\u202eX\x07Y\nZ\tW"), [HEAD + "Plan X Y Z W"])
        self.assertEqual(self.shown("\u2066\x1bPlan\u200f\x00"), [HEAD + "Plan"])

    def test_long_title_is_clipped_to_max_title(self):
        self.assertEqual(tti.MAX_TITLE, 200)
        self.assertEqual(self.shown("a" * 500), [HEAD + "a" * 200])
        self.assertEqual(self.shown("\u202e" + "b" * 300), [HEAD + "b" * 200])

    def test_all_bidi_or_control_title_is_held(self):
        for title in ("\u202e\u2066\u200f", "\u061c\u202a\u2069", "\x07\x1b\n\t", "\u202e \x00 \u2068"):
            with self.subTest(title=title):
                self.assertEqual(self.shown(title), [HEAD + tti.HELD])

    def test_hostile_titles_never_show_bidi_or_control(self):
        def check(value):
            for message in self.shown(value):
                self.assertTrue(message.startswith(HEAD), message)
                rest = message[len(HEAD):]
                self.assertLessEqual(len(rest), max(tti.MAX_TITLE, len(tti.HELD)))
                self.assertTrue(rest == tti.HELD or all(ch.isprintable() and ch not in tti._BIDI for ch in rest),
                                ascii(rest))
        each(self, tuple(t for t in HOSTILE_TEXT if type(t) is str), check)


class PlayerJobResetTest(unittest.TestCase):  # T3
    def test_new_job_while_buffering_resets_next(self):
        adapter = FakeAdapter()
        player = sp.Player(adapter)
        player.new_job("a")
        self.assertEqual(player.chunk_ready("a", 0), sp.PLAYING)
        self.assertEqual(player.chunk_done("a", 0), sp.BUFFERING)  # a now waits for chunk 1
        self.assertEqual(player.chunk_ready("a", 2), sp.BUFFERING)
        self.assertEqual(player.new_job("b"), sp.BUFFERING)
        self.assertEqual(player.chunk_ready("b", 1), sp.BUFFERING)  # never before chunk 0 of b
        self.assertEqual(adapter.plays(), [("a", 0)])
        self.assertEqual(player.chunk_ready("b", 0), sp.PLAYING)
        self.assertEqual(player.chunk_done("b", 0), sp.PLAYING)
        self.assertEqual(player.chunk_done("b", 1), sp.BUFFERING)  # a's ready chunk 2 is not b's
        self.assertEqual(adapter.plays(), [("a", 0), ("b", 0), ("b", 1)])

    def test_new_job_while_buffering_drops_old_ready_chunks(self):
        adapter = FakeAdapter()
        player = sp.Player(adapter)
        player.new_job("a")
        self.assertEqual(player.chunk_ready("a", 1), sp.BUFFERING)
        self.assertEqual(player.new_job("b"), sp.BUFFERING)
        self.assertEqual(player.chunk_ready("b", 1), sp.BUFFERING)
        self.assertEqual(adapter.plays(), [])
        self.assertEqual(player.chunk_ready("b", 0), sp.PLAYING)
        self.assertEqual(player.chunk_done("b", 0), sp.PLAYING)
        self.assertEqual(adapter.plays(), [("b", 0), ("b", 1)])

        adapter = FakeAdapter()
        player = sp.Player(adapter)
        player.new_job("a")
        player.chunk_ready("a", 1)
        player.new_job("b")
        self.assertEqual(player.chunk_ready("b", 0), sp.PLAYING)
        self.assertEqual(player.chunk_done("b", 0), sp.BUFFERING)  # a's chunk 1 never plays for b
        self.assertEqual(adapter.plays(), [("b", 0)])


if __name__ == "__main__":
    unittest.main()
