"""V2TGSILENT1: nothing the allowed user sends from the phone ends without a word (F2, F3, F6)."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from jarvis import talk_tg_in as tti
from jarvis import talk_tg_media_queue as mq
from jarvis import talk_tg_wire
from tests import test_talk_tg_wire as tw
from tests.test_talk_tg_in import CHAT, RESULTS, Client, Store, batch, text
from tests.test_talk_tg_media_in import FakePut, _close, document, msg, photo, voice

FWD = {"forward_origin": {"type": "user"}}
T0 = 1700000100


class Clock:
    """Injected clock: the test moves it, nothing sleeps."""

    def __init__(self):
        self.at = T0

    def now(self):
        return self.at


def inbox(*answers, repeat=None, put=None, store=None, lines=None, **ports):
    client, store, clock = Client(*answers, repeat=repeat), store or Store(), Clock()
    if lines is not None:
        ports["notice"] = lines.append
    box = tti.TgInbox(client, store, CHAT, clock, enabled=True, results=RESULTS, put=put, **ports)
    return box, client, store, clock


def audio(uid, key="audio", **kw):
    return msg(uid, key, {"file_id": "a%d" % uid, "duration": 3}, **kw)


class ForwardedTest(unittest.TestCase):  # F2, negatives first
    def test_a_forward_of_a_stranger_a_group_or_a_bot_gets_no_line(self):
        cases = (text(1, chat=CHAT + 1, **FWD), text(1, ctype="group", **FWD), voice(1, chat=CHAT + 1, **FWD),
                 voice(1, sender=CHAT + 1, **FWD), voice(1, ctype="group", **FWD))
        for update in cases:
            with self.subTest(update=update):
                lines, put = [], FakePut()
                box, _, store, _ = inbox(batch(update), put=put, lines=lines)
                self.assertEqual(box.take(10), [])
                self.assertEqual((lines, put.calls, store.offset), ([], [], 2))

    def test_without_a_notice_port_a_forward_is_only_counted(self):
        put = FakePut()
        box, _, store, _ = inbox(batch(voice(1, **FWD)), put=put)
        self.assertEqual(box.take(10), [])
        self.assertEqual((box.counts, put.calls, store.offset), ({"forwarded": 1}, [], 2))

    def test_a_failing_line_is_counted_and_never_raises(self):
        def notice(line):
            raise OSError("down")
        box, _, store, _ = inbox(batch(text(1, **FWD)), notice=notice)
        self.assertEqual(box.take(10), [])
        self.assertEqual((box.counts, store.offset), ({"forwarded": 1, "notice_failed": 1}, 2))

    def test_a_forwarded_voice_note_gets_one_line_and_no_turn(self):
        lines, put = [], FakePut()
        box, client, store, _ = inbox(batch(voice(1, **FWD)), put=put, lines=lines)
        self.assertEqual(box.take(10), [])
        self.assertEqual(lines, [tti.FORWARDED])
        self.assertEqual(tti.FORWARDED, "İletilen mesajı kendi sözün saymıyorum; içeriğini soruyla birlikte gönder.")
        self.assertEqual((put.calls, box.counts, store.offset), ([], {"forwarded": 1}, 2))
        self.assertEqual([method for method, _ in client.calls], ["getUpdates"])

    def test_a_forwarded_text_or_file_is_never_his_word(self):
        for update in (text(1, "evet", **FWD), document(1, "onayla", **FWD), photo(1, **FWD),
                       text(1, "evet", forward_from={"id": CHAT}), text(1, "evet", is_automatic_forward=True)):
            with self.subTest(update=update):
                lines, put = [], FakePut()
                box, _, store, _ = inbox(batch(update), put=put, lines=lines, wait=0)
                self.assertEqual(box.take(10), [])
                self.assertEqual((lines, put.calls, store.offset), ([tti.FORWARDED], [], 2))

    def test_a_forwarded_text_is_no_caption_for_a_waiting_file(self):
        lines, put = [], FakePut()
        box, _, store, _ = inbox(batch(photo(1), text(2, "bunu sil", **FWD)), put=put, lines=lines, wait=0)
        self.assertEqual(box.take(10), [])
        self.assertEqual([(uid, rec.caption) for uid, rec in put.calls], [(1, None)])
        self.assertEqual((lines, store.offset), ([tti.FORWARDED], 3))

    def test_a_redelivered_forward_gets_its_line_once(self):
        lines = []
        both = batch(text(1), voice(2, **FWD))
        box, _, store, _ = inbox(both, both, put=FakePut(), lines=lines)
        first = box.take(10)
        self.assertEqual([item["id"] for item in first], ["tg.1"])
        self.assertEqual(box.take(10), first)  # the unanswered text holds the offset: update 2 comes again
        self.assertEqual((lines, store.offset), ([tti.FORWARDED], 0))

    def test_a_forwarded_album_gets_its_line_once(self):  # V2TGSILENT1FIX2 F2
        album = [photo(1, media_group_id="77", **FWD), document(2, media_group_id="77", **FWD),
                 audio(3, media_group_id="77", **FWD)]
        lines, put = [], FakePut()
        box, _, store, _ = inbox(batch(*album), batch(photo(4, media_group_id="77", **FWD)), put=put, lines=lines)
        self.assertEqual(box.take(10), [])
        self.assertEqual((lines, box.counts), ([tti.FORWARDED], {"forwarded": 2, "invalid_update": 1}))
        self.assertEqual(box.take(10), [])  # a late file of the album in a later poll: still no second line
        self.assertEqual((lines, put.calls, store.offset), ([tti.FORWARDED], [], 5))

    def test_another_album_or_a_broken_album_id_gets_its_own_line(self):  # V2TGSILENT1FIX2 F2, negatives
        for ids, want in ((("77", "78"), 2), ((None, None), 2), (("7a", "7a"), 2), (("", ""), 2),
                          ((77, 77), 2), (("7" * 33, "7" * 33), 2), (("77", None), 2), (("٧٧", "٧٧"), 2)):
            with self.subTest(ids=ids):
                extra = [{} if gid is None else {"media_group_id": gid} for gid in ids]
                lines = []
                box, _, _, _ = inbox(batch(photo(1, **extra[0], **FWD), photo(2, **extra[1], **FWD)),
                                     put=FakePut(), lines=lines)
                box.take(10)
                self.assertEqual(lines, [tti.FORWARDED] * want)

    def test_only_the_last_albums_are_remembered(self):  # V2TGSILENT1FIX2 F2: the memory is bounded
        lines = []
        many = [photo(n, media_group_id=str(n), **FWD) for n in range(1, tti.GROUPS + 2)]
        box, _, _, _ = inbox(batch(*many), put=FakePut(), lines=lines)
        box.take(20)
        self.assertEqual((len(lines), box._groups), (tti.GROUPS + 1, [str(n) for n in range(2, tti.GROUPS + 2)]))
        self.assertEqual(tti.GROUPS, 8)

    def test_passed_updates_are_forgotten(self):
        lines = []
        box, _, store, _ = inbox(batch(voice(1, **FWD)), batch(audio(2)), batch(), put=FakePut(), lines=lines)
        box.take(10)
        box.take(10)
        box.take(10)
        self.assertEqual((store.offset, box._said, len(lines)), (3, set(), 2))


class UnsupportedTest(unittest.TestCase):  # F3, negatives first
    def test_a_stranger_a_group_a_bot_or_another_sender_gets_no_line(self):
        bot = audio(1)
        bot["message"]["from"]["is_bot"] = True
        nobody = audio(1)
        del nobody["message"]["from"]
        cases = {"chat": audio(1, chat=CHAT + 1, sender=CHAT + 1), "chat_only": audio(1, chat=CHAT + 1),
                 "group": audio(1, ctype="group"), "bot": bot, "sender": audio(1, sender=CHAT + 1),
                 "no_sender": nobody, "bool_chat": audio(1, chat=True, sender=True),
                 "no_message": {"update_id": 1, "message": 5},
                 "edited": {"update_id": 1, "edited_message": audio(1)["message"]}}
        for name, update in cases.items():
            with self.subTest(case=name):
                lines, put = [], FakePut()
                box, _, store, _ = inbox(batch(update), put=put, lines=lines)
                self.assertEqual(box.take(10), [])
                self.assertEqual((lines, put.calls, store.offset), ([], [], 2))

    def test_an_edited_audio_keeps_its_old_count(self):
        box, _, _, _ = inbox(batch({"update_id": 1, "edited_message": audio(1)["message"]}), lines=[])
        box.take(10)
        self.assertEqual(box.counts, {"edited": 1})

    def test_another_refused_message_kind_gets_no_line(self):
        lines = []
        box, _, store, _ = inbox(batch(msg(1, "sticker", {"file_id": "s"})), put=FakePut(), lines=lines)
        self.assertEqual(box.take(10), [])
        self.assertEqual((lines, box.counts, store.offset), ([], {"invalid_update": 1}, 2))

    def test_audio_video_and_round_video_get_one_fixed_line_and_no_download(self):
        for key in ("audio", "video", "video_note"):
            with self.subTest(kind=key):
                lines, put = [], FakePut()
                box, client, store, _ = inbox(batch(audio(1, key)), put=put, lines=lines)
                self.assertEqual(box.take(10), [])
                self.assertEqual(lines, [tti.UNSUPPORTED])
                self.assertEqual((put.calls, box.counts, store.offset), ([], {"invalid_update": 1}, 2))
                self.assertEqual([method for method, _ in client.calls], ["getUpdates"])  # nothing is downloaded

    def test_a_forwarded_audio_gets_the_forward_line(self):
        lines = []
        box, _, _, _ = inbox(batch(audio(1, **FWD)), put=FakePut(), lines=lines)
        box.take(10)
        self.assertEqual((lines, box.counts), ([tti.FORWARDED], {"invalid_update": 1}))

    def test_a_redelivered_audio_gets_its_line_once(self):
        lines = []
        both = batch(text(1), audio(2))
        box, _, _, _ = inbox(both, both, put=FakePut(), lines=lines)
        box.take(10)
        box.take(10)
        self.assertEqual(lines, [tti.UNSUPPORTED])

    def test_without_a_notice_port_audio_is_only_counted(self):
        box, _, store, _ = inbox(batch(audio(1)), put=FakePut())
        self.assertEqual(box.take(10), [])
        self.assertEqual((box.counts, store.offset), ({"invalid_update": 1}, 2))


class OrderTest(unittest.TestCase):  # F6, negatives first
    def test_without_a_valid_wait_nothing_changes(self):
        for wait in (None, True, -1, float("nan"), float("inf"), "5"):
            with self.subTest(wait=wait):
                put = FakePut()
                box, _, store, _ = inbox(batch(photo(1), text(2, "bak")), put=put, wait=wait)
                self.assertEqual([item["text"] for item in box.take(10)], ["bak"])
                self.assertEqual([(uid, rec.caption) for uid, rec in put.calls], [(1, None)])
                self.assertEqual(box.counts, {"photo": 1, "text": 1})

    def test_a_text_past_the_caption_cap_stays_its_own_turn(self):
        put, long = FakePut(), "a" * (tti.CAPTION_MAX + 1)
        box, _, _, _ = inbox(batch(document(1), text(2, long)), put=put, wait=5)
        self.assertEqual([item["text"] for item in box.take(10)], [long])
        self.assertEqual([(uid, rec.caption) for uid, rec in put.calls], [(1, None)])
        self.assertEqual(tti.CAPTION_MAX, 1024)

    def test_a_text_of_the_cap_length_is_the_caption(self):
        put, full = FakePut(), "a" * tti.CAPTION_MAX
        box, _, _, _ = inbox(batch(document(1), text(2, full)), put=put, wait=5)
        self.assertEqual(box.take(10), [])
        self.assertEqual([(uid, rec.caption) for uid, rec in put.calls], [(1, full)])

    def test_a_voice_note_or_a_captioned_file_never_waits(self):
        for first in (voice(1), photo(1, "kedi")):
            with self.subTest(first=first):
                put = FakePut()
                box, _, _, _ = inbox(batch(first, text(2, "bak")), put=put, wait=5)
                self.assertEqual([item["text"] for item in box.take(10)], ["bak"])
                self.assertEqual([uid for uid, _ in put.calls], [1])
                self.assertEqual(getattr(put.calls[0][1], "caption", None), None if "voice" in first["message"] else "kedi")

    def test_an_album_file_without_a_caption_never_waits(self):  # V2TGSILENT1FIX F8: its album waits instead
        put = FakePut()
        box, _, _, _ = inbox(batch(photo(1, media_group_id="77"), text(2, "bak")), put=put, wait=5)
        self.assertEqual([item["text"] for item in box.take(10)], ["bak"])
        self.assertEqual([(uid, rec.caption, rec.media_group_id) for uid, rec in put.calls], [(1, None, "77")])
        self.assertEqual(box.counts, {"photo": 1, "text": 1})

    def test_with_media_off_the_file_is_answered_at_once(self):
        lines = []
        box, _, store, _ = inbox(batch(photo(1)), lines=lines, wait=5)
        self.assertEqual(box.take(10), [])
        self.assertEqual((lines, box.counts, store.offset), ([tti.MEDIA_OFF], {"media_off": 1}, 2))

    def test_a_file_refused_for_good_leaves_the_text_its_turn(self):
        put = FakePut(mq.Refused("descriptor"))
        box, _, _, _ = inbox(batch(document(1), text(2, "özetle")), put=put, wait=5)
        self.assertEqual([item["text"] for item in box.take(10)], ["özetle"])
        self.assertEqual(box.counts, {"media_wait": 1, "media_refused": 1, "text": 1})

    def test_a_file_then_a_text_is_one_turn_in_send_order(self):
        queue = self.real_queue()
        box, _, store, _ = inbox(batch(document(1), text(2, "bunu özetle")), put=queue.put, wait=0)
        self.assertEqual(box.take(10), [])  # no text turn runs ahead of the file
        self.assertEqual(queue.get(1).descriptor.caption, "bunu özetle")
        self.assertEqual((box.counts, store.offset), ({"media_wait": 1, "document": 1, "caption": 1}, 3))

    def real_queue(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        queue = mq.MediaQueue(Path(tmp.name) / mq.QUEUE_NAME)
        self.addCleanup(_close, queue)
        return queue

    def test_a_text_after_a_file_queued_under_a_held_offset_gets_its_turn(self):  # V2TGSILENT1FIX2 F1
        queue, store = self.real_queue(), Store()
        early, late = batch(text(1, "A"), photo(2)), batch(text(1, "A"), photo(2), text(3, "B"))
        box, _, _, clock = inbox(early, early, late, late, put=queue.put, store=store, wait=5)
        self.assertEqual([item["text"] for item in box.take(10)], ["A"])
        clock.at = T0 + 5
        box.take(10)  # the wait is over: the file is queued alone, the unanswered A holds the offset
        self.assertEqual((queue.get(2).descriptor.caption, store.offset), (None, 0))
        self.assertEqual([item["id"] for item in box.take(10)], ["tg.1", "tg.3"])  # refetch, then B
        self.assertEqual([(item["id"], item["text"]) for item in box.take(10)], [("tg.1", "A"), ("tg.3", "B")])
        self.assertEqual(queue.get(2).descriptor.caption, None)
        self.assertTrue(box.ack(1))
        self.assertEqual(store.offset, 3)  # B is still owed: nothing passes it
        self.assertTrue(box.ack(3))
        self.assertEqual(store.offset, 4)
        again = inbox(batch(), put=queue.put, store=store, wait=5)[0]  # a restart: B is behind the offset
        self.assertEqual(again.take(10), [])

    def test_a_text_after_a_file_queued_before_a_failed_offset_save_gets_its_turn(self):  # V2TGSILENT1FIX2 F1
        queue, store = self.real_queue(), Store(fail=True)
        box, _, _, _ = inbox(batch(document(1)), batch(document(1), text(2, "özetle")), put=queue.put,
                             store=store, wait=0)
        self.assertEqual(box.take(10), [])
        self.assertEqual((queue.get(1).descriptor.caption, store.offset), (None, 0))
        store.fail = False
        self.assertEqual([(item["id"], item["text"]) for item in box.take(10)], [("tg.2", "özetle")])
        self.assertEqual((queue.get(1).descriptor.caption, store.offset), (None, 2))

    def test_a_restart_never_gives_a_caption_a_second_turn_or_loses_a_text(self):  # V2TGSILENT1FIX2 F1
        both = batch(document(1), text(2, "özetle"))
        for first, want in ((document(1), [("tg.2", "özetle")]), (document(1, "özetle"), []),
                            (document(1, "başka"), [("tg.2", "özetle")])):
            with self.subTest(first=first["message"].get("caption")):
                queue, store = self.real_queue(), Store()
                rec = tti.wire.parse_update(tti.json.dumps(first).encode("utf-8"), {CHAT})
                self.assertEqual(queue.put(1, rec).update_id, 1)  # queued by the run before, offset not saved
                box = inbox(both, both, put=queue.put, store=store, wait=5)[0]
                self.assertEqual([(item["id"], item["text"]) for item in box.take(10)], want)
                self.assertEqual([(item["id"], item["text"]) for item in box.take(10)], want)  # same id: one turn
                self.assertEqual(queue.get(1).descriptor.caption, first["message"].get("caption"))

    def test_an_entry_that_does_not_hold_the_text_leaves_it_its_turn(self):  # V2TGSILENT1FIX2 F1, odd answers
        other = tti.wire.parse_update(tti.json.dumps(document(1, "başka")).encode("utf-8"), {CHAT})
        for name, entry in (("no_descriptor", mq.Entry(1, "document", "queued", None)),
                            ("other_caption", mq.Entry(1, "document", "queued", other)),
                            ("bytes_caption", mq.Entry(1, "document", "queued", mock.Mock(caption="özetle".encode()))),
                            ("bare", mock.Mock(spec=["update_id"], update_id=1))):
            with self.subTest(case=name):
                box, _, store, _ = inbox(batch(document(1), text(2, "özetle")), put=FakePut(entry), wait=5)
                self.assertEqual([item["text"] for item in box.take(10)], ["özetle"])
                self.assertEqual((box.counts, store.offset), ({"media_wait": 1, "document": 1, "text": 1}, 2))

    def test_two_files_keep_their_order_and_the_text_joins_the_last(self):
        put = FakePut()
        box, _, store, _ = inbox(batch(photo(1), document(2), voice(3), photo(4), text(5, "bak")), put=put, wait=5)
        self.assertEqual(box.take(10), [])
        self.assertEqual([(uid, getattr(rec, "caption", None)) for uid, rec in put.calls],
                         [(1, None), (2, None), (3, None), (4, "bak")])
        self.assertEqual(store.offset, 6)

    def test_a_lone_file_waits_then_takes_the_text_of_a_later_poll(self):
        put = FakePut()
        box, _, store, clock = inbox(batch(photo(1)), batch(photo(1)), batch(photo(1), text(2, "bak")), put=put, wait=5)
        self.assertEqual(box.take(10), [])
        self.assertEqual((put.calls, store.offset, box.counts), ([], 0, {"media_wait": 1}))
        clock.at = T0 + 4
        self.assertEqual(box.take(10), [])
        self.assertEqual((put.calls, store.offset), ([], 0))
        self.assertEqual(box.take(10), [])  # the text is there inside the wait: it is the caption
        self.assertEqual([(uid, rec.caption) for uid, rec in put.calls], [(1, "bak")])
        self.assertEqual(store.offset, 3)

    def test_a_text_of_a_poll_after_the_wait_is_its_own_turn(self):  # PK6TGIN1 row 01: a new message
        put = FakePut()
        box, _, store, clock = inbox(batch(photo(1)), batch(photo(1), text(2, "bak")), put=put, wait=5)
        self.assertEqual(box.take(10), [])
        self.assertEqual((put.calls, store.offset, box.counts), ([], 0, {"media_wait": 1}))
        clock.at = T0 + 60
        self.assertEqual([(item["id"], item["text"]) for item in box.take(10)], [("tg.2", "bak")])
        self.assertEqual([(uid, rec.caption) for uid, rec in put.calls], [(1, None)])
        self.assertEqual(store.offset, 2)  # the text is still owed
        self.assertTrue(box.ack(2))
        self.assertEqual(store.offset, 3)

    def test_a_lone_file_goes_alone_after_the_wait(self):
        put = FakePut()
        box, _, store, clock = inbox(repeat=batch(document(1)), put=put, wait=5)
        box.take(10)
        clock.at = T0 + 5
        self.assertEqual(box.take(10), [])
        self.assertEqual([(uid, rec.caption) for uid, rec in put.calls], [(1, None)])
        self.assertEqual((store.offset, box._seen), (2, {1: T0}))
        box.take(10)
        self.assertEqual(box._seen, {})  # forgotten once the offset passed it

    def test_a_clock_that_went_back_never_holds_a_file_for_ever(self):
        put = FakePut()
        box, _, store, clock = inbox(repeat=batch(document(1)), put=put, wait=5)
        box.take(10)
        clock.at = T0 - 100
        box.take(10)
        self.assertEqual(([uid for uid, _ in put.calls], store.offset), ([1], 2))

    def test_wait_zero_puts_a_lone_file_at_once(self):
        put = FakePut()
        box, _, store, _ = inbox(batch(photo(1)), put=put, wait=0)
        box.take(10)
        self.assertEqual(([uid for uid, _ in put.calls], store.offset), ([1], 2))

    def test_a_held_put_brings_file_and_text_again_as_one_turn(self):
        put, both = FakePut(mq.Refused("queue_full")), batch(document(1), text(2, "özetle"))
        box, _, store, _ = inbox(both, both, put=put, wait=0)
        self.assertEqual(box.take(10), [])
        self.assertEqual((store.offset, box.counts), (0, {"media_wait": 1, "media_held": 1, "caption": 1}))
        self.assertEqual(box.take(10), [])
        self.assertEqual([(uid, rec.caption) for uid, rec in put.calls], [(1, "özetle"), (1, "özetle")])
        self.assertEqual(store.offset, 3)

    def test_a_held_file_without_text_holds_the_offset(self):
        put = FakePut(mq.Refused("queue_full"))
        box, _, store, _ = inbox(batch(document(1)), put=put, wait=0)
        box.take(10)
        self.assertEqual((store.offset, box.counts), (0, {"media_wait": 1, "media_held": 1}))


class WiringTest(tw.Base):
    def test_the_wiring_passes_the_one_five_second_constant(self):
        seen, real = [], tti.TgInbox

        def spy(*args, **kw):
            seen.append(kw.get("wait"))
            return real(*args, **kw)
        with mock.patch.object(talk_tg_wire.talk_tg_in, "TgInbox", spy):
            got, _ = self.build()
        self.assertIs(type(got), dict)
        self.assertEqual((seen, tti.CAPTION_WAIT), ([5], 5))


if __name__ == "__main__":
    unittest.main()
