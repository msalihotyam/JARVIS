"""TGMEDIAWORK1B: the phone media worker; temp dirs, a fake Telegram client and a fake transcriber only."""
import inspect
import os
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

from jarvis import talk_tg_media_queue, talk_tg_media_work as work, talk_tg_wire, telegram_client
from jarvis import telegram_wire as wire
from tests import adversarial
from tests import test_talk_tg_wire as tw

AUDIO = b"OggS-fake-voice"
RESERVED = {"CON", "PRN", "AUX", "NUL", *("COM%d" % i for i in range(10)), *("LPT%d" % i for i in range(10))}


def voice(n, duration=3):
    return wire.VoiceNote(7, n, 1700000000, "voice-%d" % n, duration, "audio/ogg")


def photo(n, size=5, caption="bir not"):
    return wire.Photo(7, n, 1700000000, "photo-%d" % n, size, None, caption)


def doc(n, size=5):
    return wire.Document(7, n, 1700000000, "doc-%d" % n, size, "application/pdf", None)


class Client:
    """get_file/download as TelegramClient answers them; payload is written to the sink in two chunks."""

    def __init__(self, payload=b"12345", get=None, down=None):
        self.payload, self.get, self.down, self.seen, self.busy, self.most = payload, get, down, [], 0, 0

    def get_file(self, plan):
        self.seen.append(plan.file_id)
        return self.get or telegram_client.Ok("files/%s" % plan.file_id)

    def download(self, value, sink):
        self.busy += 1
        self.most = max(self.most, self.busy)
        try:
            half = len(self.payload) // 2
            sink.write(self.payload[:half])
            sink.write(self.payload[half:])
            return self.down or telegram_client.Ok(None)
        finally:
            self.busy -= 1


class Stt:
    """The Transcriber surface: submit -> 32-hex job or a refusal; result answers from a script."""

    def __init__(self, results=(), submit=None):
        self.results, self.answer, self.audio, self.forgot = list(results), submit, [], []

    def submit(self, audio):
        self.audio.append(audio)
        return self.answer or "a" * 32

    def result(self, job):
        return self.results.pop(0) if len(self.results) > 1 else self.results[0]

    def forget(self, job):
        self.forgot.append(job)


def done(text):
    return NS(status="done", text=text, reason=None)


PENDING = NS(status="pending", text=None, reason=None)


class Cursor:
    def __init__(self):
        self.text = None

    def load(self):
        return self.text

    def save(self, text):
        self.text = text
        return True

    def close(self):
        pass


class Base(unittest.TestCase):
    def setUp(self):
        tw.no_socket(self)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "talk" / "state").mkdir(parents=True)
        self.q = talk_tg_media_queue.MediaQueue(self.root / "talk" / "state" / "telegram_media.jsonl")
        self.addCleanup(lambda: self.q.close())  # whichever queue the test holds last
        self.lines = []

    def worker(self, client=None, stt=None, **kw):
        self.client = client or Client()
        clock = iter(range(0, 10**6, 50))
        kw.setdefault("clock", lambda: next(clock))
        w = work.Worker(self.q, self.client, self.root, self.lines.append, stt, poll=0, **kw)
        self.addCleanup(w.stop)
        return w

    def left(self, *parts):
        d = self.root.joinpath(*parts)
        return sorted(os.listdir(d)) if d.is_dir() else []


class VoiceTest(Base):
    def test_voice_note_gives_one_item_and_the_audio_is_gone(self):
        stt = Stt([PENDING, done(" merhaba dünya ")])
        w = self.worker(Client(AUDIO), stt)
        self.q.put(1, voice(1))
        self.assertTrue(w.step())
        e = self.q.get(1)
        self.assertEqual((e.state, e.text), ("done", "sesli not: merhaba dünya"))
        self.assertEqual((stt.audio, stt.forgot, self.lines), ([AUDIO], ["a" * 32], []))
        self.assertEqual(self.left("talk", "state", "tg_voice"), [])
        self.assertFalse(w.step())  # nothing again
        src = work.MediaSource(self.q, Cursor())
        self.assertEqual(src.take(5), [{"id": "tg.1", "kind": "text", "text": "sesli not: merhaba dünya"}])

    def test_each_failure_is_one_item_one_line_and_the_worker_goes_on(self):
        cases = [  # (transcriber, client, descriptor, reason, line)
            (None, Client(AUDIO), voice(1), "no_engine", work.VOICE_LINE),
            (Stt(submit=NS(reason="no_engine")), Client(AUDIO), voice(1), "no_engine", work.VOICE_LINE),
            (Stt([PENDING]), Client(AUDIO), voice(1), "timeout", work.VOICE_LINE),
            (Stt([done("  ")]), Client(AUDIO), voice(1), "empty", work.VOICE_LINE),
            (Stt([NS(status="unknown", reason="closed")]), Client(AUDIO), voice(1), "closed", work.VOICE_LINE),
            (Stt([done("x")]), Client(b""), voice(1), "empty", work.VOICE_LINE),
            (Stt([done("x")]), Client(AUDIO, get=telegram_client.Failed("network")), voice(1), "network",
             work.VOICE_LINE),
            (Stt([done("x")]), Client(AUDIO), voice(1, duration=31 * 60), "duration_over_cap", work.SIZE_LINE),
            (None, Client(), photo(1, size=work.PHOTO_MAX + 1), "size_over_cap", work.SIZE_LINE),
            (None, Client(), doc(1, size=work.FILE_MAX + 1), "size_over_cap", work.SIZE_LINE),
            (None, Client(b"x" * 9), doc(1, size=5), "size_over_cap", work.SIZE_LINE),  # more than announced
            (None, Client(down=telegram_client.Failed("timeout")), doc(1), "timeout", work.FILE_LINE),
            (None, Client(get=telegram_client.Refused("stopped")), photo(1), "stopped", work.FILE_LINE),
        ]
        for i, (stt, client, rec, reason, line) in enumerate(cases):
            with self.subTest(i=i, reason=reason):
                self.q.close()
                self.q = talk_tg_media_queue.MediaQueue(self.root / "talk" / "state" / ("case%d.jsonl" % i))
                self.lines = []
                w = self.worker(client, stt)
                self.q.put(1, rec)
                self.q.put(2, photo(2))
                self.assertTrue(w.step())
                self.assertEqual((self.q.get(1).state, self.q.get(1).reason), ("failed", reason))
                self.assertEqual(self.lines, [line])
                client.get, client.down, client.payload = None, None, b"12345"  # the phone is fine again
                self.assertTrue(w.step())  # the same worker goes on
                self.assertEqual(self.q.get(2).state, "done")
                self.assertFalse(w.step())  # no retry storm
                self.assertEqual(len(self.lines), 1)
                self.assertEqual(self.left("talk", "state", "tg_voice"), [])
                self.assertFalse([n for n in self.left("data", "tg_media") if not n.startswith("2.")])
                fail = work.VOICE_FAIL if rec.__class__ is wire.VoiceNote else work.FILE_FAIL
                self.assertEqual(work.MediaSource(self.q, Cursor()).take(1)[0]["text"], fail)

    def test_a_broken_send_or_a_raising_client_still_moves_on(self):
        def boom(*a):
            raise RuntimeError("down")
        w = work.Worker(self.q, NS(get_file=boom, download=boom), self.root, boom, None, poll=0)
        self.q.put(1, doc(1))
        self.assertTrue(w.step())
        self.assertEqual(self.q.get(1).state, "failed")
        self.assertEqual((w.counts["failed"], w.counts["line_errors"]), (1, 1))


class StoreTest(Base):
    def test_photo_and_document_are_stored_and_only_labelled(self):
        w = self.worker(Client(b"12345"))
        self.q.put(4, photo(4))
        self.q.put(5, doc(5))
        self.assertTrue(w.step() and w.step())
        self.assertEqual(self.client.seen, ["photo-4", "doc-5"])  # oldest first
        self.assertEqual(self.q.get(4).text, "[fotoğraf: 4.jpg, 5 B]\nbir not")
        self.assertEqual(self.q.get(5).text, "[dosya: 5.pdf, 5 B]")
        self.assertEqual(self.left("data", "tg_media"), ["4.jpg", "5.pdf"])
        self.assertEqual((self.root / "data" / "tg_media" / "4.jpg").read_bytes(), b"12345")
        items = work.MediaSource(self.q, Cursor()).take(5)
        shown = repr(items) + repr(w.counts) + repr(self.lines)
        for part in ("tg_media", str(self.root), "data" + os.sep):
            self.assertNotIn(part, shown)

    def test_hostile_names_stay_safe_inside_the_media_dir(self):
        media = self.root / "data" / "tg_media"
        media.mkdir(parents=True)
        hostile = (*adversarial.HOSTILE_PATH_PARTS, "../../x", "..\\..\\x", "a:b", "CON", "x" * 5000,
                   "\u202egnp.exe", "C:\\Windows\\x", "", None, 7)

        def check(hint):
            name = work.safe_name(hint, 9, "pdf")
            self.assertNotRegex(name, r"[\\/:~]|\.\.|^\.|[\x00-\x1f\u202a-\u202e\u2066-\u2069]")
            self.assertNotIn(name.split(".")[0].upper(), RESERVED)
            self.assertLessEqual(len(name), 80)
            (media / name).write_bytes(b"x")
            self.assertEqual((media / name).resolve().parent, media.resolve())
        adversarial.each(self, hostile, check)

    def test_the_worker_never_reads_runs_or_opens_the_store_beyond_its_writes(self):
        src = inspect.getsource(work)
        for word in ("subprocess", "startfile", "os.system", "environ", "tempfile", "project_folders",
                     "MediaQueue(", "def heartbeat", "jarvis.face", "socket", "urllib"):
            self.assertNotIn(word, src)


class OrderTest(Base):
    def test_one_thread_one_download_at_a_time(self):
        w = self.worker(Client(b"12345"))
        for n in (3, 1, 2):
            self.q.put(n, doc(n))
        w.start()
        w.start()
        self.assertEqual(sum(t.name == "tg-media" for t in threading.enumerate()), 1)
        for _ in range(400):
            if all(self.q.get(n).state == "done" for n in (1, 2, 3)):
                break
            threading.Event().wait(0.01)
        w.stop()
        self.assertEqual(self.client.seen, ["doc-3", "doc-1", "doc-2"])  # put order
        self.assertEqual(self.client.most, 1)
        self.assertFalse([t for t in threading.enumerate() if t.name == "tg-media"])

    def test_restart_mid_way_resumes_without_duplicates(self):
        state = self.root / "talk" / "state" / "telegram_media.jsonl"
        for n in (1, 2, 3):
            self.q.put(n, voice(n) if n == 1 else doc(n))
        self.q.move(1, "fetching")
        self.q.move(1, "transcribing")  # the process died while the note was being transcribed
        (self.root / "talk" / "state" / "tg_voice").mkdir()
        (self.root / "talk" / "state" / "tg_voice" / "1.ogg").write_bytes(AUDIO)
        self.q.move(2, "fetching")  # and this one died mid-download
        cursor = Cursor()
        self.q.close()
        self.q = talk_tg_media_queue.MediaQueue(state)
        stt = Stt([done("tekrar")])
        w = self.worker(Client(b"12345"), stt)
        while w.step():
            pass
        self.assertEqual([self.q.get(n).state for n in (1, 2, 3)], ["done"] * 3)
        self.assertEqual((stt.audio, self.client.seen), ([AUDIO], ["doc-2", "doc-3"]))
        src = work.MediaSource(self.q, cursor)
        first = src.take(2)
        self.assertEqual([i["id"] for i in first], ["tg.1", "tg.2"])
        self.assertTrue(src.ack("tg.1"))
        src.close()
        self.q.close()
        self.q = talk_tg_media_queue.MediaQueue(state)
        src = work.MediaSource(self.q, cursor)
        self.assertEqual([i["id"] for i in src.take(5)], ["tg.2", "tg.3"])
        self.assertTrue(src.ack("tg.3"))
        self.assertTrue(src.ack("tg.2"))
        self.assertEqual(work.MediaSource(self.q, cursor).take(5), [])
        self.assertFalse(src.ack("tg.2"))  # not offered by the last take
        self.assertEqual(self.left("talk", "state", "tg_voice"), [])


class SlotTest(Base):
    def test_slot_puts_telegram_first_media_second_and_routes_acks(self):
        inner = NS(acked=[], counts={}, take=lambda limit: [{"id": "tg.100", "kind": "text", "text": "selam"}])
        inner.ack = lambda h: inner.acked.append(h) or True
        store = NS(close=lambda: None)
        src = work.MediaSource(self.q, Cursor())
        w = self.worker(Client(b"12345"))
        self.q.put(1, doc(1))
        w.step()
        slot = talk_tg_wire.Background(inner, store, src, w, self.q)
        self.assertEqual([i["id"] for i in slot.take(4)], ["tg.1"])  # the Telegram fetch is still in flight
        tw.settle(slot)
        got = slot.take(4)
        self.assertEqual([i["id"] for i in got], ["tg.100", "tg.1"])
        self.assertTrue(slot.ack("tg.1"))
        self.assertEqual(inner.acked, [])  # media acks never reach the Telegram offset
        self.assertTrue(slot.ack("tg.100"))
        self.assertEqual(inner.acked, ["tg.100"])
        src._q = NS(finished=None)  # a broken media source gives nothing and blocks nothing
        tw.settle(slot)
        self.assertEqual(slot.take(4), [])
        slot.close()
        self.assertEqual((slot.take(4), slot.ack("tg.100")), ([], False))
        self.assertFalse([t for t in threading.enumerate() if t.name == "tg-media"])


class WireTest(tw.Base):
    def test_one_queue_handed_to_both_and_the_worker_never_opens_one(self):
        real = talk_tg_media_queue.MediaQueue
        with mock.patch.object(talk_tg_media_queue, "MediaQueue", side_effect=real) as spy:
            got, _ = self.build()
            self.assertEqual(spy.call_count, 1)
            slot = got["tg_inbox"]
            q = spy.call_args.args[0]
            self.assertEqual(Path(q), self.root / "talk" / "state" / "telegram_media.jsonl")
            self.assertIs(slot._worker._q, slot._media._q)
            self.assertIs(slot.inner._put.__self__, slot._worker._q)
            slot.take(4)  # starts the worker
            tw.settle(slot)
            self.assertEqual(sum(t.name == "tg-media" for t in threading.enumerate()), 1)
            second = real(q)
            self.assertEqual(second.pending(1), talk_tg_media_queue.Refused("queue_busy"))
            second.close()
            slot.close()
            self.assertEqual(spy.call_count, 1)  # the second queue above was built directly, not through the wire
        self.assertFalse([t for t in threading.enumerate() if t.name == "tg-media"])

    def test_k24_off_gives_no_thread_and_no_source(self):
        with mock.patch.object(talk_tg_media_queue, "MediaQueue") as spy:
            got, made = self.build(tw.cfg(live=False))
        self.assertEqual((got, made, spy.call_count), (talk_tg_wire.Off("off"), [], 0))
        self.assertFalse([t for t in threading.enumerate() if t.name == "tg-media"])


if __name__ == "__main__":
    unittest.main()
