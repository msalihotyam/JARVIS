"""FUTGMED1B: whole journeys of phone media, from getUpdates to the taken inbox item, through the real modules.

Built as talk_tg_wire._build builds them: TelegramClient -> TgInbox -> MediaQueue -> Worker -> MediaSource, with a real
AttachIndex. Only the HTTPS transport, the speech engine and the clock are fakes; every file is in a temp folder."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

from jarvis import talk_attach_index, talk_tg_in, telegram_client
from jarvis import talk_tg_media_work as work
from jarvis.talk_tg_media_queue import MediaQueue
from jarvis.talk_tg_wire import MEDIA_TAKEN_NAME, OFFSET_NAME, QUEUE_NAME, OffsetFile
from tests.test_talk_attach import office
from tests.test_talk_attach_index import Clock
from tests.test_talk_tg_wire import no_socket
from tests.test_tg_media_index import PNG

CHAT = 7
TOKEN = "123456:" + "A" * 35
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


class Reply:
    """One HTTPS answer: status, headers and a capped read."""

    def __init__(self, body):
        self.status, self.headers, self.body = 200, {"Content-Length": str(len(body))}, body

    def read(self, n):
        out, self.body = self.body[:n], self.body[n:]
        return out


class Phone:
    """api.telegram.org as the transport sees it: updates from the asked offset on, getFile, download, sendMessage."""

    def __init__(self):
        self.updates, self.files, self.lines, self.fetched, self.down = [], {}, [], [], False

    def send(self, uid, payload=b"", **media):
        """Salih sends one message; payload is what its file_id downloads."""
        self.updates.append({"update_id": uid, "message": {
            "message_id": uid, "date": 1700000000, "from": {"id": CHAT, "is_bot": False, "first_name": "S"},
            "chat": {"id": CHAT, "type": "private"}, **media}})
        self.files["f%d" % uid] = payload

    def photo(self, uid, payload=PNG, **more):
        self.send(uid, payload, photo=[
            {"file_id": "small", "file_unique_id": "s", "width": 1, "height": 1, "file_size": 1},
            {"file_id": "f%d" % uid, "file_unique_id": "u", "width": 2, "height": 2, "file_size": len(payload)}], **more)

    def document(self, uid, payload, mime, name, size=None, **more):
        self.send(uid, payload, document={"file_id": "f%d" % uid, "file_unique_id": "u", "file_name": name,
                                          "mime_type": mime, "file_size": len(payload) if size is None else size}, **more)

    def voice(self, uid, seconds=3):
        self.send(uid, b"OggS-voice", voice={"file_id": "f%d" % uid, "file_unique_id": "u", "duration": seconds,
                                             "mime_type": "audio/ogg", "file_size": 10})

    def __call__(self, request, timeout):
        tail = request.full_url.split("/")
        if tail[3] == "file":
            self.fetched.append(tail[-1])
            if self.down:
                raise OSError("connection reset")
            return Reply(self.files[tail[-1]])
        body = json.loads(request.data)
        if tail[-1] == "getUpdates":
            got = [u for u in self.updates if u["update_id"] >= body.get("offset", 0)]
        elif tail[-1] == "getFile":
            got = {"file_id": body["file_id"], "file_path": "docs/" + body["file_id"],
                   "file_size": len(self.files[body["file_id"]])}
        else:
            self.lines.append(body["text"])
            got = {"message_id": 1}
        return Reply(json.dumps({"ok": True, "result": got}).encode())


class Engine:
    """The speech engine: a job's text is ready `after` seconds on the test clock."""

    def __init__(self, clock, text="yarın saat üçte ara", after=0):
        self.clock, self.text, self.after, self.jobs = clock, text, after, {}
        self.limit = 130  # talk_stt: a cold load, or twice the audio it measured

    def submit(self, audio, source="pc"):
        self.jobs["%032x" % len(self.jobs)] = self.clock.now + self.after
        return "%032x" % (len(self.jobs) - 1)

    def result(self, job):
        ready = self.clock.now >= self.jobs[job]
        return NS(status="done" if ready else "pending", text=self.text if ready else None, reason=None)

    def engine_limit(self, job):
        return self.limit

    def forget(self, job):
        pass


class Seconds:
    """A monotonic clock; every read is one second later."""

    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        self.now += 1
        return self.now


class Base(unittest.TestCase):
    def setUp(self):
        no_socket(self)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / "talk" / "state"
        self.state.mkdir(parents=True)
        self.store = self.root / "data" / "talk_attachments"
        self.store.mkdir(parents=True)
        self.phone, self.clock, self.engine, self.queue = Phone(), Seconds(), None, None
        self.addCleanup(self.stop)
        self.start()

    def stop(self):
        if self.queue is not None:
            work.shut(self.worker, self.offset, self.media, self.queue)
            self.queue = None

    def start(self):
        """One service start over what is on disk, in _build's order and with its values."""
        self.stop()
        self.tg = telegram_client.TelegramClient(lambda: TOKEN, CHAT, transport=self.phone, store_root=self.store)
        self.offset = OffsetFile(self.state / OFFSET_NAME)
        self.queue = MediaQueue(self.state / QUEUE_NAME, taken=lambda uid: self.media.taken(uid))
        self.index = talk_attach_index.AttachIndex(self.store, self.state / "attachments.jsonl", Clock())
        self.worker = work.Worker(
            self.queue, self.tg, self.root, self.say, self.engine, clock=self.clock, poll=0, attach=self.index,
            is_ok=lambda r: type(r) is telegram_client.Ok, plan=telegram_client.plan_download,
            is_plan=lambda p: type(p) is telegram_client.DownloadPlan)
        self.media = work.MediaSource(self.queue, OffsetFile(self.state / MEDIA_TAKEN_NAME), stopped=self.worker.stopped)
        self.inbox = talk_tg_in.TgInbox(
            self.tg, self.offset, CHAT, NS(now=lambda: 1700000005), enabled=True, put=self.queue.put, stuck=self.worker.blocked,
            notice=self.say, results=(telegram_client.Ok, telegram_client.Refused, telegram_client.Failed))

    def say(self, line):
        if type(self.tg.call("sendMessage", {"chat_id": CHAT, "text": line})) is not telegram_client.Ok:
            raise RuntimeError("send failed")

    def intake(self):
        self.assertEqual(self.inbox.take(10), [])  # media never comes out as a text message

    def work_all(self):
        while self.worker.step():
            pass

    def hand_over(self):
        """What the talk core gets: every offered text, each acked."""
        items = self.media.take(10)
        for item in items:
            self.assertIs(self.media.ack(item["id"]), True)
        return [i["text"] for i in items]

    def journey(self):
        self.intake()
        self.work_all()
        return self.hand_over()

    def stored(self):
        folder = self.root / "data" / "tg_media"
        return {p.name: p.read_bytes() for p in folder.iterdir()} if folder.is_dir() else {}


class GoodWayTest(Base):
    def test_a_photo_with_a_question_reaches_the_talk_once_with_its_picture(self):
        self.phone.photo(41, caption="bu ne?")
        self.assertEqual(self.journey(), ["[fotoğraf: 41.jpg, 45 B]\nbu ne?"])
        self.assertEqual(self.stored(), {"41.jpg": PNG})
        self.assertEqual([r.kind for r in self.index.for_entry("in:pc:tg.41")], ["png"])
        self.assertEqual((self.phone.lines, self.phone.fetched), ([], ["f41"]))
        self.assertEqual(self.journey(), [])  # nothing comes twice

    def test_a_pdf_and_an_xlsx_arrive_whole_under_their_own_ending(self):
        self.phone.document(1, b"%PDF-1.7 fatura", "application/pdf", "fatura.pdf", caption="özetle")
        table = office("xlsx")  # a real workbook: one the attachment store cannot take now gets the file line
        self.phone.document(2, table, XLSX, "tablo.xlsx")
        self.assertEqual(self.journey(), ["[dosya: 1_fatura.pdf, 15 B]\nözetle", "[dosya: 2_tablo.xlsx, %d B]" % len(table)])
        self.assertEqual(self.stored(), {"1_fatura.pdf": b"%PDF-1.7 fatura", "2_tablo.xlsx": table})
        self.assertEqual([[r.name for r in self.index.for_entry("in:pc:tg.%d" % n)] for n in (1, 2)],
                         [["fatura.pdf"], ["tablo.xlsx"]])
        self.assertEqual(self.phone.lines, [])

    def test_two_files_in_one_message_are_one_item_with_both_files_and_the_caption(self):
        """Telegram sends an album as one update per file, the caption on the first; the album is one turn (V2TGSILENT1FIX)."""
        self.phone.document(5, b"%PDF-1.7 a", "application/pdf", "a.pdf", media_group_id="9", caption="karşılaştır")
        self.phone.document(6, b"%PDF-1.7 b", "application/pdf", "b.pdf", media_group_id="9")
        self.assertEqual(self.journey(), ["[dosya: 5_a.pdf, 10 B]\nkarşılaştır\n[dosya: 6_b.pdf, 10 B]"])
        self.assertEqual(self.stored(), {"5_a.pdf": b"%PDF-1.7 a", "6_b.pdf": b"%PDF-1.7 b"})
        self.assertEqual([[r.name for r in self.index.for_entry("in:pc:tg.%d" % n)] for n in (5, 6)], [["a.pdf", "b.pdf"], []])
        self.assertEqual(self.phone.lines, [])

    def test_the_same_photo_sent_twice_is_two_turns_each_with_its_picture(self):
        self.phone.photo(1)
        self.phone.photo(2)
        self.assertEqual(self.journey(), ["[fotoğraf: 1.jpg, 45 B]", "[fotoğraf: 2.jpg, 45 B]"])
        self.assertEqual([len(self.index.for_entry("in:pc:tg.%d" % n)) for n in (1, 2)], [1, 1])


class RefusedFileTest(Base):
    def test_a_file_above_the_limit_says_so_and_the_question_with_it_is_kept(self):
        self.phone.document(1, b"", "application/pdf", "buyuk.pdf", size=work.FILE_MAX + 1, caption="kaç sayfa?")
        self.assertEqual(self.journey(), [work.FILE_FAIL + "\nkaç sayfa?"])
        self.assertEqual((self.phone.lines, self.phone.fetched, self.stored()), ([work.SIZE_LINE], [], {}))

    def test_a_photo_the_network_loses_says_so_and_the_question_with_it_is_kept(self):
        self.phone.photo(1, caption="bu ne?")
        self.phone.photo(2)
        self.phone.down = True
        self.assertEqual(self.journey(), [work.FILE_FAIL + "\nbu ne?", work.FILE_FAIL])
        self.assertEqual((self.phone.lines, self.stored()), ([work.FILE_LINE] * 2, {}))
        self.phone.down = False
        self.phone.photo(3)
        self.assertEqual(self.journey(), ["[fotoğraf: 3.jpg, 45 B]"])  # the next one goes through

    def test_a_refused_file_with_a_very_long_question_still_fits_one_turn(self):
        self.phone.document(1, b"", "application/pdf", "buyuk.pdf", size=work.FILE_MAX + 1, caption="soru " * 810)
        text = self.journey()[0]
        self.assertEqual((len(text), text[-9:]), (work.MAX_TEXT, "[kesildi]"))


class VoiceNoteTest(Base):
    def hear(self, seconds=3, **engine):
        self.engine = Engine(self.clock, **engine)
        self.engine.limit = max(130, 2 * seconds)
        self.start()
        self.phone.voice(1, seconds)
        return self.journey()

    def test_a_voice_note_becomes_its_text(self):
        self.assertEqual(self.hear(), ["sesli not: yarın saat üçte ara"])
        self.assertEqual((self.phone.lines, list((self.state / "tg_voice").iterdir())), ([], []))

    def test_a_first_voice_note_waits_for_the_engine_to_load(self):
        """talk_stt lets a cold model load take 130 s; the worker must not give up before it."""
        self.assertEqual(self.hear(after=129), ["sesli not: yarın saat üçte ara"])
        self.assertEqual(self.phone.lines, [])

    def test_a_ten_minute_voice_note_gets_the_time_the_engine_is_given(self):
        self.assertEqual(self.hear(600, after=1190), ["sesli not: yarın saat üçte ara"])
        self.assertEqual(self.phone.lines, [])

    def test_an_engine_that_never_answers_still_ends_with_a_line(self):
        self.assertEqual(self.hear(after=10 ** 9), [work.VOICE_FAIL])
        self.assertEqual(self.phone.lines, [work.VOICE_LINE])

    def test_a_long_transcript_that_does_not_fit_says_it_was_cut(self):
        text = self.hear(1800, text="kelime " * 4000)[0]
        self.assertEqual(len(text), work.MAX_TEXT)
        self.assertTrue(text.startswith("sesli not: kelime kelime"))
        self.assertTrue(text.endswith("[kesildi]"))


class RestartTest(Base):
    def test_a_restart_between_arrival_and_hand_over_loses_nothing_and_repeats_nothing(self):
        self.phone.photo(1, caption="bu ne?")
        self.intake()
        self.start()  # arrived, not fetched
        self.work_all()
        self.start()  # fetched, not handed over
        self.assertEqual(self.hand_over(), ["[fotoğraf: 1.jpg, 45 B]\nbu ne?"])
        self.start()  # handed over
        self.assertEqual(self.journey(), [])
        self.assertEqual((self.phone.fetched, self.phone.lines), (["f1"], []))

    def test_an_update_the_phone_sends_again_after_a_crash_is_one_item(self):
        self.phone.photo(1)
        self.intake()
        (self.state / OFFSET_NAME).unlink(missing_ok=True)  # the crash came before the offset was saved
        self.start()
        self.assertEqual(self.journey(), ["[fotoğraf: 1.jpg, 45 B]"])
        self.assertEqual(self.phone.fetched, ["f1"])

    def test_a_restart_while_a_photo_is_being_filed_shows_it_once(self):
        """The photo is bound to its turn, then the process dies before the queue says done."""
        self.phone.photo(1)
        self.intake()
        move = self.queue.move

        def die(uid, state, **kw):
            if state == "done":
                raise SystemExit
            return move(uid, state, **kw)
        self.queue.move = die
        with self.assertRaises(SystemExit):
            self.worker.step()
        self.assertEqual(len(self.index.for_entry("in:pc:tg.1")), 1)
        self.start()
        self.work_all()
        self.assertEqual(self.hand_over(), ["[fotoğraf: 1.jpg, 45 B]"])
        self.assertEqual(len(self.index.for_entry("in:pc:tg.1")), 1)

    def test_a_restart_during_a_voice_note_finishes_it_without_a_second_download(self):
        self.engine = Engine(self.clock, after=10 ** 9)
        self.start()
        self.phone.voice(1)
        self.intake()
        result, self.engine.result = self.engine.result, lambda job: (self.worker.stop(), result(job))[1]
        self.worker.step()
        self.assertEqual(self.queue.get(1).state, "transcribing")
        self.engine = Engine(self.clock)
        self.start()
        self.assertEqual(self.journey(), ["sesli not: yarın saat üçte ara"])
        self.assertEqual((self.phone.fetched, self.phone.lines), (["f1"], []))


if __name__ == "__main__":
    unittest.main()
