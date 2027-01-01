"""TGMEDIAINDEX1: a stored phone photo becomes an attachment of its own turn ("in:pc:tg.<update_id>").
Temp dirs, the fake Telegram client of the TGMEDIAWORK1B tests and fake ports only; no network, no live call."""
import dataclasses
import inspect
import json
import os
import re
import struct
import threading
import unittest
import warnings
from pathlib import Path
from types import SimpleNamespace as NS

from jarvis import brain_turn_manifest, talk_attach_index, talk_core, talk_tg_media_queue
from jarvis import talk_tg_media_work as work
from jarvis import talk_tg_wire
from jarvis import telegram_wire as wire
from jarvis.face import service_host
from jarvis.talk_boundary import ABSENT, OK
from tests import adversarial
from tests import test_face_service_host as fsh
from tests import test_talk_tg_media_in as tmi
from tests import test_talk_tg_media_work as tmw
from tests.test_talk_attach_index import Clock

# signature + IHDR (2x2) + CRC + an empty IDAT: the smallest PNG IMGHEAD1's read_header accepts
PNG = (b"\x89PNG\r\n\x1a\n" + b"\0\0\0\x0dIHDR" + struct.pack(">II", 2, 2) + bytes(5) + bytes(4)
       + b"\0\0\0\0IDAT" + bytes(4))
DEV = "telegram"


class FakeIx:
    """Records every call; bind answers `bound`, everything raises when `boom`."""

    def __init__(self, bound=(), pending=(), boom=False):
        self.calls, self.bound, self.stale, self.boom = [], bound, list(pending), boom

    def _rec(self, *call):
        self.calls.append(call)
        if self.boom:
            raise RuntimeError("index down")

    def pending(self, device):
        self._rec("pending", device)
        return [NS(attachment_id=a) for a in self.stale]

    def remove(self, device, aid):
        self._rec("remove", device, aid)

    def add(self, data, name, origin, device):
        self._rec("add", name, origin, device)
        return NS(attachment_id="new")

    def bind(self, device, entry):
        self._rec("bind", device, entry)
        return self.bound


class Base(tmw.Base):
    def setUp(self):
        super().setUp()
        self.store = self.root / "data" / "talk_attachments"
        self.store.mkdir(parents=True)
        self.ipath = self.root / "talk" / "state" / "attachments.jsonl"
        self.ix = talk_attach_index.AttachIndex(self.store, self.ipath, Clock())

    def run_one(self, rec, payload=PNG, attach=None, queue="q.jsonl"):
        self.q.close()
        self.q = talk_tg_media_queue.MediaQueue(self.root / "talk" / "state" / queue)
        w = self.worker(tmw.Client(payload), attach=attach)
        self.q.put(rec.message_id, rec)
        self.assertTrue(w.step())
        return self.q.get(rec.message_id)


class IndexTest(Base):
    def test_photo_is_added_and_bound_to_its_own_turn(self):  # acceptance 1
        e = self.run_one(tmw.photo(1, size=len(PNG)), attach=self.ix)
        self.assertEqual(e.state, "done")
        recs = self.ix.for_entry("in:pc:tg.1")
        self.assertEqual([(r.kind, r.origin, r.device_id, r.bytes) for r in recs], [("png", DEV, DEV, len(PNG))])
        self.assertTrue(recs[0].name.endswith(".png"))
        self.assertEqual(self.ix.pending(DEV), ())

    def test_item_text_is_unchanged_and_nothing_is_sent(self):  # acceptance 3
        plain = self.run_one(tmw.photo(1, size=len(PNG)), queue="a.jsonl").text
        indexed = self.run_one(tmw.photo(1, size=len(PNG)), attach=self.ix, queue="b.jsonl").text
        self.assertEqual(indexed, plain)
        self.assertRegex(indexed, r"^\[fotoğraf: [^,\]]+, [^\]]+\]\nbir not$")
        self.assertEqual(self.lines, [])

    def test_document_is_never_indexed(self):  # negative 1
        fake = FakeIx()
        for rec, payload in ((tmw.doc(1, size=len(PNG)), PNG), (tmw.doc(2, size=5), b"12345")):
            with self.subTest(uid=rec.message_id):
                self.assertEqual(self.run_one(rec, payload, attach=fake, queue="d%d.jsonl" % rec.message_id).state,
                                 "done")
        self.assertEqual(fake.calls, [])

    def test_over_limit_or_non_image_photo_is_never_indexed(self):  # negative 1, the size and header guards
        fake = FakeIx()
        e = self.run_one(tmw.photo(1, size=work.PHOTO_MAX + 1), attach=fake, queue="o.jsonl")
        self.assertEqual((e.state, e.reason), ("failed", "size_over_cap"))
        e = self.run_one(tmw.photo(2, size=5), b"12345", attach=fake, queue="n.jsonl")
        self.assertEqual(e.state, "done")
        big = self.root / "big.png"
        big.write_bytes(PNG)
        os.truncate(big, work.PHOTO_MAX + 1)  # a valid header, one byte over the cap (C11)
        self.worker(attach=fake)._index(big, "big.png", 3)
        self.assertEqual(fake.calls, [])

    def test_no_index_is_the_old_worker(self):
        e = self.run_one(tmw.photo(1, size=len(PNG)))
        self.assertEqual(e.state, "done")
        self.assertFalse(self.ipath.exists())

    def test_stale_pending_is_cleared_and_a_refused_bind_takes_the_record_back(self):  # guards
        fake = FakeIx(bound=talk_attach_index.Refused("x"),
                      pending=["old"])
        self.run_one(tmw.photo(1, size=len(PNG)), attach=fake)
        self.assertEqual([c[0] for c in fake.calls], ["pending", "remove", "add", "bind", "remove"])
        self.assertEqual((fake.calls[1][2], fake.calls[3][2], fake.calls[4][2]), ("old", "in:pc:tg.1", "new"))
        ok = FakeIx(bound=())
        self.run_one(tmw.photo(2, size=len(PNG)), attach=ok, queue="ok.jsonl")
        self.assertEqual([c[0] for c in ok.calls], ["pending", "add", "bind"])

    def test_real_stale_pending_never_rides_the_new_turn(self):
        self.ix.add(PNG, "left.png", DEV, DEV)
        self.run_one(tmw.photo(1, size=len(PNG)), attach=self.ix)
        self.assertEqual(len(self.ix.for_entry("in:pc:tg.1")), 1)
        self.assertEqual(self.ix.pending(DEV), ())

    def test_a_broken_index_never_stops_the_item(self):
        e = self.run_one(tmw.photo(1, size=len(PNG)), attach=FakeIx(boom=True))
        self.assertEqual(e.state, "done")
        self.assertTrue(e.text.startswith("[fotoğraf: "))

    def test_hostile_names_never_raise(self):  # adversarial input at the _index boundary
        path = self.root / "p.png"
        path.write_bytes(PNG)
        w = self.worker(attach=self.ix)
        closed = (work.BOUND, work.NO_TURN_FILE)  # V2TGDOCIN1FIX3: a photo never answers None, nor NOT_BOUND
        adversarial.each(self, adversarial.HOSTILE_PATH_PARTS, lambda name: self.assertIn(w._index(path, name, 9), closed))
        adversarial.each(self, [None, 5, b"x.png", ""], lambda name: self.assertIn(w._index(path, name, 9), closed))
        for r in self.ix.for_entry("in:pc:tg.9"):  # every stored name is a plain file name
            self.assertFalse(set(r"/\:") & set(r.name), r.name)

    def test_stored_path_never_appears(self):  # negative 4
        e = self.run_one(tmw.photo(1, size=len(PNG)), attach=self.ix)
        src = work.MediaSource(self.q, tmw.Cursor())
        shown = [e.text, repr(self.lines), repr(src.take(5)), self.ipath.read_text(encoding="utf-8")]
        for text in shown:
            self.assertNotIn(str(self.root), text)
            self.assertNotIn(self.root.as_posix(), text)
            self.assertNotIn("tg_media", text.replace("telegram_media", ""))

    def test_later_turn_manifest_never_holds_the_earlier_photo(self):  # negative 3
        self.run_one(tmw.photo(1, size=len(PNG)), attach=self.ix)
        first = brain_turn_manifest._doc("in:pc:tg.1", self.ix)["attachments"]
        self.assertEqual(len(first), 1)
        self.assertEqual(brain_turn_manifest._doc("in:pc:tg.2", self.ix)["attachments"], [])
        self.assertEqual(brain_turn_manifest._doc("in:pc:abc", self.ix)["attachments"], [])


PDF = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n"


class Tick:
    """The worker's injected clock: the test moves it, nothing sleeps."""

    def __init__(self):
        self.at = 100

    def __call__(self):
        return self.at


class Mixed(tmw.Client):
    """Answers a photo id with a PNG and a document id with a PDF."""

    def download(self, value, sink):
        self.payload = PDF if self.seen[-1].startswith("doc") else PNG
        return super().download(value, sink)


def parse(update):
    return wire.parse_update(json.dumps(update).encode("utf-8"), {tmi.CHAT})


def gphoto(n, gid="77", caption=None, chat=7):
    return wire.Photo(chat, n, 1700000000, "photo-%d" % n, len(PNG), None, caption, gid)


def gdoc(n, gid="77", caption=None, size=len(PDF)):
    return wire.Document(7, n, 1700000000, "doc-%d" % n, size, "application/pdf", caption, None, gid)


class AlbumTest(Base):
    """V2TGSILENT1FIX F8: several files sent at once are ONE turn that has seen all of them. Negatives first."""

    def album(self, *recs, client=None):
        self.tick = Tick()
        w = self.worker(client or Mixed(), attach=self.ix, clock=self.tick)
        for rec in recs:
            self.q.put(rec.message_id, rec)
        return w, self.source(w)

    def source(self, w):
        return work.MediaSource(self.q, tmw.Cursor(), stopped=w.stopped, held=w.held)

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

    def test_a_group_id_of_another_chat_binds_nothing(self):
        w, src = self.album(gphoto(1, caption="bak"), gphoto(2, chat=8))
        self.assertTrue(w.step())
        self.assertTrue(w.step())
        self.assertEqual(sorted(w._groups), [(7, "77"), (8, "77")])
        self.assertIsNone(work._rides(self.q.get(2)))
        self.tick.at += work.GROUP_WAIT
        first = src.take(10)[0]
        self.assertEqual((first["id"], first["text"]), ("tg.1", self.q.get(1).text))  # nothing of file 2 in it
        self.assertEqual(len(self.ix.for_entry("in:pc:tg.1")), 1)

    def test_a_broken_id(self):
        for bad in ("12a", "", "1" * (wire.GROUP_ID_MAX + 1), " 12", "-1", "\u0661\u0662", 12, True, None, ["1"]):
            with self.subTest(bad=bad):
                rec = parse(tmi.photo(1, media_group_id=bad))
                self.assertEqual((type(rec), rec.media_group_id), (wire.Photo, None))  # the file is never refused
                rec = parse(tmi.document(1, media_group_id=bad))
                self.assertEqual((type(rec), rec.media_group_id), (wire.Document, None))
        self.assertEqual(parse(tmi.photo(1, media_group_id="1" * wire.GROUP_ID_MAX)).media_group_id, "1" * 32)
        self.assertEqual(parse(tmi.document(1, media_group_id="0123")).media_group_id, "0123")
        self.assertFalse(hasattr(parse(tmi.voice(1, media_group_id="77")), "media_group_id"))  # a voice note has no album
        for n, bad in enumerate(("12a", "", 12, "1" * 33), 1):  # the queue: a wrong one is no line
            self.assertIs(type(self.q.put(n, dataclasses.replace(gphoto(n), media_group_id=bad))),
                          talk_tg_media_queue.Refused)
            self.assertIs(type(self.q.put(n + 10, dataclasses.replace(gdoc(n + 10), media_group_id=bad))),
                          talk_tg_media_queue.Refused)
        w, src = self.album(gphoto(1, gid=None), gphoto(2, gid=None))  # no id: two turns, as today
        self.assertTrue(w.step())
        self.assertTrue(w.step())
        self.assertEqual([i["id"] for i in src.take(10)], ["tg.1", "tg.2"])
        self.assertEqual(w._groups, {})

    def test_the_queue_line_carries_the_id_as_one_optional_key(self):
        path = self.root / "talk" / "state" / "g.jsonl"
        q = talk_tg_media_queue.MediaQueue(path)
        q.put(1, gphoto(1, gid=None))
        q.put(2, gdoc(2, gid="77"))
        q.close()
        raw = path.read_bytes()
        self.assertEqual(raw.count(b"media_group_id"), 1)  # a file without an album writes the line of today
        q = talk_tg_media_queue.MediaQueue(path)
        self.assertEqual([q.get(n).descriptor.media_group_id for n in (1, 2)], [None, "77"])
        q.close()
        for bad in (b'"7x"', b"77", b"null"):  # a wrong one is no line
            with self.subTest(bad=bad):
                broken = self.root / "talk" / "state" / ("b%d.jsonl" % len(bad))
                self.assertIn(b'"media_group_id":"77"', raw.replace(b": ", b":"))
                broken.write_bytes(raw.replace(b": ", b":").replace(b'"media_group_id":"77"', b'"media_group_id":' + bad))
                q = talk_tg_media_queue.MediaQueue(broken)
                self.assertIs(type(q.get(2)), talk_tg_media_queue.Refused)
                q.close()

    def test_one_file_of_three_fails(self):
        w, src = self.album(gphoto(1, caption="bak"), gdoc(2, size=work.FILE_MAX + 1), gphoto(3))
        for _ in range(3):
            self.assertTrue(w.step())
        self.assertEqual((self.q.get(2).state, self.q.get(2).reason), ("failed", "g1_size"))
        self.assertEqual(self.lines, [work.SIZE_LINE])  # the failed file has its line
        self.assertEqual(src.take(10), [])  # the album may still get a file
        self.tick.at += work.GROUP_WAIT
        items = self.drain(src)
        self.assertEqual([i["id"] for i in items], ["tg.1"])  # the turn goes on with the others, once
        text = items[0]["text"]
        self.assertEqual((text.count("[fotoğraf: "), text.count(work.FILE_FAIL), text.count("bak")), (2, 1, 1))
        self.assertEqual(len(self.ix.for_entry("in:pc:tg.1")), 2)
        self.assertEqual(self.drain(src), [])

    def test_a_restart_between_file_two_and_three(self):
        w, src = self.album(gphoto(1, caption="bak"), gphoto(2))
        self.assertTrue(w.step())
        self.assertTrue(w.step())
        self.assertEqual(src.take(10), [])
        w.stop()
        w2 = self.worker(Mixed(), attach=self.ix, clock=self.tick)  # the new start knows no album
        self.q.put(3, gphoto(3, caption="geç"))
        src2 = self.source(w2)
        first = self.drain(src2)
        self.assertEqual([i["id"] for i in first], ["tg.1"])  # at once, with the two files that finished
        self.assertEqual((first[0]["text"].count("[fotoğraf: "), len(self.ix.for_entry("in:pc:tg.1"))), (2, 2))
        self.assertTrue(w2.step())
        self.assertIsNone(work._rides(self.q.get(3)))
        self.tick.at += work.GROUP_WAIT
        late = self.drain(src2)  # the late file is its own turn, as today: never a second answer for 1 and 2
        self.assertEqual([(i["id"], i["text"]) for i in late], [("tg.3", self.q.get(3).text)])
        self.assertEqual(len(self.ix.for_entry("in:pc:tg.3")), 1)

    def test_ten_files_over_the_cap(self):
        self.assertEqual((work.GROUP_CAP, work.CAP_LINE), (talk_attach_index.MAX_PENDING, "ilk 4 dosyayı aldım"))
        recs = [gphoto(n, caption="soru" if n == 6 else None) for n in range(1, 15)]
        w, src = self.album(*recs)
        for _ in recs:
            self.assertTrue(w.step())
        self.assertEqual(self.lines, [work.CAP_LINE])  # one line for the ten, none lost without it
        self.assertEqual(len(self.client.seen), work.GROUP_CAP)  # the ten are never downloaded
        self.assertEqual([self.q.get(n).reason for n in (5, 6, 14)], ["g1_cap", "g1_more", "g1_more"])
        items = self.drain(src)  # the cap completes the album: no wait
        self.assertEqual([i["id"] for i in items], ["tg.1"])
        self.assertEqual((items[0]["text"].count("[fotoğraf: "), items[0]["text"].count("soru")), (4, 1))
        self.assertNotIn(work.FILE_FAIL, items[0]["text"])
        self.assertEqual(len(self.ix.for_entry("in:pc:tg.1")), 4)
        self.assertEqual(self.drain(src), [])

    def test_a_photo_and_a_pdf_in_one_group(self):
        w, src = self.album(gphoto(1, caption="bir"), gdoc(2, caption="iki"))
        self.assertTrue(w.step())
        self.assertTrue(w.step())
        self.assertEqual(src.take(10), [])
        self.tick.at += work.GROUP_WAIT
        items = self.drain(src)
        self.assertEqual([i["id"] for i in items], ["tg.1"])
        text = items[0]["text"]
        self.assertRegex(text, r"\A\[fotoğraf: [^\n]*\]\nbir\n\[dosya: [^\n]*\]\niki\Z")  # both captions, in order
        self.assertEqual(sorted(r.kind for r in self.ix.for_entry("in:pc:tg.1")), ["pdf", "png"])
        self.assertEqual(self.lines, [])

    def test_a_single_file_behaves_exactly_as_before(self):
        w, src = self.album(gphoto(1, gid=None, caption="x"), gphoto(2, caption="x"))
        self.assertTrue(w.step())
        plain = self.q.get(1)
        self.assertEqual([(i["id"], i["text"]) for i in src.take(10)], [("tg.1", plain.text)])  # no wait at all
        self.assertTrue(src.ack("tg.1"))
        self.assertTrue(w.step())
        self.assertEqual(src.take(10), [])  # an album of one waits GROUP_WAIT for a second file
        self.tick.at += work.GROUP_WAIT - 1
        self.assertEqual(src.take(10), [])
        self.tick.at += 1
        alone = src.take(10)
        self.assertEqual([i["id"] for i in alone], ["tg.2"])
        self.assertEqual(alone[0]["text"].split(", ", 1)[1], plain.text.split(", ", 1)[1])  # the text of a single file
        self.assertEqual((work.GROUP_WAIT, self.lines), (3, []))
        self.assertEqual([len(self.ix.for_entry("in:pc:tg.%d" % n)) for n in (1, 2)], [1, 1])

    def test_held_never_holds_what_leads_no_open_album_and_never_raises(self):
        w, src = self.album(gphoto(1), gphoto(5))
        self.assertTrue(w.step())
        for uid in (None, "1", 1.0, 99, True, [1]):
            self.assertIs(w.held(uid), False)
        self.assertIs(w.held(1), True)
        self.tick.at = None  # a broken clock: the turn is offered, not held for ever
        self.assertIs(w.held(1), False)
        self.tick.at = 100
        self.assertIs(w.held(1), False)  # closed for good
        self.assertTrue(w.step())  # so the next file of the album leads its own turn
        self.assertIsNone(work._rides(self.q.get(5)))
        self.assertEqual([i["id"] for i in work.MediaSource(self.q, tmw.Cursor(), held="no").take(10)], ["tg.1", "tg.5"])
        boom = work.MediaSource(self.q, tmw.Cursor(), held=lambda uid: 1 // 0)
        self.assertEqual([i["id"] for i in boom.take(10)], ["tg.1", "tg.5"])  # an unsure check offers the turn
        self.assertIn("held=worker.held", inspect.getsource(talk_tg_wire))

    def test_a_rider_is_read_from_an_album_file_only(self):
        d = NS(media_group_id="77", chat_id=7, caption=None)
        ride = lambda uid, desc, **kw: work._rides(NS(update_id=uid, kind="photo", descriptor=desc, **kw))  # noqa: E731
        self.assertEqual(ride(2, d, state="done", text="+tg.1\n[x]", reason=None), (1, ""))
        self.assertEqual(ride(2, d, state="failed", text=None, reason="g1_type"), (1, "type"))
        self.assertIsNone(ride(2, NS(media_group_id=None, chat_id=7), state="done", text="+tg.1\n[x]", reason=None))
        self.assertIsNone(ride(1, d, state="done", text="+tg.1\n[x]", reason=None))  # never its own or a later leader
        self.assertIsNone(ride(2, d, state="failed", text=None, reason="g1_other"))
        self.assertIsNone(ride(2, d, state="done", text="[x]\n+tg.1\n", reason=None))
        self.assertIsNone(work._group_of(NS(kind="voice", descriptor=d)))
        self.assertEqual(work._line("photo", "g1_cap"), work.CAP_LINE)
        self.assertEqual(work._line("voice", "g1_cap"), work._line("voice", "error"))

    def test_closed_albums_are_forgotten_past_the_bound(self):
        recs = [gphoto(n, gid=str(n)) for n in range(1, work.GROUPS_MAX + 4)]
        w, _ = self.album(*recs)
        for rec in recs:
            self.assertTrue(w.step())
            self.tick.at += work.GROUP_WAIT
            self.assertIs(w.held(rec.message_id), False)
        self.assertEqual((len(w._groups), len(w._leads)), (work.GROUPS_MAX, work.GROUPS_MAX))

    def test_worker_and_taker_race_gives_one_turn_with_every_file(self):  # CK10: two threads, one album
        recs = [gphoto(1, caption="bak"), gdoc(2), gphoto(3)]
        w, src = self.album(*recs)
        early, go, end = [], threading.Event(), threading.Event()

        def taker():
            go.wait(5)
            while not end.is_set():
                early.extend(src.take(10))

        t = threading.Thread(target=taker)
        t.start()
        go.set()
        for _ in recs:
            self.assertTrue(w.step())
        end.set()
        t.join(10)
        self.assertFalse(t.is_alive())
        self.assertEqual(early, [])  # the clock stood still: no turn before the album was complete
        self.tick.at += work.GROUP_WAIT
        items = self.drain(src)
        self.assertEqual([i["id"] for i in items], ["tg.1"])
        self.assertEqual(len(self.ix.for_entry("in:pc:tg.1")), 3)


class RaceTest(Base):
    def test_media_worker_and_window_thread_share_one_index(self):  # negative 2, acceptance 4
        path = self.root / "p.png"
        path.write_bytes(PNG)
        w = self.worker(attach=self.ix)
        gate, errors = threading.Barrier(2), []

        def phone():
            gate.wait()
            for i in range(100):
                w._index(path, "p.png", i)

        def window():
            gate.wait()
            for i in range(100):
                rec = self.ix.add(PNG, "w%d.png" % i, "local", "pc")
                if type(self.ix.bind("pc", "in:pc:w%d" % i)) is not tuple:
                    errors.append(i)
                if not hasattr(rec, "attachment_id"):
                    errors.append(rec)

        threads = [threading.Thread(target=phone), threading.Thread(target=window)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        self.assertEqual(errors, [])
        entries = ["in:pc:tg.%d" % i for i in range(100)] + ["in:pc:w%d" % i for i in range(100)]
        live = [tuple(r.attachment_id for r in self.ix.for_entry(e)) for e in entries]
        again = talk_attach_index.AttachIndex(self.store, self.ipath, Clock())
        loaded = [tuple(r.attachment_id for r in again.for_entry(e)) for e in entries]
        self.assertEqual(loaded, live)
        self.assertEqual([len(x) for x in loaded], [1] * 200)  # nothing lost
        self.assertEqual(len({x[0] for x in loaded}), 200)  # nothing doubled
        self.assertEqual((again.pending(DEV), again.pending("pc")), ((), ()))


class FreshRootTest(tmw.Base):
    """TGMEDIAINDEX1FIX F2: the real host makes the store root itself; no test pre-creates data/talk_attachments."""

    def host(self):
        parts, _state = fsh.fakes([], wall=lambda: 1_800_000_000.0)  # 11:00 in Istanbul, not the hour of the run
        host = service_host.build(self.root, fsh.config(remote_bind=fsh.REMOTE), parts)
        self.assertIsNone(host.start())
        self.addCleanup(host.stop)
        return host

    def test_fresh_root_host_binds_a_phone_photo(self):  # GERÇEK KURULUMLAR: the Predator service, acceptance 1
        store = self.root / "data" / "talk_attachments"
        self.assertFalse(store.exists())
        host = self.host()
        self.assertTrue(store.is_dir())
        w = self.worker(tmw.Client(PNG), attach=host._attach)
        rec = tmw.photo(1, size=len(PNG))
        self.q.put(rec.message_id, rec)
        self.assertTrue(w.step())
        self.assertEqual(self.q.get(rec.message_id).state, "done")
        self.assertEqual([(r.kind, r.device_id) for r in host._attach.for_entry("in:pc:tg.1")], [("png", DEV)])

    def test_store_root_that_cannot_be_made_is_no_index_and_still_serves(self):  # fail closed
        (self.root / "data").mkdir()
        (self.root / "data" / "talk_attachments").write_bytes(b"")  # a file where the folder goes: mkdir raises
        host = self.host()
        self.assertIsNone(host._attach)


class Ports:
    def __init__(self, items):
        self.items, self.asked = list(items), []
        self.clock = NS(now=lambda: NS(now=5))
        self.log = NS(read=lambda: (), get=lambda key: ABSENT, append=lambda line: OK)
        self.inbox = NS(take=self.take, ack=lambda handle: None)
        self.brain = NS(ask=self.ask)
        self.view = NS(publish=lambda model: None)

    def take(self, n):
        out, self.items = self.items, []
        return out

    def ask(self, question, entry=None):
        self.asked.append(entry)
        return NS(refused=False, text="tamam")


class CoreEntryTest(unittest.TestCase):
    def test_phone_turn_carries_its_own_key(self):  # acceptance 2
        items = [NS(item_id=i, kind="text", text="[fotoğraf: a.jpg, 1 KB]", refused=False, handle=i)
                 for i in ("tg.7", "abc")]
        ports = Ports(items)
        talk_core.Core(ports, NS(budget=40, max_pc=5, refused=False)).step()
        self.assertEqual(ports.asked, ["in:pc:tg.7", "in:pc:abc"])

    def test_entry_is_only_the_log_key(self):  # GİRDİ: entry_id only from the turn's own log key
        self.assertEqual(work.TG_ENTRY % 7, "in:pc:" + "tg.7")
        src = inspect.getsource(work.Worker._index)
        self.assertEqual(re.findall(r"TG_ENTRY % (\w+)", src), ["key"])
        # V2TGSILENT1FIX: the key is the own log key or, for an album rider, the log key of the album's first file
        self.assertEqual(re.findall(r"\bkey = (.+)", src), ["uid if lead is None else lead"])
        self.assertEqual(re.findall(r"\blead = (.+?)  #", src), ["self._lead"])


class WiringTest(unittest.TestCase):
    def test_one_index_reaches_the_worker_and_the_brain(self):  # GERÇEK KURULUMLAR (K33)
        src = Path(service_host.__file__).read_text(encoding="utf-8")
        self.assertEqual(src.count("talk_attach_index.AttachIndex("), 1)
        self.assertIn("make_brain(root, self._config, self._attach, pick, warm.is_open, records.wrote)", src)
        self.assertIn("attach=self._attach)", src)
        self.assertEqual(src.count("build_port("), 1)  # one build site (brain_standby.pair calls it twice)
        self.assertIn("config, root, attachments=attachments, out_root=job_sources.out_root, **own))", src)  # BRAINSTANDBY1: built twice via brain_standby.pair
        wire_src = Path(talk_tg_wire.__file__).read_text(encoding="utf-8")
        self.assertIsNone(inspect.signature(talk_tg_wire.build).parameters["attach"].default)
        self.assertEqual(wire_src.count("attach=attach,"), 1)  # Worker(...)
        self.assertIn("transcriber, halt, attach, jobs,\n                      phone_approve_on=phone_approve_on)",
                      wire_src)  # build -> _build
        self.assertIsNone(inspect.signature(work.Worker).parameters["attach"].default)


class ImportTest(unittest.TestCase):
    def test_module_imports_without_syntax_warning(self):  # TESTWARN1: no invalid escape sequence
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            compile(Path(__file__).read_text(encoding="utf-8"), __file__, "exec")


if __name__ == "__main__":
    unittest.main()
