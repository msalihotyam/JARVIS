"""ATTINDEX1: the attachment store index (jarvis.talk_attach_index)."""

import ast
import hashlib
import io
import json
import os
import random
import re
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import jarvis.talk_attach_index as mod
from jarvis.talk_attach_index import COUNT_KEYS, AttachIndex, AttachRecord, Refused
from tests import adversarial

TXT = b"hello"
PNG = b"\x89PNG\r\n\x1a\n" + bytes(16)
PDF = b"%PDF-1.4\n%%EOF\n"
REL = re.compile(r"[0-9a-f]{64}\.[a-z]{2,4}")


def deck(kind="application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"):
    types = ('<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
             f'<Override PartName="/ppt/presentation.xml" ContentType="{kind}"/></Types>')
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name in ("[Content_Types].xml", "ppt/presentation.xml", "ppt/slides/slide1.xml"):
            archive.writestr(name, types if name == "[Content_Types].xml" else "<x/>")
    return buffer.getvalue()


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        self.now += 1
        return self.now - 1


class Tokens:
    def __init__(self, values=None):
        self.values, self.i = list(values or ()), 0

    def __call__(self, n):
        assert n == 8
        self.i += 1
        return self.values.pop(0) if self.values else f"{self.i:016x}"


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.store = self.dir / "store"
        self.store.mkdir()
        (self.dir / "state").mkdir()
        self.path = self.dir / "state" / "attachments.jsonl"
        self.idx = self.open()

    def open(self, token=None):
        return AttachIndex(self.store, self.path, Clock(), token=token or Tokens())

    def size(self):
        return self.path.stat().st_size if self.path.exists() else 0

    def snapshot(self, idx, ids, devices=("pc", "nitro", "tg"), entries=("m1", "m2")):
        return ([idx.get(i) for i in ids], [idx.pending(d) for d in devices], [idx.for_entry(e) for e in entries])

    def append(self, raw):
        with open(self.path, "ab") as f:
            f.write(raw)


class OriginTests(Base):
    def check(self, data, name, origin, device, kind):
        got = self.idx.add(data, name, origin, device)
        self.assertIsInstance(got, AttachRecord)
        sha = hashlib.sha256(data).hexdigest()
        self.assertEqual(got, AttachRecord("att_0000000000000001", sha, len(data), kind, name, f"{sha}.{kind}",
                                           origin, device, "", "", 1000.0))
        self.assertEqual((self.store / got.rel_path).read_bytes(), data)
        self.assertEqual(self.idx.pending(device), (got,))
        self.assertEqual(self.idx.get(got.attachment_id), got)

    def test_local_predator_window(self):
        self.check(TXT, "notes.txt", "local", "predator-window", "txt")

    def test_remote_nitro_window(self):
        self.check(PNG, "shot.png", "remote", "nitro-window", "png")

    def test_telegram(self):
        self.check(PDF, "doc.pdf", "telegram", "telegram", "pdf")

    def test_pptx_from_every_origin_survives_a_reload(self):
        for i, (origin, device) in enumerate((("local", "predator-window"), ("remote", "nitro-window"),
                                              ("telegram", "telegram"))):
            with self.subTest(origin=origin):
                self.idx = AttachIndex(self.store, self.dir / "state" / f"a{i}.jsonl", Clock(), token=Tokens())
                self.check(deck(), "deck.pptx", origin, device, "pptx")
                again = AttachIndex(self.store, self.dir / "state" / f"a{i}.jsonl", Clock(), token=Tokens())
                self.assertEqual(again.pending(device), self.idx.pending(device))
                self.assertEqual(again.counts()["corrupt"], 0)

    def test_pptm_is_refused_and_leaves_no_line(self):
        self.assertEqual(self.idx.add(deck(), "deck.pptm", "telegram", "telegram"), Refused("unsupported_extension"))
        self.assertEqual((self.size(), self.idx.pending("telegram")), (0, ()))

    def test_macro_deck_renamed_pptx_is_refused_and_leaves_no_line(self):
        macro = deck("application/vnd.ms-powerpoint.presentation.macroEnabled.main+xml")
        for origin in ("telegram", "local"):
            device = "telegram" if origin == "telegram" else "pc"
            with self.subTest(origin=origin):
                self.assertEqual(self.idx.add(macro, "deck.pptx", origin, device), Refused("invalid_content"))
                self.assertEqual((self.size(), self.idx.pending(device)), (0, ()))

    def test_default_secrets_token(self):
        got = AttachIndex(self.store, self.path, Clock()).add(TXT, "a.txt", "local", "pc")
        self.assertRegex(got.attachment_id, r"^att_[0-9a-f]{16}$")

    def test_duplicate_token_is_retried(self):
        idx = self.open(Tokens(["0" * 16, "0" * 16, "1" * 16]))
        self.assertEqual(idx.add(TXT, "a.txt", "local", "pc").attachment_id, "att_" + "0" * 16)
        self.assertEqual(idx.add(TXT, "b.txt", "local", "pc").attachment_id, "att_" + "1" * 16)

    def test_token_that_never_differs_is_refused(self):
        idx = self.open(lambda n: "0" * 16)
        idx.add(TXT, "a.txt", "local", "pc")
        before = self.size()
        self.assertEqual(idx.add(TXT, "b.txt", "local", "pc"), Refused("id_failed"))
        self.assertEqual(self.size(), before)
        self.assertEqual(self.open(lambda n: "bad").add(TXT, "c.txt", "local", "nitro"), Refused("id_failed"))


class FlowTests(Base):
    def fill(self, device="pc", n=4):
        return [self.idx.add(TXT + bytes([65 + i]), f"f{i}.txt", "local", device) for i in range(n)]

    def test_four_pending_oldest_first_then_too_many(self):
        recs = self.fill()
        self.assertEqual(self.idx.pending("pc"), tuple(recs))
        before = self.size()
        self.assertEqual(self.idx.add(TXT, "e.txt", "local", "pc"), Refused("too_many"))
        self.assertEqual(self.size(), before)
        self.assertIsInstance(self.idx.add(TXT, "e.txt", "remote", "nitro"), AttachRecord)

    def test_remove_only_that_one_and_file_stays(self):
        a, b = self.fill(n=2)
        self.assertEqual(self.idx.remove("pc", a.attachment_id), a)
        self.assertEqual(self.idx.pending("pc"), (b,))
        self.assertIsNone(self.idx.get(a.attachment_id))
        self.assertTrue((self.store / a.rel_path).is_file())

    def test_other_device_cannot_remove(self):
        (a,) = self.fill(n=1)
        before = self.size()
        self.assertEqual(self.idx.remove("nitro", a.attachment_id), Refused("not_yours"))
        self.assertEqual(self.idx.remove("pc", "att_" + "f" * 16), Refused("not_found"))
        self.assertEqual((self.size(), self.idx.pending("pc"), self.idx.pending("nitro")), (before, (a,), ()))

    OWNER = "pc-café-İ"
    # every near-miss of OWNER is another device: exact match only, no case/space/unicode folding
    OTHERS = ("nitro", OWNER.upper(), OWNER.lower(), OWNER + " ", " " + OWNER, "pc-café-İ",
              "pc-ca​fé-İ", OWNER[:-1], OWNER + "x", "pс-café-İ",
              "ｐｃ-café-İ")

    def owner_state(self, ids):
        return (self.size(), self.snapshot(self.idx, ids, devices=(self.OWNER,), entries=("m1", "m2")))

    def test_other_device_cannot_remove_bind_or_see_pending(self):
        recs = self.fill(self.OWNER, 2)
        ids = [r.attachment_id for r in recs]
        before = self.owner_state(ids)
        for dev in self.OTHERS:
            with self.subTest(dev=dev.encode("unicode_escape")[:80]):
                self.assertEqual(self.idx.remove(dev, ids[0]), Refused("not_yours"))
                self.assertEqual(self.idx.bind(dev, "m1"), ())
                self.assertEqual(self.idx.pending(dev), ())
                self.assertEqual(self.owner_state(ids), before)
        for bad in ("", None, 7, b"pc", "pc\n", "\ud800", type("S", (str,), {})(self.OWNER)):
            with self.subTest(bad=repr(bad)[:80]):
                self.assertEqual(self.idx.remove(bad, ids[0]), Refused("bad_args"))
                self.assertEqual(self.idx.bind(bad, "m1"), Refused("bad_args"))
                self.assertEqual(self.idx.pending(bad), ())
                self.assertEqual(self.owner_state(ids), before)
        self.assertEqual(self.open().pending(self.OWNER), tuple(recs))
        self.assertEqual(self.idx.counts()["written"], 2)

    def test_bind_by_a_device_with_its_own_pending_takes_only_its_own(self):
        mine = self.fill(self.OWNER, 2)
        (theirs,) = self.fill("nitro", 1)
        got = self.idx.bind("nitro", "m2")
        self.assertEqual([r.attachment_id for r in got], [theirs.attachment_id])
        self.assertEqual(self.idx.pending(self.OWNER), tuple(mine))
        self.assertEqual(self.idx.for_entry("m2"), got)
        # once bound, the owner's records still refuse another device, and a reload agrees
        self.idx.bind(self.OWNER, "m1")
        before = self.size()
        self.assertEqual(self.idx.remove("nitro", mine[0].attachment_id), Refused("not_yours"))
        self.assertEqual(self.idx.bind("nitro", "m1"), ())
        self.assertEqual(self.size(), before)
        again = self.open()
        self.assertEqual([r.entry_id for r in again.for_entry("m1")], ["m1", "m1"])
        self.assertEqual((again.pending(self.OWNER), again.pending("nitro")), ((), ()))

    def test_bind_sets_entry_and_empties_pending(self):
        a, b = self.fill(n=2)
        (c,) = self.fill("nitro", 1)
        got = self.idx.bind("pc", "m1")
        self.assertEqual([r.entry_id for r in got], ["m1", "m1"])
        self.assertEqual([r.attachment_id for r in got], [a.attachment_id, b.attachment_id])
        self.assertEqual(self.idx.pending("pc"), ())
        self.assertEqual(self.idx.for_entry("m1"), got)
        self.assertEqual(self.idx.get(a.attachment_id), got[0])
        self.assertEqual(self.idx.pending("nitro"), (c,))
        self.assertEqual(self.idx.remove("pc", a.attachment_id), Refused("not_pending"))

    def test_bind_with_nothing_pending_writes_nothing(self):
        self.fill(n=1)
        self.idx.bind("pc", "m1")
        before = self.size()
        self.assertEqual(self.idx.bind("pc", "m2"), ())
        self.assertEqual(self.idx.bind("nitro", "m2"), ())
        self.assertEqual(self.size(), before)
        self.assertEqual(self.idx.counts()["written"], 2)

    def test_phone_transitions(self):
        a, b = self.fill(n=2)
        aid, bid = a.attachment_id, b.attachment_id
        self.assertEqual(self.idx.mark_phone(aid, "sending"), Refused("not_bound"))
        self.idx.bind("pc", "m1")
        self.assertEqual(self.idx.mark_phone(aid, "sent"), Refused("bad_transition"))
        self.assertEqual(self.idx.mark_phone(aid, "sending").phone, "sending")
        self.assertEqual(self.idx.mark_phone(aid, "sent").phone, "sent")
        for state in ("sending", "failed", "sent", ""):
            self.assertEqual(self.idx.mark_phone(aid, state), Refused("bad_transition"))
        self.assertEqual(self.idx.mark_phone(bid, "sending").phone, "sending")
        self.assertEqual(self.idx.mark_phone(bid, "failed").phone, "failed")
        self.assertEqual(self.idx.mark_phone(bid, "sent"), Refused("bad_transition"))
        self.assertEqual(self.idx.mark_phone(bid, "sending").phone, "sending")
        self.assertEqual(self.idx.mark_phone(bid, "bogus"), Refused("bad_args"))
        self.assertEqual(self.idx.get(aid).phone, "sent")

    def test_reload_gives_same_state(self):
        recs = self.fill(n=3)
        self.idx.remove("pc", recs[0].attachment_id)
        self.idx.bind("pc", "m1")
        self.idx.mark_phone(recs[1].attachment_id, "sending")
        self.fill("nitro", 2)
        ids = [f"att_{i:016x}" for i in range(1, 7)]
        again = self.open()
        self.assertEqual(self.snapshot(again, ids), self.snapshot(self.idx, ids))
        self.assertEqual(again.counts(), dict.fromkeys(COUNT_KEYS, 0))
        # ids 1..5 are taken (the removed one too), so a fresh counter lands on 6
        self.assertEqual(again.add(TXT, "x.txt", "local", "pc").attachment_id, "att_0000000000000006")

    def test_torn_last_line_is_ignored_counted_and_cut(self):
        self.fill(n=2)
        ids = [f"att_{i:016x}" for i in range(1, 3)]
        want = self.snapshot(self.idx, ids)
        self.append(b'{"e":"add","id":"att_00')
        again = self.open(Tokens(["a" * 16]))
        self.assertEqual(again.counts()["torn"], 1)
        self.assertEqual(self.snapshot(again, ids), want)
        self.assertIsInstance(again.add(TXT, "z.txt", "local", "nitro"), AttachRecord)
        third = self.open()
        self.assertEqual((third.counts()["torn"], third.counts()["corrupt"]), (0, 0))
        self.assertEqual(len(third.pending("nitro")), 1)

    def test_failed_fsync_after_cut_does_not_break_later_writes(self):
        self.fill(n=1)
        self.append(b'{"e":"add","id":"att_00')
        again = self.open(Tokens(["a" * 16, "b" * 16]))
        real, calls = os.fsync, []

        def flaky(fd):  # fail only the first fsync of the index file, not the store's
            if not calls and os.path.samestat(os.fstat(fd), os.stat(self.path)):
                calls.append(fd)
                raise OSError("io")
            return real(fd)

        with mock.patch.object(mod.os, "fsync", flaky):
            self.assertEqual(again.add(TXT, "b.txt", "local", "nitro"), Refused("write_failed"))
        self.assertIsInstance(again.add(TXT, "c.txt", "local", "nitro"), AttachRecord)
        third = self.open()
        self.assertEqual((third.counts()["torn"], third.counts()["corrupt"]), (0, 0))
        self.assertEqual(len(third.pending("nitro")), 1)


class ForgedLineTests(Base):
    def test_forged_lines_are_skipped_and_counted(self):
        a, b = (self.idx.add(TXT + bytes([i]), f"{i}.txt", "local", "pc") for i in range(65, 67))
        self.idx.bind("pc", "m1")
        self.idx.mark_phone(a.attachment_id, "sending")
        self.idx.mark_phone(a.attachment_id, "sent")
        c = self.idx.add(TXT, "c.txt", "local", "nitro")
        ids = [a.attachment_id, b.attachment_id, c.attachment_id, "att_" + "e" * 16]
        want = self.snapshot(self.idx, ids)
        add = {"e": "add", "id": "att_" + "e" * 16, "sha": "0" * 64, "n": 1, "k": "txt", "name": "x.txt",
               "o": "local", "d": "pc", "t": 1.0}
        forged = [
            {"e": "launch", "id": a.attachment_id},  # unknown event
            dict(add, id="att_XYZ"),  # bad id
            dict(add, id=a.attachment_id),  # id reuse
            dict(add, o="mail"), dict(add, k="exe"), dict(add, n=True), dict(add, t=-1.0),
            dict(add, name="a\x00b"), dict(add, extra=1),
            {"e": "phone", "id": a.attachment_id, "s": "sending"},  # backward from sent
            {"e": "phone", "id": b.attachment_id, "s": ""},
            {"e": "phone", "id": c.attachment_id, "s": "sending"},  # not bound
            {"e": "remove", "id": c.attachment_id, "d": "pc"},  # another device's
            {"e": "remove", "id": a.attachment_id, "d": "pc"},  # already bound
            {"e": "bind", "d": "nitro", "entry": "m2", "ids": [a.attachment_id]},  # not what is pending
            {"e": "bind", "d": "pc", "entry": "m2", "ids": []},
        ]
        raw = [json.dumps(x).encode() for x in forged]
        raw += [b'{"e":"remove","id":"%s","d":"nitro","d":"nitro"}' % c.attachment_id.encode(), b"[]", b"\xff",
                b"x" * 5000, adversarial.deep_json().encode(), b'{"e":"add","t":NaN}']
        raw += [s.encode("utf-8") for s in adversarial.HOSTILE_JSON]
        self.append(b"".join(r + b"\n" for r in raw))
        again = self.open()
        self.assertEqual(again.counts()["corrupt"], len(raw))
        self.assertEqual(self.snapshot(again, ids), want)

    def test_unreadable_index_and_missing_store_refuse(self):
        broken = AttachIndex(self.store, self.dir / "state", Clock(), token=Tokens())
        self.assertEqual(broken.add(TXT, "a.txt", "local", "pc"), Refused("load_failed"))
        self.assertEqual(broken.pending("pc"), ())
        lost = AttachIndex(self.dir / "nope", self.path, Clock(), token=Tokens())
        self.assertEqual(lost.add(TXT, "a.txt", "local", "pc"), Refused("invalid_root"))
        self.assertFalse(self.path.exists())

    def test_outside_append_stops_writes(self):
        a = self.idx.add(TXT, "a.txt", "local", "pc")
        self.append(b"\n")
        before = self.size()
        self.assertEqual(self.idx.add(TXT, "b.txt", "local", "pc"), Refused("file_changed"))
        self.assertEqual(self.idx.bind("pc", "m1"), Refused("file_changed"))
        self.assertEqual((self.size(), self.idx.pending("pc")), (before, (a,)))


class HostileInputTests(Base):
    VALUES = adversarial.HOSTILE_TEXT + adversarial.HOSTILE_NUMBERS + ("", "x" * 65, b"pc", ["pc"], 7)

    def test_bad_args_never_raise(self):
        a = self.idx.add(TXT, "a.txt", "local", "pc")

        def check(v):
            self.assertEqual(self.idx.add(TXT, "a.txt", v, "pc"), Refused("bad_origin"))
            self.assertIsInstance(self.idx.add(v, "a.txt", "local", "nitro"), Refused if type(v) is not bytes else
                                  AttachRecord)
            self.assertIsInstance(self.idx.add(TXT, v, "local", "nitro"), (Refused, AttachRecord))
            got = self.idx.add(TXT, "d.txt", "local", v)
            self.assertTrue(type(got) is Refused or got.device_id == v)
            self.assertIsInstance(self.idx.remove(v, a.attachment_id), Refused)
            self.assertIsInstance(self.idx.remove("pc", v), Refused)
            self.assertIn(type(self.idx.bind(v, "m1")), (Refused, tuple))
            self.assertIn(type(self.idx.bind("nitro", v)), (Refused, tuple))
            self.assertIsInstance(self.idx.mark_phone(v, "sending"), Refused)
            self.assertIsInstance(self.idx.mark_phone(a.attachment_id, v), Refused)
            self.assertIsInstance(self.idx.pending(v), tuple)
            self.assertIsNone(self.idx.get(v))
            self.assertIsInstance(self.idx.for_entry(v), tuple)
            for left in self.idx.pending("nitro"):
                self.idx.remove("nitro", left.attachment_id)

        adversarial.each(self, self.VALUES, check)
        for v in ("", "x" * 65, None, 7, "a\x00b"):
            self.assertEqual(self.idx.add(TXT, "e.txt", "local", v), Refused("bad_device"))
        self.assertEqual(self.idx.pending("pc"), (a,))
        self.assertEqual(self.open().counts()["corrupt"], 0)

    def test_rel_path_is_always_a_plain_name(self):
        rnd = random.Random(1)
        alphabet = "ab.:\\/ ~$\x00\u0130\u202e"
        names = [p + ".txt" for p in adversarial.HOSTILE_PATH_PARTS] + list(adversarial.HOSTILE_PATH_PARTS)
        names += ["".join(rnd.choice(alphabet) for _ in range(rnd.randint(1, 12))) + rnd.choice((".txt", ".md", ""))
                  for _ in range(150)]
        for i, name in enumerate(names):
            got = self.idx.add(TXT + str(i).encode(), name, "local", f"d{i}")
            if type(got) is AttachRecord:
                self.assertTrue(REL.fullmatch(got.rel_path), name)
                self.assertFalse(".." in got.rel_path or ":" in got.rel_path or "\\" in got.rel_path)
            else:
                self.assertIsInstance(got, Refused)
        self.assertEqual([p.name for p in self.store.iterdir() if not REL.fullmatch(p.name)], [])


class StaticTests(unittest.TestCase):
    def test_no_network_process_or_environment(self):
        src = Path(mod.__file__).read_text(encoding="utf-8")
        roots = set()
        for node in ast.walk(ast.parse(src)):
            if isinstance(node, ast.Import):
                roots.update(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                roots.add(node.module or "")
        banned = {"socket", "urllib", "http", "requests", "subprocess", "asyncio", "ssl", "multiprocessing",
                  "jarvis.face", "jarvis.project_folders"}
        self.assertEqual({r for r in roots if r.split(".")[0] in banned or r in banned
                          or r.startswith("jarvis.face")}, set())
        for bad in (r"os\.(environ|system|popen|startfile|exec|spawn|fork)", r"getenv", r"def heartbeat",
                    r"project_folders", r"jarvis\.face"):
            self.assertNotRegex(src, re.compile(bad, re.M))

    def test_counters_carry_no_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            idx = AttachIndex(root, root / "i.jsonl", Clock(), token=Tokens())
            idx.add(TXT, "secret-name.txt", "local", "secret-device")
            idx.add(TXT, "x.txt", "mail", "secret-device")
            self.assertEqual(tuple(idx.counts()), COUNT_KEYS)
            self.assertTrue(all(type(v) is int for v in idx.counts().values()))
            self.assertNotIn("secret", repr(idx.counts()))
