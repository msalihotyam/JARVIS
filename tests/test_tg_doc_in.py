"""V2TGDOCIN1 (V2HUNT2 F1, F7): a document sent from the phone becomes an attachment of its own turn under
the sender's own file name, and a type the plan does not accept gets its own phone line and no turn.
Temp dirs, the fake Telegram client of the TGMEDIAWORK1B tests and the TGMEDIAINDEX1 index harness only;
no network, no live call, no wall clock."""
import contextlib
import dataclasses
import hashlib
import json
import os
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

from jarvis import talk_attach
from jarvis import talk_attach_index
from jarvis import talk_tg_media_work as work
from jarvis import telegram_client
from jarvis import telegram_wire as wire
from tests import adversarial
from tests import test_talk_tg_media_work as tmw
from tests import test_tg_media_index as tmi
from tests.test_talk_attach import office
from tests.test_talk_attach_index import Clock

PDF = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n"
ZIP = b"PK\x03\x04" + bytes(26)
JPEG = b"\xff\xd8\xff\xc0\x00\x0b\x08\x00\x01\x00\x01\x01\x01\x11\x00\xff\xd9"
WEBP = b"RIFF" + (22).to_bytes(4, "little") + b"WEBPVP8X" + (10).to_bytes(4, "little") + bytes(4) + b"\x01\0\0\0\0\0"
DEV = "telegram"
OWN = "Şirket Özeti 2026.pdf"


def doc(n, size=len(PDF), mime="application/pdf", caption=None, name=None):
    return wire.Document(7, n, 1700000000, "doc-%d" % n, size, mime, caption, name)


def parsed(**document):
    """A document update through the wire parser, the way the poller reads it."""
    fixture = Path(__file__).with_name("fixtures") / "telegram" / "updates.json"
    message = dict(json.loads(fixture.read_text(encoding="utf-8"))["document"]["message"])
    message["document"] = dict(message["document"], **document)
    return wire.parse_update(json.dumps({"message": message}).encode(), frozenset({-42}))


def refusing_ix(takes=lambda name: False, bound=()):
    """An index fake that takes only the names takes() allows; bound is what bind answers."""
    calls = []

    def add(data, name, origin, device):
        calls.append(("add", name))
        return NS(attachment_id="new") if takes(name) else NS(reason="unsupported_extension")
    return NS(calls=calls, add=add, pending=lambda device: (), for_entry=lambda turn: (),
              bind=lambda device, turn: calls.append(("bind", turn)) or bound,
              remove=lambda device, aid: calls.append(("remove", aid)) or NS())


RefusingIx = refusing_ix  # a function, so no new test class


class Base(tmi.Base):
    def run_named(self, rec, name, payload=PDF, attach=None):
        """rec under the sender's name, screened as the wire does, through the real queue's own line."""
        w = self.worker(tmw.Client(payload), attach=attach)
        self.q.put(rec.message_id, dataclasses.replace(rec, file_name=wire._display_name(name)))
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

    def test_unsupported_type_above_the_size_cap_gets_the_type_line(self):  # FIX3: CDX F4, type before size
        e = self.run_one(doc(1, size=work.FILE_MAX + 1, mime="application/zip", caption="bak"), ZIP, attach=self.ix)
        self.assertEqual((e.state, e.reason), ("failed", "mime_not_allowed"))
        self.assertEqual(self.lines, [work.TYPE_LINE])
        self.assertEqual(self.take()[0], [])  # no turn
        self.assertEqual(self.client.seen, [])  # nothing was fetched
        e = self.run_one(doc(2, size=work.FILE_MAX + 1), PDF, attach=self.ix, queue="big.jsonl")  # negative: a type we take
        self.assertEqual((e.reason, self.lines), ("size_over_cap", [work.TYPE_LINE, work.SIZE_LINE]))
        self.assertEqual(self.client.seen, [])

    def test_unsupported_type_gets_the_type_line_whatever_size_is_stated(self):  # FIX4: CLREV F1, no size condition
        sizes = (0, 1, work.FILE_MAX, work.FILE_MAX + 1, 2 ** 53 + 1, None)
        for n, size in enumerate(sizes, 1):
            with self.subTest(size=size):
                before = len(self.lines)
                rec = doc(n, size=size, mime="application/zip", caption="bak")
                e = self.run_one(rec, ZIP, attach=self.ix, queue="z%d.jsonl" % n)
                self.assertEqual((e.state, e.reason), ("failed", "mime_not_allowed"))
                self.assertEqual(self.lines[before:], [work.TYPE_LINE])
                self.assertEqual(self.take()[0], [])  # no turn
                self.assertEqual(self.client.seen, [])  # nothing was fetched
        self.lines.clear()
        e = self.run_one(doc(20, size=0, caption="bak"), PDF, attach=self.ix, queue="p.jsonl")  # negative: a type we take
        self.assertEqual((e.state, e.reason, self.lines), ("failed", "size_invalid", [work.FILE_LINE]))
        self.assertEqual([i["id"] for i in self.take()[0]], ["tg.20"])  # the size refusal keeps its turn
        self.assertEqual(self.client.seen, [])

    def test_name_that_contradicts_the_type_is_dropped_and_the_turn_stays(self):  # CLREV F4: the type decides
        names = ("rapor.exe", "rapor.txt", "Rapor 12.2026", "rapor.pdf.exe", "rapor.v2", "x.docx", "a.b.c", ".pdf.js")
        for n, name in enumerate(names, 1):
            with self.subTest(name=name):
                self.q.close()
                self.q = type(self.q)(self.root / "talk" / "state" / ("c%d.jsonl" % n))
                e = self.run_named(doc(n, caption="bak"), name, attach=self.ix)
                self.assertEqual((e.state, e.text), ("done", "[dosya: %d.pdf, %d B]\nbak" % (n, len(PDF))))
                self.assertEqual([r.name for r in self.ix.for_entry("in:pc:tg.%d" % n)], ["%d.pdf" % n])  # never shown
        self.assertEqual(self.lines, [])

    def test_contradicting_name_never_widens_the_type(self):  # negative: the retry drops the name only
        e = self.run_named(doc(1, mime="application/zip"), "rapor.pdf", ZIP, attach=self.ix)
        self.assertEqual((e.state, e.reason), ("failed", "mime_not_allowed"))
        self.assertEqual(self.lines, [work.TYPE_LINE])
        e = self.run_named(doc(2, size=2), "x.exe", b"MZ", attach=self.ix)  # bytes that are no PDF: stored, not bound
        self.assertEqual(e.state, "done")
        self.assertEqual(self.ix.for_entry("in:pc:tg.2"), ())
        seen = []

        def plan(desc, **kw):
            seen.append(dict(desc))
            return NS(value="mime_name_mismatch" if "file_name" in desc else "size_over_cap")
        entry = NS(kind="document", update_id=1, descriptor=NS(file_id="f", file_size=5, mime_type="application/pdf",
                                                               file_name="a.exe"))
        self.assertEqual(work._plan(entry, plan).value, "size_over_cap")  # the second answer stands, refusal or not
        self.assertEqual(["file_name" in d for d in seen], [True, False])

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
        self.assertEqual(self.lines, [work.FILE_LINE] * len(cases))  # FIX3: stored, not bound, so the one line each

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
        self.assertEqual(w._index(big, "big.pdf", 3, ("big.pdf", "pdf")), work.NOT_BOUND)
        self.assertEqual(fake.calls, [])
        with open(big, "r+b") as f:
            f.truncate(work.INDEX_MAX)  # at the cap it is asked
        self.assertEqual(w._index(big, "big.pdf", 3, ("big.pdf", "pdf")), work.BOUND)
        self.assertEqual([c[0] for c in fake.calls], ["pending", "add", "bind"])
        self.assertEqual(work.INDEX_MAX, talk_attach.DEFAULT_MAX_BYTES)  # CLREV F3: the cap of one attachment

    def test_document_the_pc_would_take_is_bound_from_the_phone_too(self):  # CLREV F3: 17 MiB
        big = self.root / "data" / "tg_media" / "9.pdf"
        big.parent.mkdir(parents=True, exist_ok=True)
        big.write_bytes(PDF)
        with open(big, "r+b") as f:
            f.truncate(17 * 1024 * 1024)
        self.worker(attach=self.ix)._index(big, "9.pdf", 9, ("buyuk.pdf", "pdf"))
        self.assertEqual([(r.name, r.bytes) for r in self.ix.for_entry("in:pc:tg.9")], [("buyuk.pdf", 17 * 1024 * 1024)])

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
        self.assertEqual(work._own("foto.jpeg", "1.jpg", ".jpg"), "foto.jpg")  # CLREV-FIX F1: the store knows only jpg
        self.assertEqual(work._own("FOTO.JPEG", "1.jpg", ".jpg"), "FOTO.jpg")
        self.assertEqual(work._own("foto.Jpeg", "1.jpg", ".jpg"), "foto.jpg")
        self.assertEqual(work._own(".jpeg", "1.jpg", ".jpg"), ".jpg")
        self.assertEqual(work._own("a.jpeg.jpeg", "1.jpg", ".jpg"), "a.jpeg.jpg")  # only the ending
        self.assertEqual(work._own("jpeg", "1.jpg", ".jpg"), "jpeg.jpg")  # no dot, no ending
        self.assertEqual(work._own("foto.jpg", "1.jpg", ".jpg"), "foto.jpg")
        self.assertEqual(work._own("FOTO.JPG", "1.jpg", ".jpg"), "FOTO.JPG")
        self.assertEqual(work._own("foto.jpeg", "1.png", ".png"), "foto.jpeg.png")  # only its own kind's ending
        self.assertEqual(work._own("a.jpeg", "1.pdf", ".pdf"), "a.jpeg.pdf")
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

    def test_own_name_survives_the_wire_the_queue_and_a_restart(self):  # CLREV F1: the production chain
        rec = parsed(file_name=OWN, file_size=len(PDF))
        path = self.root / "talk" / "state" / "r.jsonl"
        self.q.close()
        self.q = type(self.q)(path)
        self.assertEqual(self.q.put(1, rec).descriptor.file_name, OWN)
        self.q.close()
        self.q = type(self.q)(path)  # the worker starts on a queue read back from its file
        self.assertEqual(self.q.get(1).descriptor, rec)
        self.assertTrue(self.worker(tmw.Client(PDF), attach=self.ix).step())
        self.assertEqual(self.q.get(1).state, "done")
        self.assertEqual([r.name for r in self.ix.for_entry("in:pc:tg.1")], [OWN])

    def test_line_without_the_name_key_is_still_read(self):  # CLREV F1: a queue file written before the key
        path = self.root / "talk" / "state" / "o.jsonl"
        self.q.close()
        self.q = type(self.q)(path)
        self.q.put(1, doc(1))
        self.q.put(2, doc(2, name="a.pdf"))
        self.q.close()
        old, new = path.read_bytes().splitlines()[-2:]
        self.assertNotIn(b"file_name", old)  # a document without a name is written as it always was
        self.assertIn(b'"file_name":"a.pdf"', new.replace(b": ", b":"))
        self.q = type(self.q)(path)
        self.assertEqual([self.q.get(n).descriptor.file_name for n in (1, 2)], [None, "a.pdf"])
        self.assertTrue(self.worker(tmw.Client(PDF), attach=self.ix).step())
        self.assertEqual([r.name for r in self.ix.for_entry("in:pc:tg.1")], ["1.pdf"])

    def test_queue_line_with_a_misplaced_name_key_is_no_line(self):  # negative: the queue's key guard
        path = self.root / "talk" / "state" / "b.jsonl"
        self.q.close()
        self.q = type(self.q)(path)
        self.q.put(1, doc(1, name="a.pdf"))
        self.q.put(2, tmw.photo(2))
        self.q.close()
        good = path.read_bytes()
        named, photo = good.splitlines()[-2:]
        null = named.replace(b'"a.pdf"', b"null")
        other = photo[:-2] + b',"file_name":"a.jpg"}}'
        self.assertNotEqual((null, json.loads(other)["d"]["file_name"]), (named, None))
        for n, bad in enumerate((null, other, named.replace(b'"a.pdf"', b"5"), named.replace(b'"a.pdf"', b'""')), 1):
            with self.subTest(bad=bad[-40:]):
                trial = self.root / "talk" / "state" / ("b%d.jsonl" % n)
                trial.write_bytes(good.replace(named if b"document" in bad else photo, bad))
                q = type(self.q)(trial)
                self.addCleanup(q.close)
                want = n == 4  # an empty name is text, as an empty caption is
                self.assertEqual(hasattr(q.get(1 if b"document" in bad else 2), "descriptor"), want)

    def test_name_forms_the_review_did_not_name(self):  # CLREV F1: more forms, end to end; the PC store cuts at 120
        long = "a" * 200 + ".pdf"
        for n, (name, bound) in enumerate(((long, "a" * 116 + ".pdf"), ("..\\..\\x.pdf", "1"), ("x.exe", "1"), ("rapor", "rapor.pdf"),
                                           ("RAPOR.PDF", "RAPOR.PDF"), ("a" * 252 + ".pdf", "1")), 1):
            with self.subTest(name=name[-12:]):
                self.q.close()
                self.q = type(self.q)(self.root / "talk" / "state" / ("f%d.jsonl" % n))
                self.q.put(n, parsed(file_name=name, file_size=len(PDF)))
                self.assertTrue(self.worker(tmw.Client(PDF), attach=self.ix).step())
                got = [r.name for r in self.ix.for_entry("in:pc:tg.%d" % n)]
                self.assertEqual(got, ["%d.pdf" % n if bound == "1" else bound])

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

    def e2e(self, n, mime, name, payload, attach=None):
        """One document update through the wire parser, a fresh queue file and the worker; the worker and its entry."""
        self.q.close()
        self.q = type(self.q)(self.root / "talk" / "state" / ("e%d.jsonl" % n))
        self.q.put(n, parsed(file_name=name, file_size=len(payload), mime_type=mime))
        w = self.worker(tmw.Client(payload), attach=self.ix if attach is None else attach)
        self.assertTrue(w.step())
        return w, self.q.get(n)

    def test_every_kind_the_index_takes_is_bound_end_to_end(self):  # CLREV-FIX F1: update -> queue -> worker -> index
        ooxml = "application/vnd.openxmlformats-officedocument."
        cases = (("application/pdf", PDF, "pdf", ("a.pdf", "A.PDF", "a.Pdf")),
                 ("text/plain", b"merhaba", "txt", ("a.txt", "A.TXT")),
                 ("text/markdown", b"# a\n", "md", ("a.md", "A.MD")),
                 ("text/csv", b"a,b\n1,2\n", "csv", ("a.csv", "A.CSV")),
                 ("application/json", b'{"a": 1}', "json", ("a.json", "A.JSON")),
                 ("image/png", tmi.PNG, "png", ("a.png", "A.PNG")),
                 ("image/jpeg", JPEG, "jpg", ("foto.jpg", "FOTO.JPG", "foto.jpeg", "FOTO.JPEG", "foto.Jpeg", ".jpeg")),
                 ("image/webp", WEBP, "webp", ("a.webp", "A.WEBP")),
                 (ooxml + "spreadsheetml.sheet", office("xlsx"), "xlsx", ("a.xlsx", "A.XLSX")),
                 (ooxml + "wordprocessingml.document", office("docx"), "docx", ("a.docx", "A.DOCX")),
                 (ooxml + "presentationml.presentation", office("pptx"), "pptx", ("a.pptx", "A.PPTX")))
        self.assertEqual({c[2] for c in cases}, set(talk_attach._ALLOWED_KINDS))  # every kind, none forgotten
        n = 0
        for mime, payload, kind, names in cases:
            for name in names:
                n += 1
                with self.subTest(name=name):
                    w, e = self.e2e(n, mime, name, payload)
                    self.assertEqual(e.state, "done")
                    got = [(r.kind, r.name) for r in self.ix.for_entry("in:pc:tg.%d" % n)]
                    self.assertEqual([k for k, _ in got], [kind])
                    if name.lower().endswith(".jpeg") and len(name) > 5:
                        self.assertEqual(got[0][1], name[:-5] + ".jpg")  # the store knows a JPEG only as jpg
                    elif name != ".jpeg":
                        self.assertEqual(got[0][1], name)
                    self.assertEqual((self.lines, w.counts["lines"]), ([], 0))
        self.assertEqual(self.ix.pending(DEV), ())

    def test_name_the_index_refuses_falls_back_to_the_stored_one(self):  # CLREV-FIX F2: once more, stored name
        for n, name in enumerate((".pdf", "\ufdfa" * 100 + ".pdf", "..pdf", " .pdf"), 1):
            with self.subTest(name=name[-6:]):
                w, e = self.e2e(n, "application/pdf", name, PDF)
                self.assertEqual(e.state, "done")
                stored = [p.name for p in (self.root / "data" / "tg_media").iterdir() if p.name.startswith("%d" % n)]
                self.assertEqual(len(stored), 1)
                got = [(r.kind, r.name) for r in self.ix.for_entry("in:pc:tg.%d" % n)]
                self.assertEqual(len(got), 1)  # never lost from its turn
                self.assertEqual(got[0][0], "pdf")
                # " .pdf" is taken at once: the index itself names a blank stem "attachment"
                self.assertEqual(got[0][1], "attachment.pdf" if name == " .pdf" else stored[0])
                self.assertEqual((self.lines, w.counts["lines"]), ([], 0))
        self.assertEqual([r.name for r in self.ix.for_entry("in:pc:tg.1")],
                         [p.name for p in (self.root / "data" / "tg_media").iterdir() if p.name.startswith("1")])

    def test_document_the_index_never_takes_gets_one_line(self):  # CLREV-FIX F2: never silence
        ix = RefusingIx()
        w, e = self.e2e(1, "application/pdf", "rapor.pdf", PDF, attach=ix)
        stored = [p.name for p in (self.root / "data" / "tg_media").iterdir()]
        self.assertEqual(ix.calls, [("add", "rapor.pdf"), ("add", stored[0])])  # own name, then once the stored one
        self.assertNotEqual(stored[0], "rapor.pdf")
        self.assertEqual((e.state, e.text), ("done", "[dosya: %s, %d B]\ndocument" % (stored[0], len(PDF))))  # the turn stays
        self.assertEqual((self.lines, w.counts["lines"], w.counts["done"]), ([work.FILE_LINE], 1, 1))
        self.assertFalse(w.step())  # no second line on a later step
        self.assertEqual(self.lines, [work.FILE_LINE])
        self.assertEqual(self.take()[0], [{"id": "tg.1", "kind": "text", "text": e.text}])

    def test_own_name_refused_and_stored_name_taken_is_no_line(self):  # negative: the fallback is enough
        ix = RefusingIx(takes=lambda name: name != "rapor.pdf")
        w, e = self.e2e(1, "application/pdf", "rapor.pdf", PDF, attach=ix)
        self.assertEqual([c[0] for c in ix.calls], ["add", "add", "bind"])
        self.assertEqual((e.state, self.lines, w.counts["lines"]), ("done", [], 0))

    def test_document_without_an_own_name_is_added_only_once(self):  # negative: no second add under the same name
        ix = RefusingIx()
        w, e = self.e2e(1, "application/pdf", None, PDF, attach=ix)
        self.assertEqual(ix.calls, [("add", "1.pdf")])
        self.assertEqual((e.state, self.lines), ("done", [work.FILE_LINE]))

    def test_document_the_index_cannot_bind_gets_the_line_and_is_removed(self):
        ix = RefusingIx(takes=lambda name: True, bound=NS(reason="io"))
        w, e = self.e2e(1, "application/pdf", "rapor.pdf", PDF, attach=ix)
        self.assertEqual([c[0] for c in ix.calls], ["add", "bind", "remove"])  # taken at once: no second add
        self.assertEqual((e.state, self.lines), ("done", [work.FILE_LINE]))

    def test_line_that_cannot_be_sent_never_stops_the_document(self):
        def down(text):
            raise OSError("phone down")
        self.q.put(1, parsed(file_name="rapor.pdf", file_size=len(PDF)))
        w = self.worker(tmw.Client(PDF), attach=RefusingIx())
        w._send = down
        self.assertTrue(w.step())
        self.assertEqual(self.q.get(1).state, "done")
        self.assertEqual((w.counts["lines"], w.counts["line_errors"]), (0, 1))
        self.assertFalse(w.step())  # not replayed

    def test_silent_paths_stay_silent(self):  # negatives: nothing else changes
        e = self.run_one(tmw.photo(1, size=len(tmi.PNG)), attach=RefusingIx())  # a photo the index refuses
        self.assertEqual((e.state, self.lines), ("done", []))
        ix = RefusingIx()
        w, e = self.e2e(2, "application/pdf", "rapor.pdf", b"MZ" + bytes(30), attach=ix)  # bytes that are no PDF
        self.assertEqual((e.state, ix.calls, self.lines), ("done", [], [work.FILE_LINE]))  # FIX3: not bound, one line
        w, e = self.e2e(3, "application/pdf", "rapor.pdf", PDF, attach=tmi.FakeIx(boom=True))  # a broken index
        self.assertEqual((e.state, self.lines), ("done", [work.FILE_LINE] * 2))  # FIX3: not bound, one line
        w, e = self.e2e(4, "application/zip", "a.zip", ZIP, attach=RefusingIx())  # a refused type keeps its own line
        self.assertEqual((e.state, self.lines), ("failed", [work.FILE_LINE] * 2 + [work.TYPE_LINE]))
        e = self.run_one(tmw.photo(5, size=len(tmi.PNG)), queue="s5.jsonl")  # a photo and no index: silent as before
        self.assertEqual((e.state, self.lines[2:]), ("done", [work.TYPE_LINE]))
        e = self.run_one(doc(6), PDF, queue="s6.jsonl")  # FIX4: a document and no index is not bound, one line
        self.assertEqual((e.state, self.lines[2:]), ("done", [work.TYPE_LINE, work.FILE_LINE]))

    def test_document_of_a_worker_without_an_index_gets_exactly_one_line(self):  # FIX4: CDX F1
        w = self.worker(tmw.Client(PDF))  # attach=None, as the service passes when the store folder cannot be made
        self.q.put(1, doc(1, caption="bak"))
        self.assertTrue(w.step())
        e = self.q.get(1)
        self.assertEqual((e.state, e.text), ("done", "[dosya: 1.pdf, %d B]\nbak" % len(PDF)))  # the turn stays
        self.assertEqual((self.lines, w.counts["lines"]), ([work.FILE_LINE], 1))
        self.assertFalse(w.step())  # not said twice
        self.assertEqual(self.lines, [work.FILE_LINE])
        self.assertEqual(self.take()[0], [{"id": "tg.1", "kind": "text", "text": e.text}])

    def test_only_bound_keeps_a_document_silent(self):  # FIX4: the result starts as not bound, whatever is answered
        for n, odd in enumerate((None, True, "", "BOUND", work.NO_TURN_FILE, work.NOT_BOUND, 1), 1):
            with self.subTest(odd=odd):
                before = len(self.lines)
                self.q.close()
                self.q = type(self.q)(self.root / "talk" / "state" / ("o%d.jsonl" % n))
                self.q.put(n, doc(n))
                w = self.worker(tmw.Client(PDF), attach=refusing_ix(takes=lambda name: True))
                w._index = lambda *a, **k: odd  # a path nobody thought of
                self.assertTrue(w.step())
                self.assertEqual((self.q.get(n).state, self.lines[before:]), ("done", [work.FILE_LINE]))
        self.lines.clear()
        self.q.put(9, tmw.photo(9, size=len(tmi.PNG)))  # negative: a photo says nothing on the same answers
        w = self.worker(tmw.Client(tmi.PNG), attach=refusing_ix(takes=lambda name: True))
        w._index = lambda *a, **k: None
        self.assertTrue(w.step())
        self.assertEqual((self.q.get(9).state, self.lines), ("done", []))

    def forced(self, n, rec, payload, attach, force):
        """rec through a fresh queue and worker; force(worker, path) is entered around the real _index call.
        The worker, its entry and what _index answered."""
        self.q.close()
        self.q = type(self.q)(self.root / "talk" / "state" / ("t%d.jsonl" % n))
        self.q.put(n, rec)
        w = self.worker(tmw.Client(payload), attach=attach)
        real, got = w._index, []

        def index(path, *a, **k):
            with force(w, path):
                got.append(real(path, *a, **k))
            return got[-1]
        w._index = index
        self.assertTrue(w.step())
        return w, self.q.get(n), got

    @staticmethod
    def ways():
        """Every way an item can fail between its download and its bind: (name, index maker, force)."""
        def boom(*a, **k):
            raise OSError("index down")

        def good(**over):
            ix = refusing_ix(takes=lambda name: True)
            for key, value in over.items():
                setattr(ix, key, value)
            return ix

        @contextlib.contextmanager
        def gone(w, path):
            os.remove(path)
            yield

        @contextlib.contextmanager
        def swapped(w, path):
            Path(path).write_bytes(Path(path).read_bytes() + b"\n")  # the same kind, other bytes
            yield
        calm = lambda w, path: contextlib.nullcontext()  # noqa: E731
        return (
            ("stored file gone", good, gone),
            ("open refused", good, lambda w, path: mock.patch.object(
                work, "open", create=True, side_effect=PermissionError("locked"))),  # CDX F2
            ("not the file that was stored", good, lambda w, path: mock.patch.object(work, "_same", return_value=False)),
            ("outside the media folder", good, lambda w, path: mock.patch.object(w, "_inside", return_value=False)),
            ("over the cap", good, lambda w, path: mock.patch.multiple(work, INDEX_MAX=3, PHOTO_MAX=3)),
            ("bytes are not the kind", good, lambda w, path: mock.patch.multiple(
                work, _fits=lambda kind, data: False, image_header=NS(read_header=lambda data: None, ImageHeader=NS))),
            ("swapped after the download", good, swapped),  # CDX F3
            ("old pending record stays", lambda: good(pending=lambda device: (NS(attachment_id="old"),),
                                                      remove=lambda device, aid: NS(reason="file_changed")), calm),
            ("pending raises", lambda: good(pending=boom), calm),
            ("remove raises", lambda: good(pending=lambda device: (NS(attachment_id="old"),), remove=boom), calm),
            ("for_entry raises", lambda: good(for_entry=boom), calm),
            ("add refused", refusing_ix, calm),
            ("add raises", lambda: good(add=boom), calm),
            ("bind refused", lambda: refusing_ix(takes=lambda name: True, bound=NS(reason="io")), calm),
            ("bind raises", lambda: good(bind=boom), calm),
        )

    def test_every_failure_between_download_and_index_gives_exactly_one_line(self):  # FIX3: CDX F1 F2, CLREV F1
        for n, (name, make, force) in enumerate(self.ways(), 1):
            with self.subTest(way=name):
                before = len(self.lines)
                w, e, got = self.forced(n, doc(n, caption="bak"), PDF, make(), force)
                self.assertEqual(got, [work.NOT_BOUND])  # closed: never None, never True
                self.assertEqual((e.state, e.text), ("done", "[dosya: %d.pdf, %d B]\nbak" % (n, len(PDF))))  # the turn stays
                self.assertEqual((self.lines[before:], w.counts["lines"]), ([work.FILE_LINE], 1))
                self.assertFalse(w.step())  # not said twice
                self.assertEqual(len(self.lines), before + 1)

    def test_photo_that_fails_the_same_ways_says_nothing_as_before(self):  # FIX3 negative: a photo as on the parent
        for n, (name, make, force) in enumerate(self.ways(), 1):
            with self.subTest(way=name):
                w, e, got = self.forced(n, tmw.photo(n, size=len(tmi.PNG)), tmi.PNG, make(), force)
                # a photo has no digest check, so the swapped one (still a picture) is bound as on the parent
                self.assertEqual(got, [work.BOUND if name == "swapped after the download" else work.NO_TURN_FILE])
                self.assertEqual((e.state, self.lines, w.counts["lines"]), ("done", [], 0))

    def test_index_answer_is_closed_and_bound_says_nothing(self):  # FIX3 negative: no line for a bound document
        calm = lambda w, path: contextlib.nullcontext()  # noqa: E731
        ix = refusing_ix(takes=lambda name: True)
        w, e, got = self.forced(1, doc(1), PDF, ix, calm)
        self.assertEqual((got, [c[0] for c in ix.calls], self.lines), ([work.BOUND], ["add", "bind"], []))
        ix = refusing_ix(takes=lambda name: True)
        ix.for_entry = lambda turn: (NS(attachment_id="had"),)  # a crash after the bind: the turn has its file
        w, e, got = self.forced(2, doc(2), PDF, ix, calm)
        self.assertEqual((got, ix.calls, self.lines), ([work.BOUND], [], []))
        self.assertEqual({work.BOUND, work.NOT_BOUND, work.NO_TURN_FILE}, {"bound", "not_bound", "no_turn_file"})

    def test_file_swapped_after_the_download_is_never_bound(self):  # FIX3: CDX F3, on the real index
        @contextlib.contextmanager
        def swapped(w, path):
            Path(path).write_bytes(PDF + b"%% baska\n")
            yield
        w, e, got = self.forced(1, doc(1), PDF, self.ix, swapped)
        self.assertEqual((got, e.state, self.lines), ([work.NOT_BOUND], "done", [work.FILE_LINE]))
        self.assertEqual(self.ix.for_entry("in:pc:tg.1"), ())
        w, e, got = self.forced(2, doc(2), PDF, self.ix, lambda w, path: contextlib.nullcontext())  # negative: untouched
        self.assertEqual((got, self.lines), ([work.BOUND], [work.FILE_LINE]))
        self.assertEqual([r.bytes for r in self.ix.for_entry("in:pc:tg.2")], [len(PDF)])
        path = self.root / "sink.bin"  # the digest is of the bytes the sink wrote
        sink = work._Sink(path, 100)
        sink.write(b"ab")
        sink.write(b"c")
        self.assertEqual(sink.digest(), hashlib.sha256(b"abc").digest())
        sink.discard()

    def test_photo_path_is_unchanged(self):
        e = self.run_one(tmw.photo(1, size=len(tmi.PNG)), attach=self.ix)
        self.assertRegex(e.text, r"^\[fotoğraf: 1\.[a-z]+, [^\]]+\]\nbir not$")
        self.assertEqual([r.kind for r in self.ix.for_entry("in:pc:tg.1")], ["png"])


class WireNameTest(unittest.TestCase):
    def parse(self, **document):
        return parsed(**document)

    def test_bad_file_name_is_dropped_and_the_document_stays(self):  # CLREV F2: the name is shown, never a gate
        for odd in ("", 5, None, ["a.pdf"], {"a": 1}, True, 1.5, "a\ud800.pdf", "a\x00.pdf", "a" * 256, 0, False):
            with self.subTest(odd=odd):
                got = self.parse(file_name=odd)
                self.assertEqual((type(got), got.file_name), (wire.Document, None))
        for fine in ("a", "a" * 255, " ", "ş.pdf", "\U0001f600.pdf"):
            self.assertEqual(self.parse(file_name=fine).file_name, fine)
        self.assertIs(self.parse(file_id=5, file_name="a.pdf"), wire.Refusal.INVALID_UPDATE)  # the rest still gates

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
