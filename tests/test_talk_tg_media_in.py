"""TGMEDIAIN1: phone voice, photo and document updates go to the media queue before the offset passes them."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from jarvis import talk_tg_in as tti
from jarvis import talk_tg_media_queue as mq
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each
from tests import test_talk_tg_card_in as cin
from tests.test_talk_tg_in import CHAT, RESULTS, Client, Clock, PcRaw, Store, batch, pc_item, text


def msg(uid, key, value, chat=CHAT, sender=CHAT, ctype="private", **extra):
    body = {"message_id": uid, "date": 1700000000, "chat": {"id": chat, "type": ctype},
            "from": {"id": sender, "is_bot": False}, key: value}
    body.update(extra)
    return {"update_id": uid, "message": body}


def voice(uid, **kw):
    return msg(uid, "voice", {"file_id": "v%d" % uid, "duration": 3}, **kw)


def photo(uid, caption=None, **kw):
    extra = {} if caption is None else {"caption": caption}
    return msg(uid, "photo", [{"file_id": "p%d" % uid, "width": 2, "height": 2}], **extra, **kw)


def document(uid, caption=None, **kw):
    extra = {} if caption is None else {"caption": caption}
    return msg(uid, "document", {"file_id": "d%d" % uid, "mime_type": "application/pdf"}, **extra, **kw)


def _close(queue):
    # main's MediaQueue has no close(); TGMEDIALOCK1's holds a lock file until close() (WinError 32 on cleanup)
    close = getattr(queue, "close", None)
    if callable(close):
        close()


class FakePut:
    """put that answers from a script: an Entry-like object, a refusal, junk or a raise."""

    def __init__(self, *answers, repeat="ok"):
        self.answers, self.repeat, self.calls = list(answers), repeat, []

    def __call__(self, uid, rec):
        self.calls.append((uid, rec))
        got = self.answers.pop(0) if self.answers else self.repeat
        if isinstance(got, BaseException):
            raise got
        return SimpleNamespace(update_id=uid, descriptor=rec) if got == "ok" else got  # as a new queue entry


def inbox(*answers, repeat=None, put=None, store=None, **ports):
    client, store = Client(*answers, repeat=repeat), store or Store()
    box = tti.TgInbox(client, store, CHAT, Clock(), enabled=True, results=RESULTS, put=put, **ports)
    return box, client, store


class QueueTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.queue = mq.MediaQueue(Path(tmp.name) / mq.QUEUE_NAME)
        self.addCleanup(_close, self.queue)  # LIFO: closes the queue before tmp.cleanup

    def test_voice_photo_document_are_queued_then_passed(self):
        box, _, store = inbox(batch(voice(1), photo(2), document(3)), put=self.queue.put)
        self.assertEqual(box.take(10), [])
        self.assertEqual(store.offset, 4)
        self.assertEqual(box.counts, {"voice": 1, "photo": 1, "document": 1})
        for uid, kind in ((1, "voice"), (2, "photo"), (3, "document")):
            entry = self.queue.get(uid)
            self.assertEqual((entry.update_id, entry.kind, entry.state), (uid, kind, "queued"))

    def test_captions_travel_in_the_descriptor(self):
        box, _, store = inbox(batch(photo(1, "kedi"), document(2, "")), put=self.queue.put)
        box.take(10)
        self.assertEqual(store.offset, 3)
        self.assertEqual(self.queue.get(1).descriptor.caption, "kedi")
        self.assertEqual(self.queue.get(2).descriptor.caption, "")

    def test_the_same_update_again_gives_one_entry(self):
        for _ in range(2):  # a lost offset: Telegram sends the update again to a fresh inbox
            box, _, store = inbox(batch(voice(7)), put=self.queue.put)
            box.take(10)
            self.assertEqual((store.offset, box.counts), (8, {"voice": 1}))
        self.assertEqual([e.update_id for e in self.queue.pending(10)], [7])

    def test_a_full_queue_holds_the_offset_and_the_retry_passes(self):
        for uid in range(1000, 1000 + mq.MAX_OPEN):
            rec = tti.wire.VoiceNote(CHAT, uid, 1700000000, "f", 1, None)
            self.assertEqual(self.queue.put(uid, rec).state, "queued")
        box, client, store = inbox(batch(text(1), voice(2), text(3)), batch(voice(2), text(3)),
                                   put=self.queue.put)
        self.assertEqual([i["id"] for i in box.take(10)], ["tg.1", "tg.3"])
        self.assertEqual((box.counts["media_held"], self.queue.get(2)), (1, mq.Refused("unknown")))
        self.assertTrue(box.ack(1))
        self.assertEqual(store.offset, 2)  # earlier text passes, the held voice stops it
        self.assertFalse(box.ack(2))  # a held media update is never ackable
        self.assertFalse(box.ack(3))
        self.assertEqual(store.offset, 2)
        self.queue.move(1000, "failed", reason="x")  # one slot frees
        self.assertEqual([i["id"] for i in box.take(10)], ["tg.3"])
        self.assertEqual(client.calls[-1][1]["offset"], 2)
        self.assertEqual((self.queue.get(2).state, store.offset), ("queued", 3))
        self.assertTrue(box.ack(3))
        self.assertEqual(store.offset, 4)

    def test_hostile_captions_never_raise_and_never_pin_the_offset(self):
        def check(caption):
            box, _, store = inbox(batch(photo(5, caption)), put=self.queue.put)
            self.assertEqual(box.take(4), [])
            self.assertEqual(store.offset, 6)
        each(self, (*HOSTILE_TEXT, "x" * 5000, "a\x00b"), check)


class HeldTest(unittest.TestCase):
    def test_a_failing_put_keeps_the_offset_and_raises_nothing(self):
        answers = (mq.Refused("queue_full"), mq.Refused("write_failed"), mq.Refused("file_changed"),
                   mq.Refused("internal"), OSError("disk"), None, "ok?", SimpleNamespace(update_id=99),
                   SimpleNamespace(update_id=4.0), *HOSTILE_NUMBERS)  # 4.0 == 4: the type guard holds it
        def check(answer):
            put = FakePut(answer)
            box, client, store = inbox(batch(voice(4)), batch(voice(4)), put=put)
            self.assertEqual(box.take(4), [])
            self.assertEqual((store.offset, box.counts), (0, {"media_held": 1}))
            box.take(4)  # retried on the next take
            self.assertEqual(client.calls[1][1]["offset"], 0)
            self.assertEqual((store.offset, len(put.calls)), (5, 2))
        each(self, answers, check)

    def test_a_refusal_no_retry_can_change_is_consumed(self):
        for reason in ("descriptor", "update_id", "too_long"):
            with self.subTest(reason=reason):
                box, _, store = inbox(batch(voice(4), text(5)), put=FakePut(mq.Refused(reason)))
                self.assertEqual([i["id"] for i in box.take(4)], ["tg.5"])
                self.assertEqual((store.offset, box.counts["media_refused"]), (5, 1))

    def test_a_button_and_a_held_voice_in_one_take(self):
        core = cin.Core()
        both = [voice(1), cin.press(2, core.card() + ":a")]
        store = Store()
        box = cin.box(cin.Client(both, both), core, store, put=FakePut(mq.Refused("queue_full")))
        self.assertEqual(box.take(4), [])
        self.assertEqual((box.counts, core.decisions, store.offset),
                         ({"media_held": 1, "button_approved": 1}, 1, 0))  # the press is not blocked
        box.take(4)  # the held voice brings the press again: no second decision
        self.assertEqual((box.counts["voice"], box.counts["button_repeat"], core.decisions, store.offset),
                         (1, 1, 1, 3))


class SenderTest(unittest.TestCase):
    def test_media_not_from_the_allowed_user_is_not_queued(self):
        cases = {
            "chat_not_allowed": voice(1, chat=99, sender=99),
            "forwarded": photo(1, forward_origin={"type": "user"}),
            "bot": msg(1, "voice", {"file_id": "f", "duration": 1}, **{"from": {"id": CHAT, "is_bot": True}}),
            "sender": document(1, sender=77),
            "group": voice(1, ctype="group"),
        }
        for kind, update in cases.items():
            with self.subTest(kind=kind):
                put = FakePut()
                box, _, store = inbox(batch(update), put=put)
                box.take(4)
                self.assertEqual((put.calls, box.counts, store.offset), ([], {kind: 1}, 2))

    def test_unsupported_kinds_are_consumed_not_queued(self):
        for key, value in (("sticker", {"file_id": "s"}), ("video", {"file_id": "v"}),
                           ("location", {"latitude": 1.0, "longitude": 2.0})):
            with self.subTest(key=key):
                put = FakePut()
                box, _, store = inbox(batch(msg(1, key, value)), put=put)
                box.take(4)
                self.assertEqual((put.calls, store.offset), ([], 2))
                self.assertEqual(box.counts, {"invalid_update": 1})


class MergedTest(unittest.TestCase):
    def test_a_failing_queue_does_not_block_pc_items(self):
        box, _, store = inbox(repeat=batch(voice(1)), put=FakePut(repeat=OSError("disk")))
        merged = tti.MergedInbox(PcRaw(pc_item("p1"), pc_item("p2")), box)
        got = merged.take(4)
        self.assertEqual([i["id"] for i in got], ["p1", "p2"])
        self.assertEqual(store.offset, 0)


if __name__ == "__main__":
    unittest.main()
