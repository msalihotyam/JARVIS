"""TGMEDIAWORK1B: the phone media worker; temp dirs, a fake Telegram client and a fake transcriber only."""
import contextlib
import dataclasses
import hashlib
import inspect
import itertools
import os
import re
import stat
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

from jarvis import brain_fs, talk_attach_index, talk_log, talk_stt, talk_tg_in, talk_tg_media_queue, talk_tg_media_work as work, talk_tg_wire
from jarvis import telegram_client, voice_decode
from jarvis import telegram_wire as wire
from jarvis.face import local_service
from tests import adversarial
from tests import test_talk_attach_index as tai
from tests import test_talk_stt as tstt
from tests import test_talk_tg_media_in as tmi
from tests import test_talk_tg_wire as tw

AUDIO = b"OggS-fake-voice"
RESERVED = {"CON", "PRN", "AUX", "NUL", *("COM%d" % i for i in range(10)), *("LPT%d" % i for i in range(10))}


IS_OK = lambda r: type(r) is telegram_client.Ok  # noqa: E731 - what the wire injects
PLAN = dict(plan=telegram_client.plan_download,  # what the wire injects (FIX4)
            is_plan=lambda p: type(p) is telegram_client.DownloadPlan)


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
        self.calls = []  # (kwargs) per submit

    def submit(self, audio, **kw):
        self.audio.append(audio)
        self.calls.append(kw)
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
        kw.setdefault("is_ok", IS_OK)
        for k, v in PLAN.items():
            kw.setdefault(k, v)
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

    def test_voice_note_queues_in_the_phone_lane(self):
        """STTQUEUE1FIX F1: both submit paths (cancellable decoder, plain transcriber) name the phone source."""
        class Cancellable(Stt):
            cancellable = True
        for i, stt in enumerate((Stt([done("x")]), Cancellable([done("x")]))):
            with self.subTest(cancellable=i):
                w = self.worker(Client(AUDIO), stt)
                self.q.put(i + 1, voice(i + 1))
                self.assertTrue(w.step())
                self.assertEqual(self.q.get(i + 1).state, "done")
                self.assertEqual([c.get("source") for c in stt.calls], ["phone"])
                self.assertEqual(sorted(stt.calls[0]), ["cancel", "source"] if i else ["source"])

    def test_each_failure_is_one_item_one_line_and_the_worker_goes_on(self):
        cases = [  # (transcriber, client, descriptor, reason, line)
            (None, Client(AUDIO), voice(1), "no_engine", work.VOICE_LINE),
            (None, Client(AUDIO), voice(1, duration=31 * 60), "duration_over_cap", work.SIZE_LINE),  # F6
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
                fail = work.VOICE_FAIL if rec.__class__ is wire.VoiceNote else work.FILE_FAIL + (
                    "\nbir not" if rec.__class__ is wire.Photo else "")  # what he wrote with it is not lost
                self.assertEqual(work.MediaSource(self.q, Cursor()).take(1)[0]["text"], fail)

    def test_a_broken_send_or_a_raising_client_still_moves_on(self):
        def boom(*a):
            raise RuntimeError("down")
        w = work.Worker(self.q, NS(get_file=boom, download=boom), self.root, boom, None, is_ok=IS_OK, poll=0,
                        **PLAN)
        self.q.put(1, doc(1))
        self.assertTrue(w.step())
        self.assertEqual(self.q.get(1).state, "failed")
        self.assertEqual((w.counts["failed"], w.counts["line_errors"]), (1, 1))

    def test_fix2_the_injected_check_refuses_a_non_ok_result(self):
        def boom(r):
            raise RuntimeError("check down")
        seen = []
        cases = [  # (client, is_ok) - each must fail the entry with no file left and no raise
            (Client(get=NS(value="files/1")), IS_OK),  # an Ok lookalike from get_file
            (Client(down=NS(value=None)), IS_OK),  # an Ok lookalike from download
            (Client(), lambda r: seen.append(r) or False),  # real Oks, the injected check says no
            (Client(), lambda r: 1),  # truthy but not True
            (Client(), boom),  # a raising check refuses
        ]
        for i, (client, is_ok) in enumerate(cases):
            with self.subTest(i=i):
                self.q.close()
                self.q = talk_tg_media_queue.MediaQueue(self.root / "talk" / "state" / ("fix2_%d.jsonl" % i))
                self.lines = []
                w = self.worker(client, is_ok=is_ok)
                self.q.put(1, doc(1))
                self.assertTrue(w.step())
                self.assertEqual((self.q.get(1).state, self.q.get(1).reason), ("failed", "download"))
                self.assertEqual(self.lines, [work.FILE_LINE])
                self.assertEqual(self.left("data", "tg_media"), [])
        self.assertEqual([type(r) for r in seen], [telegram_client.Ok])  # consulted, and the first no stops it
        with self.assertRaises(TypeError):  # no check, no worker: never a silent accept-all
            work.Worker(self.q, Client(), self.root, self.lines.append, None, poll=0, **PLAN)

    def test_fix4_the_injected_plan_check_refuses_and_both_are_required(self):
        def boom(p):
            raise RuntimeError("check down")
        real = telegram_client.plan_download
        seen = []
        cases = [  # (descriptor, is_plan) - each must fail the entry before any download
            (doc(1), lambda p: seen.append(p) or False),  # a real plan, the injected check says no
            (photo(1), lambda p: 1),  # truthy but not True
            (voice(1), boom),  # a raising check refuses
            (doc(1), lambda p: type(p) is telegram_client.DownloadPlan and NS()),  # not exactly True
        ]
        for i, (rec, is_plan) in enumerate(cases):
            with self.subTest(i=i):
                self.q.close()
                self.q = talk_tg_media_queue.MediaQueue(self.root / "talk" / "state" / ("fix4_%d.jsonl" % i))
                self.lines = []
                w = self.worker(Client(AUDIO), Stt([done("x")]), is_plan=is_plan)
                self.q.put(1, rec)
                self.assertTrue(w.step())
                self.assertEqual(self.q.get(1).state, "failed")
                self.assertEqual(self.lines, [work.VOICE_LINE if rec.__class__ is wire.VoiceNote else work.FILE_LINE])
                self.assertEqual(self.client.seen, [])  # never fetched
                self.assertEqual(self.left("data", "tg_media") + self.left("talk", "state", "tg_voice"), [])
        self.assertEqual([type(p) for p in seen], [telegram_client.DownloadPlan])
        # the injected plan is what runs: its arguments carry the K31 caps (voice=True and the 30 min bound)
        calls = []
        w = self.worker(Client(AUDIO), Stt([done("x")]), plan=lambda d, **kw: calls.append(kw) or real(d, **kw))
        self.q.put(9, voice(9))
        self.q.put(10, doc(10, size=len(AUDIO)))
        self.assertTrue(w.step() and w.step())
        self.assertEqual(calls, [dict(voice=True, max_bytes=work.VOICE_MAX, max_voice_seconds=work.VOICE_SECONDS),
                                 dict(max_bytes=work.FILE_MAX)])
        self.assertEqual((self.q.get(9).state, self.q.get(10).state), ("done", "done"))
        for missing in ("plan", "is_plan"):  # no default, no accept-all
            with self.subTest(missing=missing), self.assertRaises(TypeError):
                kw = dict(PLAN)
                del kw[missing]
                work.Worker(self.q, Client(), self.root, self.lines.append, None, is_ok=IS_OK, poll=0, **kw)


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
        log = talk_log.TalkLog(self.root / "talk" / "talk.jsonl", self.root / "talk" / "attachments",
                               clock=lambda: datetime(2023, 11, 14, tzinfo=timezone.utc))
        for item in items:  # the service appends each taken item to the conversation log
            log.append(source="telegram", who="salih", kind="text", text=item["text"])
        shown += log.path.read_text(encoding="utf-8")
        for part in ("tg_media", str(self.root), "data" + os.sep, "data/"):
            self.assertNotIn(part, shown)
        (self.root / "talk" / "state" / "tg_voice").mkdir()
        brain = brain_fs.BrainFiles(str(self.root))
        for got in (brain.read_file("data/tg_media/4.jpg"), brain.list_dir("data/tg_media"),
                    brain.list_dir("data"), brain.list_dir("talk/state/tg_voice")):
            self.assertNotIsInstance(got, (brain_fs.FileText, brain_fs.Listing))

    def test_hostile_names_stay_safe_inside_the_media_dir(self):
        media = self.root / "data" / "tg_media"
        hostile = (*adversarial.HOSTILE_PATH_PARTS, "../../x", "..\\..\\x", "a:b", "CON", "x" * 5000,
                   "\u202egnp.exe", "C:\\Windows\\x", "", None, 7)
        w, uids, stored, real = self.worker(Client(b"12345")), itertools.count(1), [], work._plan

        def check(hint):  # the hint arrives as the caption and as a plan name hint (a future file_name)
            uid = next(uids)
            caption = hint if type(hint) is str else None
            got = self.q.put(uid, wire.Document(7, uid, 1700000000, "doc-%d" % uid, 5, "application/pdf", caption))
            if getattr(got, "state", None) != "queued":
                return  # refused at the queue: it never reaches the worker
            stored.append(uid)
            with mock.patch.object(work, "_plan", lambda e, p: dataclasses.replace(real(e, p), name_hint=hint)):
                self.assertTrue(w.step())
            e = self.q.get(uid)
            self.assertEqual(e.state, "done")
            name = re.fullmatch(r"\[dosya: ([^\n]+), 5 B\](\n.*)?", e.text, re.S).group(1)
            self.assertNotRegex(name, r"[\\/:~]|\.\.|^\.|[\x00-\x1f\u202a-\u202e\u2066-\u2069]")
            self.assertNotIn(name.split(".")[0].upper(), RESERVED)
            self.assertLessEqual(len(name), 80)
            self.assertEqual((media / name).resolve().parent, media.resolve())
            self.assertEqual((media / name).read_bytes(), b"12345")
        adversarial.each(self, hostile, check)
        self.assertGreater(len(stored), len(hostile) // 2)
        self.assertEqual((sorted(os.listdir(self.root)), self.left("data")), (["data", "talk"], ["tg_media"]))
        self.assertFalse([n for n in self.left("data", "tg_media") if n.endswith(".part")])

    def test_the_worker_never_reads_runs_or_opens_the_store_beyond_its_writes(self):
        src = inspect.getsource(work)
        for word in ("subprocess", "startfile", "os.system", "environ", "tempfile", "project_folders",
                     "MediaQueue(", "def heartbeat", "jarvis.face", "socket", "urllib"):
            self.assertNotIn(word, src)


class FixTest(Base):
    """TGMEDIAWORK1BFIX F1-F5: each fails before its fix."""

    def test_f1_a_stop_mid_download_moves_nothing_sends_nothing_and_the_restart_finishes(self):
        w = self.worker()
        first = self.client
        real = first.download

        def down(value, sink):
            sink.write(b"12")
            w._stop.set()  # the host stops while the file is coming in
            return real(value, sink)
        first.download = down
        self.q.put(1, doc(1))
        self.assertTrue(w.step())
        self.assertEqual((self.q.get(1).state, self.lines), ("fetching", []))
        self.assertEqual(self.left("data", "tg_media"), [])
        self.assertIsNone(w._fail(self.q.get(1), "network"))  # a late failure is no failure once stopping
        self.assertEqual((self.q.get(1).state, self.lines), ("fetching", []))
        again = self.worker(Client(b"12345"))
        self.assertTrue(again.step())
        self.assertEqual((self.q.get(1).state, self.left("data", "tg_media")), ("done", ["1.pdf"]))

    def test_f1_the_wired_failure_line_goes_through_the_halt_gate(self):
        made, halt = [], threading.Event()

        def client(getter, chat):
            made.append(tw.FakeClient(getter, chat))
            return made[-1]
        got = talk_tg_wire.build(self.root, tw.cfg(), tw.Reader(), keyed=local_service.KeyedFile, clock=tw.NOW,
                                 client=client, halt=halt)
        slot = got["tg_inbox"]
        self.addCleanup(slot.close)
        halt.set()
        with self.assertRaises(RuntimeError):  # TGMEDIAPOL2RFIX2: a refused line is not sent, so the mark stays
            slot._worker._send(work.FILE_LINE)
        self.assertEqual(made[0].sends(), [])
        halt.clear()
        slot._worker._send(work.FILE_LINE)
        self.assertEqual(len(made[0].sends()), 1)

    def test_f2_a_held_put_holds_the_later_media_of_the_batch_unput(self):
        put = tmi.FakePut(talk_tg_media_queue.Refused("queue_full"), repeat="ok")
        box, _, store = tmi.inbox(tmi.batch(tmi.voice(10), tmi.photo(11), tmi.document(12)), put=put)
        self.assertEqual(box.take(4), [])
        self.assertEqual([uid for uid, _ in put.calls], [10])
        self.assertEqual((store.offset, box.counts), (0, {"media_held": 3}))

    def test_f2_an_entry_starting_between_the_reads_still_holds_the_cursor(self):
        q = self.q

        class Racing:
            moved = False

            def __getattr__(self, name):
                return getattr(q, name)

            def unfinished(self, limit):
                got = q.unfinished(limit)
                if not self.moved:
                    self.moved = True
                    q.move(10, "fetching")  # the worker starts 10 right after this read
                return got
        for n in (10, 11):
            q.put(n, doc(n))
        q.move(11, "fetching")
        q.move(11, "done", text="on bir")
        cursor = Cursor()
        src = work.MediaSource(Racing(), cursor)
        self.assertEqual([i["id"] for i in src.take(5)], ["tg.11"])
        self.assertTrue(src.ack("tg.11"))
        q.move(10, "done", text="on")
        self.assertEqual([i["id"] for i in work.MediaSource(q, cursor).take(5)], ["tg.10"])

    def test_f3_a_raising_transcriber_leaves_no_audio(self):
        class Raises(Stt):
            def result(self, job):
                raise RuntimeError("engine")

        class SubmitRaises(Stt):
            def submit(self, audio, **kw):
                raise RuntimeError("engine")
        for i, stt in enumerate((Raises([PENDING]), SubmitRaises([PENDING]))):
            with self.subTest(i=i):
                w = self.worker(Client(AUDIO), stt)
                self.q.put(i + 1, voice(i + 1))
                self.assertTrue(w.step())
                self.assertEqual(self.q.get(i + 1).state, "failed")
                self.assertEqual(self.left("talk", "state", "tg_voice"), [])

    def test_f4_the_sink_refuses_once_stop_is_set(self):
        stop = threading.Event()
        path = self.root / "x.part"
        sink = work._Sink(path, 10, stop)
        sink.write(b"12")
        stop.set()
        with self.assertRaisesRegex(OSError, "stopped"):
            sink.write(b"34")
        sink.discard()
        self.assertFalse(path.exists())

    def test_f5_short_writes_are_finished_and_a_stuck_write_fails(self):
        real = os.write
        with mock.patch.object(work.os, "write", side_effect=lambda fd, b: real(fd, bytes(b[:2]))):
            w = self.worker(Client(b"12345"))
            self.q.put(1, doc(1))
            self.assertTrue(w.step())
        self.assertEqual((self.root / "data" / "tg_media" / "1.pdf").read_bytes(), b"12345")
        with mock.patch.object(work.os, "write", return_value=0):
            self.q.put(2, doc(2))
            self.assertTrue(w.step())
        self.assertEqual((self.q.get(2).state, self.q.get(2).reason), ("failed", "download"))
        self.assertEqual(self.left("data", "tg_media"), ["1.pdf"])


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

    def finish(self, *uids):
        for n in uids:
            self.q.put(n, doc(n))
            self.q.move(n, "fetching")
            self.q.move(n, "done", text="x")

    def test_only_an_id_in_the_saved_cursor_counts_as_taken(self):
        self.finish(1, 2)
        self.q.put(3, doc(3))
        self.q.move(3, "fetching")
        self.q.move(3, "failed", reason="stopped")
        cursor = Cursor()
        src = work.MediaSource(self.q, cursor, stopped=lambda uid: uid == 3)
        self.assertEqual(len(src.take(5)), 2)
        self.assertEqual([src.taken(n) for n in (1, 2, 3)], [False] * 3)  # offered or skipped is not taken
        with mock.patch.object(cursor, "save", return_value=False):
            self.assertFalse(src.ack("tg.2"))
        self.assertFalse(src.taken(2))
        self.assertTrue(src.ack("tg.2"))
        self.assertEqual([src.taken(n) for n in (1, 2, 4)], [False, True, False])
        for text, want in (("5 7", [True, False, True]), ("5 7 x", [False] * 3), (None, [False] * 3)):
            cursor.text = text
            self.assertEqual([work.MediaSource(self.q, cursor).taken(n) for n in (5, 6, 7)], want)

    def test_an_ack_that_waits_for_the_queue_does_not_block_its_question(self):
        self.finish(1)
        src, inside, got = work.MediaSource(self.q, Cursor()), threading.Event(), []
        src.take(1)

        class Told:  # the ack holds the source's lock when it first asks the queue
            def __getattr__(_, name):
                inside.set()
                return getattr(self.q, name)
        src._q = Told()
        ack = threading.Thread(target=lambda: got.append(src.ack("tg.1")), daemon=True)

        def ask():
            with self.q._lock:  # as a full put holds it
                ack.start()
                inside.wait(30)
                got.append(src.taken(1))
        put = threading.Thread(target=ask, daemon=True)
        put.start()
        for t in (put, ack):
            t.join(30)
            self.assertFalse(t.is_alive())
        self.assertTrue(inside.is_set())
        self.assertEqual((got, src.taken(1)), ([False, True], True))


class LimitStt(Stt):
    """A transcriber that tells its engine's own limit: None while the job waits, the last answer repeats."""

    def __init__(self, limits, results=(PENDING,)):
        super().__init__(results)
        self.limits, self.asked = list(limits), 0

    def engine_limit(self, job):
        self.asked += 1
        return self.limits.pop(0) if len(self.limits) > 1 else self.limits[0]


class QueueWaitTest(Base):
    def run_voice(self, stt, duration=3, **kw):
        w = self.worker(Client(AUDIO), stt, **kw)
        self.q.put(1, voice(1, duration))
        w.step()
        return self.q.finished(-1, 9)[0]

    def test_wait_in_queue_does_not_use_up_the_time_limit(self):
        # every clock call is 40 s: 40 polls in the queue are far past the 150 s limit, inside the 30 minutes of waiting
        def slow():
            now = itertools.count(0, 40)
            return lambda: next(now)
        stt = LimitStt([None] * 40 + [130], [PENDING] * 42 + [done("selam")])
        entry = self.run_voice(stt, clock=slow())
        self.assertEqual((entry.state, entry.item["text"]), ("done", "sesli not: selam"))
        stt = LimitStt([None] * 40 + [130])  # once work starts, the limit holds
        self.q.close()
        self.q = talk_tg_media_queue.MediaQueue(self.root / "talk" / "state" / "second.jsonl")
        entry = self.run_voice(stt, clock=slow())
        self.assertEqual((entry.state, entry.reason), ("failed", "timeout"))
        self.assertGreater(stt.asked, 40)

    def test_a_message_that_never_starts_ends_as_a_timeout_after_thirty_minutes(self):
        now, seen = itertools.count(0, 10), []
        stt = LimitStt([None] * 400 + [130])  # without a limit of its own the wait would run past 4000 s
        entry = self.run_voice(stt, clock=lambda: seen.append(next(now)) or seen[-1])
        self.assertEqual((entry.state, entry.reason), ("failed", "timeout"))
        self.assertEqual(seen[-1] - seen[0], 1800)
        self.assertEqual(stt.limits[0], None)  # it never left the queue
        self.assertEqual((self.lines, stt.forgot), ([work.VOICE_LINE], ["a" * 32]))
        self.assertEqual(self.left("talk", "state", "tg_voice"), [])

    def test_a_job_that_starts_late_in_the_wait_keeps_its_whole_run(self):
        now, seen = itertools.count(0, 10), []
        stt = LimitStt([None] * 170 + [130])  # taken after about 1700 s
        entry = self.run_voice(stt, clock=lambda: seen.append(next(now)) or seen[-1])
        self.assertEqual((entry.state, entry.reason), ("failed", "timeout"))
        self.assertGreaterEqual(seen[-1], 1700 + 150 + 130)  # past the 30 minutes, to the end of its own limit
        self.assertLess(seen[-1], 2100)

    def test_a_job_started_just_now_is_not_timed_out(self):
        now = [0]

        class Late(LimitStt):
            def engine_limit(self, job):
                got = super().engine_limit(job)
                if self.asked == 1:
                    now[0] = work.WAIT_SECONDS  # the engine takes the job right behind this "still waiting"
                return got

        entry = self.run_voice(Late([None, 130], [PENDING, PENDING, done("selam")]), clock=lambda: now[0])
        self.assertEqual((entry.state, entry.reason, entry.item["text"]), ("done", None, "sesli not: selam"))

    def test_false_duration_does_not_stretch_the_limit(self):
        for stt in (Stt([PENDING]), LimitStt([130])):
            with self.subTest(type(stt).__name__):
                now = itertools.count(0, 50)
                self.q.close()
                self.q = talk_tg_media_queue.MediaQueue(
                    self.root / "talk" / "state" / (type(stt).__name__ + ".jsonl"))
                entry = self.run_voice(stt, work.VOICE_SECONDS, clock=lambda now=now: next(now))
                self.assertEqual((entry.state, entry.reason), ("failed", "timeout"))
                self.assertLess(next(now), 1000)  # 150 s plus the engine's own 130, not 3600 more

    def test_a_stop_ends_a_voice_message_that_still_waits(self):
        stt = LimitStt([None])
        w = self.worker(Client(AUDIO), stt)
        stt.result = lambda job: (w._event(1).set(), PENDING)[1]
        self.q.put(1, voice(1))
        w.step()
        self.assertEqual(self.q.finished(-1, 9)[0].reason, "stopped")

    def test_an_odd_engine_limit_is_nothing_and_a_huge_one_is_capped(self):
        self.assertEqual(work._engine_seconds(130), 130)
        for odd in (float("nan"), -1, "9", True, [], float("-inf")):
            with self.subTest(odd=odd):
                self.assertEqual(work._engine_seconds(odd), 0)
        for huge in (10 ** 400, float("inf"), 1e9):
            self.assertEqual(work._engine_seconds(huge), 2 * work.VOICE_SECONDS)

    def test_the_real_transcriber_tells_a_waiting_job_from_a_running_one(self):
        begun, go = threading.Event(), threading.Event()
        self.addCleanup(go.set)

        def engine(path):
            begun.set()
            go.wait(30)
            return "draft"
        inner = talk_stt.Transcriber(engine, tstt.identity, lambda: 1, self.root / "talk" / "stt", talk_stt.Limits())
        self.addCleanup(inner.close)
        self.addCleanup(go.set)  # runs before close, which joins the worker
        port = voice_decode.DecodingTranscriber(inner, None, self.root / "tmp")
        first = port.submit(tstt.wav())
        self.assertTrue(begun.wait(30))
        second = port.submit(tstt.wav(), source="phone")
        for job, want in ((first, 130), (second, None), ("f" * 32, 0.0), ("x", 0.0), (None, 0.0), ([], 0.0)):
            with self.subTest(job=job):
                self.assertEqual((port.engine_limit(job), inner.engine_limit(job)), (want, want))
        self.assertEqual(voice_decode.DecodingTranscriber(object(), None, self.root).engine_limit(first), 0.0)

    def test_the_first_job_still_waits_until_the_worker_takes_it(self):
        inner = talk_stt.Transcriber(
            lambda path: "draft", tstt.identity, lambda: 1, self.root / "talk" / "stt", talk_stt.Limits())
        self.addCleanup(inner.close)
        port = voice_decode.DecodingTranscriber(inner, None, self.root / "tmp")
        with inner._condition:  # the worker needs it to take the job, so nothing has ever run here
            job = port.submit(tstt.wav(), source="phone")
            self.assertIs(type(job), str)
            self.assertEqual((port.engine_limit(job), inner.engine_limit(job)), (None, None))


class OtherChatTest(Base):
    def test_same_id_of_another_chat_is_not_taken(self):
        self.q.put(1, doc(1))
        self.q.move(1, "fetching")
        self.q.move(1, "done", text="x")
        cursor = Cursor()
        src = work.MediaSource(self.q, cursor)
        src.take(5)
        self.assertFalse(src.taken(1, 7))  # offered is not taken
        self.assertTrue(src.ack("tg.1"))
        self.assertEqual([src.taken(1, c) for c in (8, "7", 7, None)], [False, False, True, True])
        self.assertTrue(src.taken(1))
        again = work.MediaSource(self.q, cursor)  # the cursor file holds no chat: after a restart the id decides
        self.assertTrue(again.taken(1, 8))

    def test_an_identity_that_is_no_int_is_not_taken(self):
        self.q.put(1, doc(1))
        self.q.move(1, "fetching")
        self.q.move(1, "done", text="x")
        cursor = Cursor()
        src = work.MediaSource(self.q, cursor)
        src.take(5)
        self.assertTrue(src.ack("tg.1"))
        for source in (src, work.MediaSource(self.q, cursor)):  # the second knows id 1 from the cursor file alone
            self.assertTrue(source.taken(1, 7))
            for uid in ([], {}, None, "1", 1.0, True, float("nan")):
                for chat in (7, None):
                    with self.subTest(uid=uid, chat=chat):
                        self.assertIs(source.taken(uid, chat), False)
            for chat in (7.0, True, "7", [], {}, float("nan")):
                with self.subTest(chat=chat):
                    self.assertIs(source.taken(1, chat), False)


class StalePictureTest(Base):
    def index(self):
        store = self.root / "data" / "talk_attachments"
        store.mkdir(parents=True)
        return talk_attach_index.AttachIndex(
            store, self.root / "talk" / "state" / "attachments.jsonl", tai.Clock(), token=tai.Tokens())

    def test_unremoved_picture_never_joins_the_next_turn(self):
        from tests.test_tg_media_index import PNG  # it imports this module: only at call time
        for refused in (True, False):
            with self.subTest(refused=refused):
                if not refused:
                    self.q.close()
                    self.root = self.root / "b"
                    (self.root / "talk" / "state").mkdir(parents=True)
                    self.q = talk_tg_media_queue.MediaQueue(self.root / "talk" / "state" / "m.jsonl")
                ix = self.index()
                old = ix.add(PNG, "old.png", work.TG_DEVICE, work.TG_DEVICE)
                w = self.worker(Client(PNG), attach=ix)
                self.q.put(1, photo(1, len(PNG)))
                no = mock.patch.object(ix, "_remove", return_value=talk_attach_index.Refused("write_failed"))
                with no if refused else contextlib.nullcontext():
                    w.step()
                self.assertEqual(self.q.finished(-1, 9)[0].state, "done")  # the photo itself still goes out
                turn = [r.attachment_id for r in ix.for_entry(work.TG_ENTRY % 1)]
                self.assertNotIn(old.attachment_id, turn)
                self.assertEqual(len(turn), 0 if refused else 1)


class SlotTest(Base):
    def test_slot_puts_telegram_first_media_second_and_routes_acks(self):
        # the TgInbox item shape (talk_tg_in: "handle": update_id); re-delivered until its ack passes the offset
        inner = NS(acked=[], counts={}, take=lambda limit: [] if inner.acked else [
            {"id": "tg.100", "kind": "text", "text": "selam", "handle": 100}])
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
        tw.settle(slot)
        self.assertEqual(inner.acked, [])  # media acks never reach the Telegram offset
        # ack() wakes the intake thread; holding the round lock keeps its next round (the only inner.ack caller) out
        self.assertTrue(slot._round_lock.acquire(timeout=5))
        try:  # TESTPOL1: a failed assert still releases the lock, so the intake thread never stays blocked
            self.assertTrue(slot.ack("tg.100"))
            self.assertEqual(inner.acked, [])  # TGINTAKE1: only the intake thread calls the inbox, on its next round
        finally:
            slot._round_lock.release()
        tw.settle(slot)
        self.assertEqual(inner.acked, [100])  # once, by its handle (the update_id)
        src._q = NS(finished=None)  # a broken media source gives nothing and blocks nothing
        tw.settle(slot)
        self.assertEqual(slot.take(4), [])
        slot.close()
        self.assertEqual((slot.take(4), slot.ack("tg.100")), ([], False))
        self.assertFalse([t for t in threading.enumerate() if t.name == "tg-media"])


class StuckTest(unittest.TestCase):
    """FIX5: a queue that cannot accept entries passes media (told once); a transient refusal still holds."""

    def box(self, answer, stuck=None, put=True, *batches):
        said = []
        box, client, store = tmi.inbox(*(batches or (tmi.batch(tmi.voice(4), tmi.text(5), tmi.voice(6)),)),
                                       put=tmi.FakePut(repeat=answer) if put else None,
                                       stuck=stuck, notice=said.append)
        return box, store, said

    def test_sticky_and_full_refusals_pass_the_media_and_tell_once(self):
        cases = [(r, lambda: True) for r in ("path", "queue_busy", "unreadable", "closed", "file_changed",
                                            "write_failed")] + [("file_full", None), ("file_full", lambda: False)]
        for reason, stuck in cases:
            with self.subTest(reason=reason, stuck=stuck):
                box, store, said = self.box(talk_tg_media_queue.Refused(reason), stuck)
                self.assertEqual([i["id"] for i in box.take(4)], ["tg.5"])
                self.assertEqual((box.counts["media_refused"], said), (2, [talk_tg_in.MEDIA_OFF]))
                self.assertTrue(box.ack(5))
                self.assertEqual(store.offset, 7)

    def test_transient_refusals_stay_held_and_say_nothing(self):
        for answer, stuck in ((talk_tg_media_queue.Refused("queue_full"), lambda: False),
                              (talk_tg_media_queue.Refused("internal"), lambda: False),
                              (talk_tg_media_queue.Refused("write_failed"), lambda: False),
                              (talk_tg_media_queue.Refused("write_failed"), None),
                              (talk_tg_media_queue.Refused("queue_busy"), lambda: 1),  # only True counts
                              (talk_tg_media_queue.Refused("queue_busy"), mock.Mock(side_effect=OSError)),
                              (OSError("disk"), lambda: True), (None, lambda: True)):
            with self.subTest(answer=answer):
                box, store, said = self.box(answer, stuck)
                self.assertEqual([i["id"] for i in box.take(4)], ["tg.5"])
                self.assertEqual((box.counts["media_held"], said), (2, []))
                box.ack(5)
                self.assertEqual(store.offset, 0)

    def test_a_raising_notice_is_counted_and_never_breaks_the_take(self):
        box, _, store = tmi.inbox(tmi.batch(tmi.voice(4), tmi.text(5)), tmi.batch(tmi.voice(6)), put=None,
                                  notice=mock.Mock(side_effect=RuntimeError("x")))
        self.assertEqual([i["id"] for i in box.take(4)], ["tg.5"])
        self.assertEqual((box.counts["media_off"], box.counts["notice_failed"]), (1, 1))
        box.take(4)
        self.assertEqual(box.counts["notice_failed"], 1)  # not retried

    def test_media_from_a_stranger_or_a_group_never_triggers_the_notice(self):
        box, store, said = self.box(None, None, False, tmi.batch(tmi.voice(4, sender=999),
                                                                 tmi.voice(5, ctype="group")))
        self.assertEqual(box.take(4), [])
        self.assertEqual((said, store.offset), ([], 6))

    def test_the_real_queue_probe_sees_a_directory_as_stuck(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "q.jsonl").mkdir()
        q = talk_tg_media_queue.MediaQueue(root / "q.jsonl")
        self.addCleanup(q.close)
        self.assertEqual(q.pending(1), talk_tg_media_queue.Refused("unreadable"))


class WriteFailTest(unittest.TestCase):
    """FIX6: a refusal repeated with no accepted put between stops holding the offset after MAX_FAILS takes."""

    def takes(self, put, stuck=None):
        said = []
        box, _, store = tmi.inbox(repeat=tmi.batch(tmi.voice(4), tmi.text(5), tmi.voice(6)),
                                  put=put, stuck=stuck, notice=said.append)
        for _ in range(talk_tg_in.MAX_FAILS - 1):  # each take one failed put: held, offset pinned, silent
            self.assertIn("tg.5", [i["id"] for i in box.take(4)])
            box.ack(5)
            self.assertEqual((store.offset, said, box.counts.get("media_refused")), (0, [], None))
        self.assertIn("tg.5", [i["id"] for i in box.take(4)])  # the bound: both voices pass, told once
        self.assertEqual((box.counts["media_refused"], said), (2, [talk_tg_in.MEDIA_OFF]))
        self.assertTrue(box.ack(5))
        self.assertEqual(store.offset, 7)
        box.take(4)
        self.assertEqual(said, [talk_tg_in.MEDIA_OFF])
        return box

    def test_a_repeated_non_sticky_refusal_passes_after_the_bound(self):
        Refused = talk_tg_media_queue.Refused
        for answer, stuck in ((Refused("write_failed"), lambda: False), (Refused("write_failed"), None),
                              (Refused("internal"), lambda: False), (Refused("queue_busy"), lambda: 1),
                              (Refused("queue_busy"), mock.Mock(side_effect=OSError)),
                              (OSError("disk"), lambda: True), (None, None), (NS(update_id=99), None),
                              (NS(reason=7), None), (RuntimeError("x"), None)):
            with self.subTest(answer=answer, stuck=stuck):
                self.takes(tmi.FakePut(repeat=answer), stuck)

    def test_queue_full_is_flow_control_and_stays_held(self):
        said = []
        box, _, store = tmi.inbox(repeat=tmi.batch(tmi.voice(4), tmi.text(5)),
                                  put=tmi.FakePut(repeat=talk_tg_media_queue.Refused("queue_full")),
                                  stuck=lambda: False, notice=said.append)
        for _ in range(talk_tg_in.MAX_FAILS * 3):
            box.take(4)
            box.ack(5)
        self.assertEqual((store.offset, said, box.counts["media_held"]), (0, [], talk_tg_in.MAX_FAILS * 3))

    def test_an_accepted_put_resets_the_streak(self):
        wf = talk_tg_media_queue.Refused("write_failed")
        said = []
        box, _, store = tmi.inbox(*[tmi.batch(tmi.voice(4))] * talk_tg_in.MAX_FAILS,
                                  *[tmi.batch(tmi.voice(6))] * talk_tg_in.MAX_FAILS,
                                  put=tmi.FakePut(*[wf] * (talk_tg_in.MAX_FAILS - 1), "ok", repeat=wf),
                                  stuck=lambda: False, notice=said.append)
        for _ in range(talk_tg_in.MAX_FAILS):
            box.take(4)
        self.assertEqual((store.offset, box.counts["voice"], said), (5, 1, []))
        for _ in range(talk_tg_in.MAX_FAILS - 1):
            box.take(4)
            self.assertEqual((store.offset, said), (5, []))  # a fresh streak: held again
        box.take(4)
        self.assertEqual((store.offset, said), (7, [talk_tg_in.MEDIA_OFF]))

    def test_a_real_read_only_queue_file_is_blind_to_the_probe_and_still_passes(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = root / talk_tg_media_queue.QUEUE_NAME
        q = talk_tg_media_queue.MediaQueue(path)
        self.addCleanup(q.close)
        rec = lambda uid: talk_tg_in.wire.VoiceNote(tmi.CHAT, uid, 1700000000, "f", 1, None)  # noqa: E731
        self.assertEqual(q.put(1, rec(1)).state, "queued")
        os.chmod(path, stat.S_IREAD)
        self.addCleanup(os.chmod, path, stat.S_IREAD | stat.S_IWRITE)
        self.assertEqual(q.put(2, rec(2)), talk_tg_media_queue.Refused("write_failed"))
        self.assertIs(type(q.pending(1)), list)  # the FIX5 stuck() probe cannot see it

        def stuck():  # the wire's probe
            got = q.pending(1)
            return type(got) is talk_tg_media_queue.Refused and got.reason != "internal"
        self.assertIs(stuck(), False)
        self.takes(q.put, stuck)
        self.assertEqual([e.update_id for e in q.pending(10)], [1])


class BlockedTest(Base):
    def setUp(self):
        super().setUp()
        self.addCleanup(setattr, self, "q", self.q)  # Base closes its own queue at cleanup

    def test_review_a_full_read_only_queue_the_worker_tried_out_ends_queue_full_hold(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = root / talk_tg_media_queue.QUEUE_NAME
        q = talk_tg_media_queue.MediaQueue(path)
        self.addCleanup(q.close)
        rec = lambda uid: talk_tg_in.wire.VoiceNote(tmi.CHAT, uid, 1700000000, "f", 1, None)  # noqa: E731
        for uid in range(1000, 1000 + talk_tg_media_queue.MAX_OPEN):
            self.assertEqual(q.put(uid, rec(uid)).state, "queued")
        os.chmod(path, stat.S_IREAD)
        self.addCleanup(os.chmod, path, stat.S_IREAD | stat.S_IWRITE)
        self.q = q
        w = self.worker()
        self.assertIs(w.blocked(), False)  # untried entries: the worker may still drain
        w._tried.update(range(1000, 1000 + talk_tg_media_queue.MAX_OPEN - 1))
        self.assertIs(w.blocked(), False)
        w._tried.add(1000 + talk_tg_media_queue.MAX_OPEN - 1)
        self.assertIs(w.blocked(), True)
        with w._one:  # a running step may free a slot
            self.assertIs(w.blocked(), False)
        said = []
        box, _, store = tmi.inbox(tmi.batch(tmi.voice(4), tmi.text(5)), put=q.put, stuck=w.blocked,
                                  notice=said.append)
        self.assertEqual([i["id"] for i in box.take(4)], ["tg.5"])
        self.assertTrue(box.ack(5))
        self.assertEqual((store.offset, box.counts["media_refused"], said), (6, 1, [talk_tg_in.MEDIA_OFF]))

    def test_review_blocked_is_false_when_the_queue_is_not_full_or_broken(self):
        for got in ([], talk_tg_media_queue.Refused("queue_busy"), None):
            with self.subTest(got=got):
                self.q = mock.Mock(pending=mock.Mock(return_value=got), unfinished=mock.Mock(return_value=[]))
                self.assertIs(self.worker().blocked(), False)
        self.q = mock.Mock(pending=mock.Mock(side_effect=OSError), unfinished=mock.Mock(return_value=[]))
        self.assertIs(self.worker().blocked(), False)


class StartTest(Base):
    def test_f2_a_failed_thread_start_is_counted_and_the_next_start_runs(self):
        w = self.worker()
        with mock.patch.object(threading.Thread, "start", side_effect=RuntimeError("can't start new thread")):
            w.start()
        self.assertEqual((w.counts["errors"], w._thread), (1, None))
        w.start()
        self.assertTrue(w._thread.is_alive())
        w.stop()
        self.assertFalse(w._thread.is_alive())


class WireTest(tw.Base):
    def test_fix2_the_wire_injects_the_exact_ok_check_and_the_worker_never_names_the_client(self):
        self.assertNotIn("telegram_client", Path(work.__file__).read_text(encoding="utf-8"))
        got, _ = self.build()
        slot = got["tg_inbox"]
        self.addCleanup(slot.close)
        ok = slot._worker._is_ok
        self.assertIs(ok(telegram_client.Ok("files/1")), True)
        for bad in (NS(value="files/1"), telegram_client.Failed("network"), telegram_client.Refused("stopped"), None):
            self.assertIs(ok(bad), False)

    def test_fix4_the_wire_injects_plan_download_and_the_exact_plan_check(self):
        src = Path(work.__file__).read_text(encoding="utf-8")
        self.assertNotIn("telegram_files", src)  # the substring guard of test_telegram_files
        self.assertNotIn("telegram_client", src)
        got, _ = self.build()
        slot = got["tg_inbox"]
        self.addCleanup(slot.close)
        w = slot._worker
        self.assertIs(w._plan_download, telegram_client.plan_download)
        good = telegram_client.plan_download({"file_id": "f", "file_size": 5, "mime_type": "application/pdf"},
                                             max_bytes=work.FILE_MAX)
        self.assertIs(type(good), telegram_client.DownloadPlan)
        self.assertIs(w._is_plan(good), True)
        sub = object.__new__(type("Sub", (telegram_client.DownloadPlan,), {}))  # exact type: a subclass is refused
        lookalike = NS(**{f: getattr(good, f) for f in good.__dataclass_fields__})
        for bad in (sub, lookalike, None, telegram_client.plan_download({}, max_bytes=work.FILE_MAX)):
            self.assertIs(w._is_plan(bad), False)

    def test_a_full_queue_on_the_wire_drops_only_what_the_saved_cursor_holds(self):
        slot = self.build()[0]["tg_inbox"]
        self.addCleanup(slot.close)
        q, media = slot._worker._q, slot._media
        for n in (1, 2):
            q.put(n, doc(n))
            q.move(n, "fetching")
            q.move(n, "done", text="x" * 1000)
        q._clock = lambda: 1800000000
        media.take(5)
        with mock.patch.object(talk_tg_media_queue, "KEEP_DONE", 0), \
                mock.patch.object(talk_tg_media_queue, "MAX_FILE", q._end + talk_tg_media_queue._RESERVE):
            self.assertEqual(q.put(3, doc(3)), talk_tg_media_queue.Refused("file_full"))
            self.assertTrue(media.ack("tg.2"))
            self.assertEqual(q.put(3, doc(3)).state, "queued")
        self.assertEqual([e.update_id for e in q.finished(-1, 5)], [1])
        self.assertEqual([i["id"] for i in media.take(5)], ["tg.1"])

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

    def test_fix5_a_directory_at_the_queue_path_runs_text_only_and_never_pins_the_offset(self):
        (self.root / "talk" / "state" / "telegram_media.jsonl").mkdir()
        ups = [tmi.voice(1), tmi.text(2), tmi.photo(3), tmi.text(4), tmi.voice(5, sender=999)]
        got, made = self.build(updates=ups)
        slot = got["tg_inbox"]
        self.addCleanup(slot.close)
        self.assertIsNone(slot.inner._put)  # the broken queue is never handed to the inbox
        counts = lambda: (slot.inner.counts["media_off"], slot.inner.counts["sender"])  # noqa: E731
        # TGINTAKE1: fetches run on the tg-intake thread; a long idle wait leaves only its first round and
        # the ones driven here, so each fetch's counts are exact
        with mock.patch.object(talk_tg_wire, "INTAKE_SECONDS", 30.0):
            self.assertEqual(slot.take(4), [])  # starts the thread: nothing shows before its first round
            for _ in range(500):  # waits on the round counter, not on time
                if slot.rounds:
                    break
                threading.Event().wait(0.01)
            self.assertEqual((slot.rounds, counts()), (1, (2, 1)))  # one fetch: voice 1 + photo 3, voice 5
            slot._round()  # tg.2 is unacked, so the offset stays at 2: photo 3 and voice 5 come and count again
            self.assertEqual(counts(), (3, 2))
            items = slot.take(4)
            self.assertEqual([i["id"] for i in items], ["tg.2", "tg.4"])
            self.assertEqual([b["text"] for b in made[0].sends()], [talk_tg_in.MEDIA_OFF])  # told once
            for item in items:
                self.assertTrue(slot.ack(item["id"]))
            tw.settle(slot)  # the intake thread hands both acks to the inbox
            self.assertEqual(slot.inner._offset, 6)  # nothing held: every update passed
        tw.drain(slot)
        self.assertEqual(len(made[0].sends()), 1)

    def test_k24_off_gives_no_thread_and_no_source(self):
        with mock.patch.object(talk_tg_media_queue, "MediaQueue") as spy:
            got, made = self.build(tw.cfg(live=False))
        self.assertEqual((got, made, spy.call_count), (talk_tg_wire.Off("off"), [], 0))
        self.assertFalse([t for t in threading.enumerate() if t.name == "tg-media"])


class StoppedByEventTest(Base):
    """JOBSRC2B F1: the inbox skips an item by the worker's stop record, never by the reason text."""

    def source(self, w):
        self.cursor = Cursor()
        return work.MediaSource(self.q, self.cursor, stopped=w.stopped)

    def test_reason_stopped_without_cancel_is_offered(self):
        w = self.worker(Client(get=telegram_client.Refused("stopped")))
        self.q.put(1, photo(1))
        self.assertTrue(w.step())
        self.assertEqual(self.source(w).take(5), [{"id": "tg.1", "kind": "text", "text": work.FILE_FAIL + "\nbir not"}])
        self.assertFalse(w.stopped(1))

    def test_queued_cancel_is_skipped_without_a_line(self):
        w = self.worker()
        self.q.put(1, photo(1))
        self.assertIs(w.cancel(1), True)
        self.assertTrue(w.stopped(1))
        src = self.source(w)
        self.assertEqual(src.take(5), [])
        self.assertEqual(src._after, 1)  # skipped and acked, not held back
        self.assertEqual(self.lines, [])

    def test_finished_cancel_is_not_stopped(self):
        w = self.worker()
        self.q.put(1, photo(1))
        self.assertTrue(w.step())
        self.assertEqual(w.cancel(1), "finished")
        self.assertFalse(w.stopped(1))
        self.assertEqual(len(self.source(w).take(5)), 1)

    def test_bad_ids_are_not_stopped(self):
        w = self.worker()
        self.q.put(1, photo(1))
        w.cancel(1)
        for bad in (True, 1.0, "1", None, -1, 2**64, [1]):
            with self.subTest(bad=bad):
                self.assertIs(w.stopped(bad), False)
        self.assertEqual(work.MediaSource(self.q, Cursor(), stopped="nope").take(5)[0]["text"], work.FILE_FAIL + "\nbir not")
        boom = work.MediaSource(self.q, Cursor(), stopped=lambda uid: 1 / 0)
        self.assertEqual(boom.take(5)[0]["text"], work.FILE_FAIL + "\nbir not")  # an unsure check offers the line

    def test_take_during_the_stop_move_offers_nothing(self):
        real, seen, threads = self.q, [], []
        test = self

        class Racy:
            def __getattr__(self, name):
                return getattr(real, name)

            def move(self, uid, state, **kw):
                got = real.move(uid, state, **kw)
                t = threading.Thread(target=lambda: seen.append(test.src.take(5)))
                threads.append(t)
                t.start()  # a second thread takes while the stop still holds its mark
                return got

        self.q = Racy()
        w = self.worker()
        self.src = work.MediaSource(real, Cursor(), stopped=w.stopped)
        real.put(1, photo(1))
        self.assertIs(w.cancel(1), True)
        for t in threads:
            t.join(10)
        self.assertEqual((len(threads), seen), (1, [[]]))
        self.assertEqual(self.src.take(5), [])


class StopMoveRefusedTest(Base):
    """JOBSRC2POL1 F2: a stop counts only when the queue move to failed "stopped" held (or cancel() made it)."""

    def run_stop(self, already_moved):
        real, ends = self.q, []
        test = self

        class Refusing:
            def __getattr__(self, name):
                return getattr(real, name)

            def move(self, uid, state, **kw):
                if state == "failed" and kw.get("reason") == "stopped":
                    if already_moved:
                        real.move(uid, state, **kw)  # cancel() won: the entry is terminal already
                    return None  # the queue refuses this write
                return real.move(uid, state, **kw)

        class Stopping(Client):
            def get_file(self, plan):
                test.w.cancel(1)  # the stop arrives while the item is worked
                return super().get_file(plan)

        self.q = Refusing()
        self.w = self.worker(Stopping(), jobs=NS(end=lambda uid, ok: ends.append((uid, ok))))
        real.put(1, photo(1))
        self.assertTrue(self.w.step())
        self.assertEqual(self.lines, [])  # never a phone line for a stopped item
        self.assertEqual(self.left("talk", "inbox"), [])
        return real, ends

    def test_refused_move_is_not_a_stop_and_the_entry_stays_open(self):
        real, ends = self.run_stop(already_moved=False)
        self.assertIs(self.w.stopped(1), False)
        self.assertIn(real.get(1).state, ("queued", "fetching", "transcribing"))  # retriable, not failed or done
        self.assertEqual(ends, [])

    def test_entry_already_terminal_is_a_stop(self):
        real, ends = self.run_stop(already_moved=True)
        self.assertIs(self.w.stopped(1), True)
        self.assertEqual(real.get(1).state, "failed")
        self.assertEqual(ends, [(1, False)])


class NoticeMarkHeldTest(Base):
    """PPTG1: after a refused move the notice mark is removed only while its folder is held."""

    def refuse(self, held):
        real, test = self.q, self

        class Refusing:
            def __getattr__(self, name):
                return getattr(real, name)

            def move(self, uid, state, **kw):
                if state != "failed":
                    return real.move(uid, state, **kw)
                test.marks = test.left(*work.NOTICE_DIR)  # the mark was written before the move
                if not held:
                    test.w._held = lambda folder: contextlib.nullcontext(False)  # swapped after the mark
                return None

        self.q = Refusing()
        self.w = self.worker(Client(get=telegram_client.Refused("stopped")))
        real.put(1, photo(1))
        self.assertTrue(self.w.step())
        self.assertEqual(len(self.marks), 1)
        self.assertEqual(self.w.counts["move_refused"], 1)
        self.assertEqual(self.lines, [])
        return self.left(*work.NOTICE_DIR)

    def test_notice_mark_kept_when_folder_not_held(self):
        self.assertEqual(self.refuse(held=False), self.marks)

    def test_notice_mark_removed_when_folder_is_held(self):
        self.assertEqual(self.refuse(held=True), [])


class AlbumWordsTest(Base):
    """PK5TGIN1: every caption of an album reaches one turn and no file is added twice. Negatives first."""

    def setUp(self):
        super().setUp()
        from tests import test_tg_media_index as tmx  # it imports this module: only at call time
        self.x = tmx
        store = self.root / "data" / "talk_attachments"
        store.mkdir(parents=True)
        self.ix = talk_attach_index.AttachIndex(
            store, self.root / "talk" / "state" / "attachments.jsonl", tai.Clock(), token=tai.Tokens())
        self.tick = tmx.Tick()

    def album(self, *recs):
        w = self.worker(self.x.Mixed(), attach=self.ix, clock=self.tick)
        self.put(*recs)
        return w, work.MediaSource(self.q, Cursor(), stopped=w.stopped, held=w.held)

    def put(self, *recs):
        for rec in recs:
            self.q.put(rec.message_id, rec)

    def steps(self, w, n):
        for _ in range(n):
            self.assertTrue(w.step())

    def drain(self, src):
        out = []
        for _ in range(20):
            got = src.take(10)
            if not got:
                break
            out += got
            for item in got:
                self.assertTrue(src.ack(item["id"]))
        return out

    def full(self):
        """An album of four files whose turn already went out."""
        g = self.x.gphoto
        w, src = self.album(g(1, caption="bak"), g(2), g(3), g(4))
        self.steps(w, 4)
        self.tick.at += work.GROUP_WAIT
        self.assertEqual([i["id"] for i in self.drain(src)], ["tg.1"])
        return w, src

    def test_fifth_file_without_words_gives_no_turn(self):
        for words in (None, "  "):
            with self.subTest(words=words):
                w, src = self.full()
                self.put(self.x.gphoto(5, caption=words))
                self.steps(w, 1)
                self.assertEqual(self.drain(src), [])
                self.assertEqual(self.lines, [work.CAP_LINE])
                self.q.close()
                self.root = self.root / "b"
                (self.root / "talk" / "state").mkdir(parents=True)
                self.q = talk_tg_media_queue.MediaQueue(self.root / "talk" / "state" / "telegram_media.jsonl")
                self.lines.clear()

    def test_fifth_album_caption_is_offered(self):
        w, src = self.full()
        self.put(self.x.gphoto(5, caption="soru"), self.x.gphoto(6, caption="ikinci"))
        self.steps(w, 2)
        items = self.drain(src)
        self.assertEqual([i["id"] for i in items], ["tg.5", "tg.6"])
        self.assertIn("soru", items[0]["text"])
        self.assertIn("ikinci", items[1]["text"])
        self.assertEqual(self.lines, [work.CAP_LINE])  # one line for the album, none for the sixth
        self.assertEqual(len(self.ix.for_entry("in:pc:tg.5")), 0)

    def test_the_turn_waits_for_the_words_of_a_fifth_file_in_work(self):
        g = self.x.gphoto
        w, src = self.album(g(1, caption="bak"), g(2), g(3), g(4))
        self.steps(w, 4)
        self.put(g(5, caption="soru"))
        seen, move = [], self.q.move

        def between(uid, state, **kw):
            if uid == 5 and state == "failed":
                self.tick.at += work.GROUP_WAIT
                seen.append(src.take(10))  # the core asks while file 5 is on its way out
            return move(uid, state, **kw)
        with mock.patch.object(self.q, "move", between):
            self.steps(w, 1)
        self.assertEqual(seen, [[]])
        self.tick.at += work.GROUP_WAIT
        items = self.drain(src)
        self.assertEqual([i["id"] for i in items], ["tg.1"])
        self.assertIn("soru", items[0]["text"])

    def crash(self, *recs, before=1):
        """The album up to its last file, which dies between bind and done; the worker after the restart."""
        w, _ = self.album(*recs)
        self.steps(w, before)

        def dies(*args, **kw):
            raise KeyboardInterrupt
        with mock.patch.object(w, "_done", dies), self.assertRaises(KeyboardInterrupt):
            w.step()
        w.stop()
        w2 = self.worker(self.x.Mixed(), attach=self.ix, clock=self.tick)
        return w2, work.MediaSource(self.q, Cursor(), stopped=w2.stopped, held=w2.held)

    def bound(self, *uids):
        return [len(self.ix.for_entry("in:pc:tg.%d" % n)) for n in uids]

    def test_other_files_after_a_restart_are_still_added(self):
        g = self.x.gphoto
        w, _ = self.album(g(1, caption="bak"), self.x.gdoc(2))
        self.steps(w, 2)
        w.stop()
        w2 = self.worker(self.x.Mixed(), attach=self.ix, clock=self.tick)
        self.put(self.x.gdoc(3), self.x.gdoc(4, gid="88"), self.x.gdoc(5, gid="99"))
        self.steps(w2, 3)
        self.assertEqual(self.bound(1, 3, 4, 5), [2, 1, 1, 1])  # same name and bytes, but never a resumed file

    def test_resumed_file_of_another_album_is_added(self):
        d = self.x.gdoc
        w, _ = self.album(d(1), d(2, gid="88"))
        self.steps(w, 1)
        with mock.patch.object(w, "_index", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            w.step()  # dies before the bind
        w.stop()
        w2 = self.worker(self.x.Mixed(), attach=self.ix, clock=self.tick)
        self.steps(w2, 1)
        self.assertEqual(self.bound(1, 2), [1, 1])

    def test_resumed_file_of_no_album_is_added(self):
        w, _ = self.album(self.x.gdoc(1, gid=None), self.x.gdoc(2, gid=None))
        self.steps(w, 1)
        with mock.patch.object(w, "_index", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            w.step()
        w.stop()
        w2 = self.worker(self.x.Mixed(), attach=self.ix, clock=self.tick)
        self.steps(w2, 1)
        self.assertEqual(self.bound(1, 2), [1, 1])  # the same file sent twice by itself has two turns

    def test_resumed_file_with_other_bytes_or_name_is_added(self):
        w, _ = self.album(self.x.gdoc(1), self.x.gphoto(2))
        self.steps(w, 1)
        with mock.patch.object(w, "_index", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            w.step()
        w.stop()
        w2 = self.worker(self.x.Mixed(), attach=self.ix, clock=self.tick)
        rec = self.ix.for_entry("in:pc:tg.1")[0]
        entry = self.q.get(2)
        data = self.x.PDF
        one = lambda _: (rec,)  # noqa: E731
        self.assertTrue(w2._has_file(one, entry, data, (rec.name,)))
        self.assertFalse(w2._has_file(one, entry, data, ("baska.pdf",)))
        self.assertFalse(w2._has_file(one, entry, data + b"x", (rec.name,)))
        self.steps(w2, 1)
        self.assertEqual(self.bound(1, 2), [1, 1])

    def test_only_a_resumed_file_of_the_same_album_is_already_held(self):
        """The same bytes under the same name are held by turn 1; every other caller is told to add the file."""
        d = self.x.gdoc
        w, _ = self.album(d(1), d(2), d(3, gid="88"), d(4, gid=None))
        self.steps(w, 1)
        held, data = NS(sha256=hashlib.sha256(self.x.PDF).hexdigest(), name="a.pdf"), self.x.PDF

        def ask(entry, first=self.q.get(1)):
            with mock.patch.object(self.q, "finished", return_value=[first]):
                return w._has_file(lambda _: (held,), entry, data, ("a.pdf",))

        def at(uid, state="fetching"):
            e = self.q.get(uid)
            return NS(update_id=uid, kind=e.kind, descriptor=e.descriptor, state=state)
        self.assertFalse(ask(None))  # no entry given
        self.assertFalse(ask(at(2, "queued")))  # never resumed: the user sent the same file twice
        self.assertFalse(ask(at(3)))  # another album
        self.assertFalse(ask(at(4), first=at(4, "done")))  # no album on either side
        self.assertTrue(ask(at(2)))

    def test_a_broken_queue_answer_adds_the_file(self):
        w, _ = self.album(self.x.gdoc(1), self.x.gdoc(2))
        self.steps(w, 1)
        with mock.patch.object(w, "_index", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            w.step()  # dies before the bind
        w.stop()
        w2 = self.worker(self.x.Mixed(), attach=self.ix, clock=self.tick)
        with mock.patch.object(self.q, "finished", return_value=NS(reason="corrupt")):
            self.steps(w2, 1)
        self.assertEqual(self.bound(1, 2), [1, 1])  # not known: twice is better than lost

    def test_words_of_a_lone_untyped_file_open_no_turn(self):
        exe = wire.Document(7, 1, 1700000000, "doc-1", 9, "application/x-msdownload", "bak", None, None)
        _, src = self.failed(exe)
        self.assertEqual(self.drain(src), [])  # as before: its own line said it

    def test_crash_after_bind_does_not_add_the_file_twice(self):
        for name, kind in (("photo", self.x.gphoto), ("document", self.x.gdoc)):
            with self.subTest(name=name):
                n = 1 if name == "photo" else 11
                gid = "77" if name == "photo" else "88"
                w2, src = self.crash(kind(n, gid=gid, caption="bak"), kind(n + 1, gid=gid, caption="soru"))
                self.assertEqual(self.bound(n), [2])
                self.steps(w2, 1)
                self.assertEqual(self.bound(n, n + 1), [2, 0])
                self.tick.at += work.GROUP_WAIT
                items = self.drain(src)
                mine = [i["text"] for i in items if i["id"] in ("tg.%d" % n, "tg.%d" % (n + 1))]
                self.assertEqual("".join(mine).count("soru"), 1)  # its words are not lost
                w2.stop()

    def failed(self, *recs):
        w, src = self.album(*recs)
        self.steps(w, len(recs))
        self.tick.at += work.GROUP_WAIT
        return w, src

    def test_captions_stay_when_all_files_failed(self):
        big = work.FILE_MAX + 1
        d = self.x.gdoc
        for name, leader in {
            "too big": d(1, caption="bak", size=big),
            "type": wire.Document(7, 1, 1700000000, "doc-1", 9, "application/x-msdownload", "bak", None, "77"),
        }.items():
            for words in ("soru", None):
                with self.subTest(name=name, words=words):
                    _, src = self.failed(leader, d(2, caption=words, size=big))
                    items = self.drain(src)
                    self.assertEqual([i["id"] for i in items], ["tg.1"])
                    self.assertIn("bak", items[0]["text"])
                    self.assertEqual("soru" in items[0]["text"], words == "soru")
                    self.q.close()
                    self.root = self.root / "b"
                    (self.root / "talk" / "state").mkdir(parents=True)
                    self.q = talk_tg_media_queue.MediaQueue(self.root / "talk" / "state" / "telegram_media.jsonl")

    def test_rider_words_stay_when_the_untyped_leader_has_none(self):
        exe = wire.Document(7, 1, 1700000000, "doc-1", 9, "application/x-msdownload", None, None, "77")
        _, src = self.failed(exe, self.x.gdoc(2, caption="soru", size=work.FILE_MAX + 1))
        items = self.drain(src)
        self.assertEqual([i["id"] for i in items], ["tg.1"])
        self.assertIn("soru", items[0]["text"])

    def test_words_of_a_stopped_rider_open_no_turn(self):
        exe = wire.Document(7, 1, 1700000000, "doc-1", 9, "application/x-msdownload", None, None, "77")
        w, src = self.failed(exe, self.x.gdoc(2, caption="soru", size=work.FILE_MAX + 1))
        with mock.patch.object(src, "_is_stopped", lambda uid: uid == 2):
            self.assertEqual(self.drain(src), [])

    def stopped_leader(self, *riders, caption="bak"):
        """An album whose first photo the user stops while it downloads; its riders go on."""
        box = []

        class Stopping(self.x.Mixed):
            def get_file(self, plan):
                if not self.seen:
                    box[0].cancel(1)
                return super().get_file(plan)

        box.append(self.worker(Stopping(), attach=self.ix, clock=self.tick))
        w = box[0]
        self.put(self.x.gphoto(1, caption=caption), *riders)
        self.steps(w, 1 + len(riders))
        self.assertEqual(self.q.get(1).reason, "stopped")
        self.tick.at += work.GROUP_WAIT
        return work.MediaSource(self.q, Cursor(), stopped=w.stopped, held=w.held)

    def test_stopped_leader_with_riders_leaves_no_fail_line_and_no_caption(self):
        src = self.stopped_leader(self.x.gphoto(2, caption="soru"), self.x.gphoto(3))
        items = self.drain(src)
        body = "\n".join(i["text"] for i in items)
        self.assertNotIn(work.FILE_FAIL, body)
        self.assertNotIn("bak", body)
        self.assertEqual(body.count("soru"), 1)  # what was not stopped is still told

    def test_words_of_a_failed_rider_stay_without_the_stopped_leader(self):
        src = self.stopped_leader(self.x.gdoc(2, caption="soru", size=work.FILE_MAX + 1))
        items = self.drain(src)
        self.assertEqual(len(items), 1)
        self.assertNotIn("bak", items[0]["text"])
        self.assertEqual(items[0]["text"].count(work.FILE_FAIL), 1)  # the rider's own line
        self.assertIn("soru", items[0]["text"])

    def test_leader_marked_stopped_later_leaves_only_its_riders(self):
        big = work.FILE_MAX + 1
        d = self.x.gdoc
        _, src = self.failed(d(1, caption="bak", size=big), d(2, caption="soru", size=big))
        with mock.patch.object(src, "_is_stopped", lambda uid: uid == 1):
            items = self.drain(src)
        self.assertEqual([i["id"] for i in items], ["tg.1"])
        self.assertNotIn("bak", items[0]["text"])
        self.assertEqual(items[0]["text"].count(work.FILE_FAIL), 1)
        self.assertIn("soru", items[0]["text"])


if __name__ == "__main__":
    unittest.main()
