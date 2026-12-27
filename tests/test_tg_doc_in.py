"""V2TGDOCIN1 (V2HUNT2 F1, F7): a document sent from the phone becomes an attachment of its own turn under
the sender's own file name, and a type the plan does not accept gets its own phone line and no turn.
Temp dirs, the fake Telegram client of the TGMEDIAWORK1B tests and the TGMEDIAINDEX1 index harness only;
no network, no live call, no wall clock."""
import dataclasses
import json
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

from jarvis import talk_attach_index
from jarvis import talk_tg_media_work as work
from jarvis import telegram_client
from jarvis import telegram_wire as wire
from tests import adversarial
from tests import test_talk_tg_media_work as tmw
from tests import test_tg_media_index as tmi
from tests.test_talk_attach_index import Clock

PDF = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n"
ZIP = b"PK\x03\x04" + bytes(26)
DEV = "telegram"
OWN = "Şirket Özeti 2026.pdf"


def doc(n, size=len(PDF), mime="application/pdf", caption=None, name=None):
    return wire.Document(7, n, 1700000000, "doc-%d" % n, size, mime, caption, name)


class Named:
    """The real queue, except that every entry it hands the worker carries the sender's file name: the
    queue's own line does not keep file_name on this base (the report's OPEN ISSUES)."""

    def __init__(self, queue, name):
        self._queue, self._name = queue, name

    def __getattr__(self, attr):
        return getattr(self._queue, attr)

    def _named(self, got):
        if not isinstance(got, list):
            return got
        return [dataclasses.replace(e, descriptor=dataclasses.replace(e.descriptor, file_name=self._name))
                for e in got]

    def pending(self, limit):
        return self._named(self._queue.pending(limit))

    def unfinished(self, limit):
        return self._named(self._queue.unfinished(limit))


class Base(tmi.Base):
    def run_named(self, rec, name, payload=PDF, attach=None):
        w = self.worker(tmw.Client(payload), attach=attach)
        w._q = Named(self.q, name)
        self.q.put(rec.message_id, rec)
        self.assertTrue(w.step())
        return self.q.get(rec.message_id)

    def take(self):
        cursor = tmw.Cursor()
        return work.MediaSource(self.q, cursor).take(5), cursor


class UnsupportedTypeTest(Base):  # F7, negatives first
    def test_unsupported_type_gets_its_own_line_and_no_turn(self):  # F7's named test
        e = self.run_one(doc(1, mime="application/zip", caption="bak"), ZIP, attach=self.ix)
        self.assertEqual((e.state, e.reason), ("failed", "mime_not_allowed"))
        self.assertEqual(self.lines, [work.TYPE_LINE])
        self.assertNotEqual(work.TYPE_LINE, work.FILE_LINE)
        items, _ = self.take()
        self.assertEqual(items, [])  # no turn for a file nobody read
        self.assertEqual(self.ix.for_entry("in:pc:tg.1"), ())
        self.assertEqual(self.client.seen, [])  # nothing was fetched

    def test_name_that_contradicts_the_type_is_the_same_refusal(self):
        e = self.run_named(doc(1), "rapor.exe", attach=self.ix)
        self.assertEqual((e.state, e.reason), ("failed", "mime_name_mismatch"))
        self.assertEqual(self.lines, [work.TYPE_LINE])
        self.assertEqual(self.take()[0], [])
        self.assertEqual(self.ix.for_entry("in:pc:tg.1"), ())

    def test_refused_type_does_not_hold_back_the_next_turn(self):
        self.run_one(doc(1, mime="application/zip"), ZIP)
        w = self.worker(tmw.Client(PDF))
        self.q.put(2, doc(2, caption="ikinci"))
        self.assertTrue(w.step())
        src = work.MediaSource(self.q, tmw.Cursor())
        items = src.take(5)
        self.assertEqual([i["id"] for i in items], ["tg.2"])
        self.assertTrue(src.ack("tg.2"))
        self.assertEqual(src.take(5), [])  # the cursor moved past both

    def test_fetch_failure_keeps_its_line_and_its_turn(self):
        w = self.worker(tmw.Client(PDF, down=telegram_client.Failed("network")))
        self.q.put(1, doc(1, caption="bak"))
        self.assertTrue(w.step())
        e = self.q.get(1)
        self.assertEqual(e.state, "failed")
        self.assertNotIn(e.reason, work.TYPE_REASONS)
        self.assertEqual(self.lines, [work.FILE_LINE])
        self.assertEqual(self.take()[0], [{"id": "tg.1", "kind": "text", "text": work.FILE_FAIL + "\nbak"}])

    def test_line_per_kind_and_reason(self):
        for reason in sorted(work.TYPE_REASONS):
            with self.subTest(reason=reason):
                self.assertEqual(work._line("document", reason), work.TYPE_LINE)
                self.assertEqual(work._line("photo", reason), work.TYPE_LINE)
                self.assertEqual(work._line("voice", reason), work.VOICE_LINE)  # a voice note keeps its line
        for reason in sorted(work.SIZE_REASONS):
            self.assertEqual(work._line("document", reason), work.SIZE_LINE)
        for reason in ("download", "store", "error", "refused", "", None):
            self.assertEqual(work._line("document", reason), work.FILE_LINE)
        self.assertEqual(len({work.TYPE_LINE, work.FILE_LINE, work.SIZE_LINE, work.VOICE_LINE}), 4)

    def test_only_a_failed_file_with_a_type_reason_has_no_turn(self):
        entry = lambda **kw: NS(**dict(dict(state="failed", kind="document", reason="mime_not_allowed"), **kw))  # noqa: E731
        self.assertTrue(work._untyped(entry()))
        self.assertTrue(work._untyped(entry(reason="mime_name_mismatch")))
        self.assertFalse(work._untyped(entry(kind="voice")))  # a failed voice note still tells the brain
        self.assertFalse(work._untyped(entry(state="done")))
        for reason in ("download", "size_over_cap", "stopped", None):
            self.assertFalse(work._untyped(entry(reason=reason)))

    def test_failed_voice_with_a_type_reason_still_gets_a_turn(self):
        self.q.put(1, tmw.voice(1))
        self.q.move(1, "fetching")
        self.assertEqual(self.q.move(1, "failed", reason="mime_not_allowed").state, "failed")
        self.assertEqual(self.take()[0], [{"id": "tg.1", "kind": "text", "text": work.VOICE_FAIL}])


class DocumentTurnTest(Base):  # F1
    def test_mismatched_bytes_are_stored_but_never_indexed(self):  # negative: the _fits guard, per kind
        cases = (("application/pdf", tmi.PNG), ("application/pdf", b"12345"), ("text/plain", b"a\x00b"),
                 ("text/plain", b"\xff\xfe bozuk"), ("application/json", ZIP), ("image/png", PDF),
                 ("image/jpeg", tmi.PNG),
                 ("application/vnd.openxmlformats-officedocument.wordprocessingml.document", PDF))
        fake = tmi.FakeIx()
        for n, (mime, payload) in enumerate(cases, 1):
            with self.subTest(mime=mime, payload=payload[:6]):
                e = self.run_one(doc(n, size=len(payload), mime=mime), payload, attach=fake, queue="m%d.jsonl" % n)
                self.assertEqual(e.state, "done")
                self.assertTrue(e.text.startswith("[dosya: %d." % n))
        self.assertEqual(fake.calls, [])
        self.assertEqual(self.lines, [])

    def test_fits_reads_each_kind(self):
        yes = (("pdf", PDF), ("docx", ZIP), ("xlsx", ZIP), ("pptx", ZIP), ("txt", b""), ("md", "ğüş".encode()),
               ("csv", b"a,b\n"), ("json", b"{}"), ("png", tmi.PNG))
        no = (("pdf", b" %PDF-"), ("docx", b"PK\x05\x06"), ("txt", b"\x00"), ("csv", b"\xc3"), ("jpg", tmi.PNG),
              ("webp", PDF), ("png", b""), ("exe", b"MZ"), (None, PDF))
        for kind, data in yes:
            self.assertIs(work._fits(kind, data), True, kind)
        for kind, data in no:
            self.assertIs(work._fits(kind, data), False, kind)

    def test_document_over_the_index_cap_is_never_indexed(self):  # negative: the INDEX_MAX guard
        big = self.root / "big.pdf"
        big.write_bytes(PDF)
        fake = tmi.FakeIx()
        w = self.worker(attach=fake)
        with open(big, "r+b") as f:
            f.truncate(work.INDEX_MAX + 1)  # a valid head, one byte over the cap
        self.assertIsNone(w._index(big, "big.pdf", 3, ("big.pdf", "pdf")))
        self.assertEqual(fake.calls, [])
        with open(big, "r+b") as f:
            f.truncate(work.INDEX_MAX)  # at the cap it is asked
        self.assertIsNone(w._index(big, "big.pdf", 3, ("big.pdf", "pdf")))
        self.assertEqual([c[0] for c in fake.calls], ["pending", "add", "bind"])
        self.assertEqual(work.INDEX_MAX, talk_attach_index.MAX_FILE)

    def test_a_broken_index_never_stops_the_document(self):
        e = self.run_one(doc(1), PDF, attach=tmi.FakeIx(boom=True))
        self.assertEqual((e.state, e.text), ("done", "[dosya: 1.pdf, %d B]" % len(PDF)))

    def test_no_index_is_the_old_worker(self):
        e = self.run_one(doc(1), PDF)
        self.assertEqual((e.state, e.text), ("done", "[dosya: 1.pdf, %d B]" % len(PDF)))
        self.assertFalse(self.ipath.exists())

    def test_non_string_own_name_never_reaches_the_plan(self):  # the _plan guard
        seen = []
        plan = lambda desc, **kw: seen.append(dict(desc)) or "plan"  # noqa: E731
        for odd in (None, 5, b"a.pdf", ["a.pdf"], {"a": 1}, 1.5, True):
            entry = NS(kind="document", update_id=1, descriptor=NS(file_id="f", file_size=5, mime_type="application/pdf",
                                                                   file_name=odd))
            self.assertEqual(work._plan(entry, plan), "plan")
            self.assertNotIn("file_name", seen[-1])
        for kind in ("photo", "voice"):  # only a document has an own name
            entry = NS(kind=kind, update_id=1, descriptor=NS(file_id="f", file_size=5, mime_type="audio/ogg",
                                                             duration=3, file_name="a.pdf"))
            work._plan(entry, plan)
            self.assertNotIn("file_name", seen[-1])
        entry = NS(kind="document", update_id=1, descriptor=NS(file_id="f", file_size=5, mime_type="application/pdf",
                                                               file_name="a.pdf"))
        work._plan(entry, plan)
        self.assertEqual(seen[-1]["file_name"], "a.pdf")

    def test_own_name_or_the_stored_one(self):
        self.assertEqual(work._own("a.pdf", "1.pdf", ".pdf"), "a.pdf")
        self.assertEqual(work._own("A.PDF", "1.pdf", ".pdf"), "A.PDF")
        self.assertEqual(work._own("not", "1.pdf", ".pdf"), "not.pdf")
        for odd in (None, "", 5, b"a.pdf", ["a.pdf"]):
            self.assertEqual(work._own(odd, "1.pdf", ".pdf"), "1.pdf")

    def test_hostile_own_names_never_raise_and_never_name_a_path(self):  # adversarial input, C14j
        def one(name):
            self.q.close()
            self.q = work_queue(self.root / "talk" / "state" / ("h%d.jsonl" % len(seen)))
            seen.append(name)
            e = self.run_named(doc(len(seen)), name, attach=self.ix)
            self.assertIn(e.state, ("done", "failed"))
            for r in self.ix.for_entry("in:pc:tg.%d" % len(seen)):
                self.assertFalse(set('/\\:~<>"|?*') & set(r.name), r.name)
                self.assertNotIn("..", r.name)
            for p in (self.root / "data" / "tg_media").glob("*"):
                self.assertRegex(p.name, r"^\d+[A-Za-z0-9_.]*$")  # the stored name is the plan's safe one
        seen = []
        work_queue = type(self.q)
        adversarial.each(self, adversarial.HOSTILE_PATH_PARTS, one)
        adversarial.each(self, ["", " ", "a" * 300 + ".pdf", "..\\..\\x.pdf", "C:\\x.pdf", "x.pdf.", "CON.pdf"], one)

    def test_document_with_a_caption_is_bound_to_its_turn(self):  # F1's named test
        e = self.run_one(doc(1, caption="şunu oku"), PDF, attach=self.ix)
        self.assertEqual((e.state, e.text), ("done", "[dosya: 1.pdf, %d B]\nşunu oku" % len(PDF)))
        recs = self.ix.for_entry("in:pc:tg.1")
        self.assertEqual([(r.kind, r.name, r.origin, r.device_id, r.bytes) for r in recs],
                         [("pdf", "1.pdf", DEV, DEV, len(PDF))])
        self.assertRegex(recs[0].attachment_id, r"^\S+$")
        self.assertEqual(self.ix.pending(DEV), ())
        self.assertEqual(self.ix.for_entry("in:pc:tg.2"), ())  # only its own turn
        self.assertEqual(self.lines, [])
        self.assertEqual(self.take()[0], [{"id": "tg.1", "kind": "text", "text": e.text}])

    def test_document_keeps_the_senders_own_name(self):
        e = self.run_named(doc(1), OWN, attach=self.ix)
        self.assertEqual([r.name for r in self.ix.for_entry("in:pc:tg.1")], [OWN])  # the attachment has the own name
        stored = [p.name for p in (self.root / "data" / "tg_media").iterdir()]
        self.assertEqual(len(stored), 1)
        self.assertRegex(stored[0], r"^1[A-Za-z0-9_]*\.pdf$")  # the stored name is the plan's, never the own one
        self.assertNotEqual(stored[0], OWN)
        self.assertEqual((e.state, e.text), ("done", "[dosya: %s, %d B]" % (stored[0], len(PDF))))  # the line: stored

    def test_other_kinds_are_bound_too(self):
        cases = (("text/plain", "not.txt", "Merhaba dünya".encode(), "txt"), ("image/png", "ekran.png", tmi.PNG, "png"),
                 ("text/csv", "tablo.csv", b"a,b\n1,2\n", "csv"))
        for n, (mime, name, payload, kind) in enumerate(cases, 1):
            with self.subTest(kind=kind):
                self.q.close()
                self.q = type(self.q)(self.root / "talk" / "state" / ("k%d.jsonl" % n))
                e = self.run_named(doc(n, size=len(payload), mime=mime), name, payload, attach=self.ix)
                self.assertEqual(e.state, "done")
                self.assertEqual([(r.kind, r.name) for r in self.ix.for_entry("in:pc:tg.%d" % n)], [(kind, name)])

    def test_photo_path_is_unchanged(self):
        e = self.run_one(tmw.photo(1, size=len(tmi.PNG)), attach=self.ix)
        self.assertRegex(e.text, r"^\[fotoğraf: 1\.[a-z]+, [^\]]+\]\nbir not$")
        self.assertEqual([r.kind for r in self.ix.for_entry("in:pc:tg.1")], ["png"])


class WireNameTest(unittest.TestCase):
    def setUp(self):
        fixture = Path(__file__).with_name("fixtures") / "telegram" / "updates.json"
        self.update = json.loads(fixture.read_text(encoding="utf-8"))["document"]

    def parse(self, **document):
        message = dict(self.update["message"])
        message["document"] = dict(message["document"], **document)
        return wire.parse_update(json.dumps({"message": message}).encode(), frozenset({-42}))

    def test_bad_file_name_is_a_typed_refusal(self):  # negative: the _optional_string guard
        for odd in ("", 5, None, ["a.pdf"], {"a": 1}, True, 1.5):
            with self.subTest(odd=odd):
                self.assertIs(self.parse(file_name=odd), wire.Refusal.INVALID_UPDATE)

    def test_file_name_is_carried_and_optional(self):
        self.assertEqual(self.parse(file_name=OWN).file_name, OWN)
        plain = self.parse()
        self.assertEqual((type(plain), plain.file_name), (wire.Document, None))
        self.assertEqual(wire.Document(1, 2, 3, "f", 5, "application/pdf", None).file_name, None)  # old callers hold


class DocRaceTest(Base):  # CK10: the media worker (phone) and the window thread (PC) share one index
    def test_phone_documents_and_pc_attachments_share_one_index(self):
        path = self.root / "p.pdf"
        path.write_bytes(PDF)
        w = self.worker(attach=self.ix)
        gate, errors = threading.Barrier(2), []

        def phone():
            gate.wait()
            for i in range(60):
                w._index(path, "p.pdf", i, ("belge %d.pdf" % i, "pdf"))

        def window():
            gate.wait()
            for i in range(60):
                rec = self.ix.add(PDF, "w%d.pdf" % i, "local", "pc")
                if not hasattr(rec, "attachment_id") or type(self.ix.bind("pc", "in:pc:w%d" % i)) is not tuple:
                    errors.append(i)

        threads = [threading.Thread(target=phone), threading.Thread(target=window)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        self.assertEqual(errors, [])
        again = talk_attach_index.AttachIndex(self.store, self.ipath, Clock())
        phone_names = [[r.name for r in again.for_entry("in:pc:tg.%d" % i)] for i in range(60)]
        self.assertEqual(phone_names, [["belge %d.pdf" % i] for i in range(60)])  # nothing lost, nothing crossed
        self.assertEqual([len(again.for_entry("in:pc:w%d" % i)) for i in range(60)], [1] * 60)
        self.assertEqual((again.pending(DEV), again.pending("pc")), ((), ()))


if __name__ == "__main__":
    unittest.main()
