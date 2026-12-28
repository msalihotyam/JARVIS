"""TGMEDIAINDEX1: a stored phone photo becomes an attachment of its own turn ("in:pc:tg.<update_id>").
Temp dirs, the fake Telegram client of the TGMEDIAWORK1B tests and fake ports only; no network, no live call."""
import inspect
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
from jarvis.face import service_host
from jarvis.talk_boundary import ABSENT, OK
from tests import adversarial
from tests import test_face_service_host as fsh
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
        parts, _state = fsh.fakes([])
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
        self.assertEqual(re.findall(r"TG_ENTRY % (\w+)", src), ["uid"])


class WiringTest(unittest.TestCase):
    def test_one_index_reaches_the_worker_and_the_brain(self):  # GERÇEK KURULUMLAR (K33)
        src = Path(service_host.__file__).read_text(encoding="utf-8")
        self.assertEqual(src.count("talk_attach_index.AttachIndex("), 1)
        self.assertIn("make_brain(root, self._config, self._attach, pick)", src)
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
