"""FUTGFMT1: whole replies to the phone, from the reply line to what Telegram is asked to send.

Real: talk_tg_out.step/resend/status, the phone filter, tg_format, telegram_out.build_request, the pictures port,
md_blocks, tg_render (its child process too) and the delivery log on disk. Fake: Telegram, the clock."""
import json
import struct
import tempfile
import threading
import unittest
from pathlib import Path

from jarvis import talk_tg_out, talk_tg_wire
from jarvis.face import local_service, md_blocks, tg_render
from jarvis.talk_redact import redact
from jarvis.telegram_client import ALLOWED_METHODS, Ok, Refused
from tests.test_talk_tg_out import Clock, S, reply
from tests.test_talk_tg_wire import no_socket

TABLE = "| Ad | Adet |\n| --- | --- |\n| Çay | 3 |\n| İğne | 12 |"
TABLE_SHOWN = "Ad    Adet\n----  ----\nÇay   3\nİğne  12"
WIDE = ("| Ad | Açıklama | Üçüncü sütun | Dördüncü | Beşinci |\n| --- | --- | --- | --- | --- |\n"
        "| Çay | sabah içilen | İğne | 4 | 5 |\n| Şeker | az | Ğ | 1 | 2 |")
CHART = "```chart\n" + json.dumps({
    "type": "bar", "title": "Şubat gider dağılımı", "labels": ["Çay", "Ğ-İş", "Iğdır", "Öğle"],
    "series": [{"name": "Gider", "values": [1, 2.5, 3, 4]}]}, ensure_ascii=False) + "\n```"


class Telegram:
    """The edge of the network: keeps each message and picture; die=True stops the process inside the send."""

    def __init__(self, die=False):
        self.die, self.messages, self.pictures = die, [], []

    def call(self, method, body):
        if method not in ALLOWED_METHODS:  # as the real client: nothing leaves
            return Refused("method_not_allowed")
        self.messages.append(body)
        if self.die:
            raise KeyboardInterrupt
        return Ok({})

    def upload(self, _method, _chat_id, path, _name):
        self.pictures.append(Path(path).read_bytes())
        return Ok({})


def shown(body):
    """[(kind, the words it covers)] as the phone draws it: offsets are UTF-16 units."""
    raw = body["text"].encode("utf-16-le")
    return [(e["type"], raw[e["offset"] * 2:(e["offset"] + e["length"]) * 2].decode("utf-16-le"))
            for e in body.get("entities", ())]


class FirstUseTest(unittest.TestCase):
    def setUp(self):
        no_socket(self)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.telegram = Telegram()
        self.drawn = []

    def draw(self, block):
        self.drawn.append(tg_render.render(block, timeout_s=60.0))  # the longest limit: a busy test machine
        return self.drawn[-1]

    def send(self, text):
        """Send text as one reply; the bodies Telegram got."""
        pictures = talk_tg_wire.Pictures(self.telegram, redact, lambda: self.folder, threading.Event(),
                                         parse=md_blocks.parse, render=self.draw)
        got = talk_tg_out.step([reply(1, text)], self.log(), self.telegram, Clock(), S, redact=redact,
                               pictures=pictures)
        self.assertEqual(got.outcomes, (("reply:r1", "sent"),))
        self.assertEqual(list(self.folder.glob("*.png")), [])
        return self.telegram.messages

    def log(self):
        return local_service.KeyedFile(self.folder / "delivery.jsonl")

    def picture_sizes(self):
        for png in self.telegram.pictures:
            self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
        return [struct.unpack(">II", png[16:24]) for png in self.telegram.pictures]

    def test_short_reply_arrives_with_bold_italic_and_code(self):
        [body] = self.send("**Merhaba** 😀, *iyi* günler: `x=1`")
        self.assertEqual(body["text"], "Merhaba 😀, iyi günler: x=1")
        self.assertEqual(shown(body), [("bold", "Merhaba"), ("italic", "iyi"), ("code", "x=1")])

    def test_long_reply_with_list_code_and_table_arrives_formatted(self):
        [body] = self.send("**Özet**\n\n- **bir** madde\n- `iki` madde\n- üç\n\n```python\nprint('ş')\n```\n\n"
                           + TABLE + "\n\nson")
        self.assertEqual(body["text"], "Özet\n\n- bir madde\n- iki madde\n- üç\n\nprint('ş')\n\n"
                         + TABLE_SHOWN + "\n\nson")
        self.assertEqual(shown(body), [("bold", "Özet"), ("bold", "bir"), ("code", "iki"), ("pre", "print('ş')"),
                                       ("pre", TABLE_SHOWN)])

    def test_wide_table_arrives_as_a_picture(self):
        [body] = self.send("Liste:\n\n" + WIDE + "\n\nbitti")
        self.assertEqual(body["text"], "Liste:\n\n[tablo: yukarıda, 1. resim]\n\nbitti")
        [(width, height)] = self.picture_sizes()
        self.assertEqual(width, tg_render.WIDTH)
        self.assertLessEqual(height, tg_render.MAX_HEIGHT)

    def test_chart_with_turkish_labels_arrives_as_a_picture(self):
        [body] = self.send("**Şubat**\n\n" + CHART + "\n\nbitti")
        self.assertEqual(body["text"], "Şubat\n\n[grafik: yukarıda, 1. resim]\n\nbitti")
        self.assertEqual(self.picture_sizes(), [(tg_render.WIDTH, tg_render.CHART_HEIGHT)])

    def test_reply_cut_in_two_keeps_every_bold_item_and_the_table_after_them(self):
        text = "\n".join(f"- **kalem {n}** " + "açık " * 8 for n in range(110)) + "\n\n" + TABLE
        first, second = self.send(text)
        self.assertTrue(first["text"].startswith("(1/2) ") and second["text"].startswith("(2/2) "))
        for body in (first, second):
            self.assertNotIn("**", body["text"])
            self.assertLessEqual(len(body["entities"]), 100)
        self.assertEqual(shown(first) + shown(second),
                         [("bold", f"kalem {n}") for n in range(110)] + [("pre", TABLE_SHOWN)])

    def test_restart_during_a_send_never_repeats_the_reply_by_itself(self):
        lines = [reply(1, "**bir**")]
        dying = Telegram(die=True)
        with self.assertRaises(KeyboardInterrupt):
            talk_tg_out.step(lines, self.log(), dying, Clock(), S, redact=redact)
        self.assertEqual(len(dying.messages), 1)
        # a new process: only the file is left
        got = talk_tg_out.step(lines, self.log(), self.telegram, Clock(), S, redact=redact)
        self.assertEqual((got.outcomes, self.telegram.messages), ((), []))
        self.assertEqual(talk_tg_out.status("reply:r1", self.log()), "unknown")  # the PC offers to send it again
        got = talk_tg_out.resend("reply:r1", lines, self.log(), self.telegram, Clock(), S, redact=redact)
        self.assertEqual(got.outcomes, (("reply:r1", "sent"),))
        self.assertEqual([shown(body) for body in self.telegram.messages], [[("bold", "bir")]])
        self.assertEqual(talk_tg_out.status("reply:r1", self.log()), "sent")


if __name__ == "__main__":
    unittest.main()
