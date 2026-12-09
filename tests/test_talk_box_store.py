"""BRAINTOOLSRV1B: the talk box store writes records into the talk home inbox, never over anything."""

import dataclasses
import hashlib
import json
import os
import re
import tempfile
import unittest
from pathlib import Path

from jarvis import brain_tools, talk_box_store as tbs, talk_home
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each

NAME = re.compile(r"rec-\d{8}T\d{6}-[0-9a-f]{8}")


def names(*items):
    it = iter(items)
    return lambda: next(it)


class StoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.home = talk_home.ensure(str(self.tmp / "svc"))
        self.assertIs(type(self.home), talk_home.Layout)
        self.inbox = Path(self.home.inbox)

    def files(self):
        return sorted(p.name for p in self.inbox.iterdir())

    def test_two_records_two_files_exact_bytes_no_part(self):
        store = tbs.store_for(self.home)
        a, b = store(b'{"kind":"question","question":"a?"}'), store(b"\x00\xffraw")
        self.assertRegex(a, NAME)
        self.assertRegex(b, NAME)
        self.assertNotEqual(a, b)
        self.assertEqual(self.files(), sorted([a + ".json", b + ".json"]))
        self.assertEqual((self.inbox / (a + ".json")).read_bytes(), b'{"kind":"question","question":"a?"}')
        self.assertEqual((self.inbox / (b + ".json")).read_bytes(), b"\x00\xffraw")

    def test_existing_json_gets_a_new_name_and_stays_untouched(self):
        (self.inbox / "rec-x.json").write_bytes(b"old")
        got = tbs.store_for(self.home, name=names("rec-x", "rec-y"))(b"new")
        self.assertEqual(got, "rec-y")
        self.assertEqual((self.inbox / "rec-x.json").read_bytes(), b"old")
        self.assertEqual((self.inbox / "rec-y.json").read_bytes(), b"new")
        self.assertEqual(self.files(), ["rec-x.json", "rec-y.json"])

    def test_link_at_target_is_never_followed(self):
        outside = self.tmp / "outside.txt"
        outside.write_bytes(b"secret")
        target = self.inbox / "rec-x.json"
        try:
            os.symlink(outside, target)
        except OSError:  # no symlink privilege on this Windows box: a hard link is the same trap
            os.link(outside, target)
        got = tbs.store_for(self.home, name=names("rec-x", "rec-y"))(b"new")
        self.assertEqual(got, "rec-y")
        self.assertEqual(outside.read_bytes(), b"secret")
        self.assertEqual(sorted(self.files()), ["rec-x.json", "rec-y.json"])

    def test_link_at_part_name_is_never_followed(self):
        outside = self.tmp / "outside.txt"
        outside.write_bytes(b"secret")
        os.link(outside, self.inbox / "rec-x.part")
        got = tbs.store_for(self.home, name=names("rec-x", "rec-y"))(b"new")
        self.assertEqual(got, "rec-y")
        self.assertEqual(outside.read_bytes(), b"secret")

    def test_three_collisions_raise_and_write_nothing(self):
        (self.inbox / "rec-x.json").write_bytes(b"old")
        store = tbs.store_for(self.home, name=lambda: "rec-x")
        with self.assertRaises(FileExistsError):
            store(b"new")
        self.assertEqual(self.files(), ["rec-x.json"])
        self.assertEqual((self.inbox / "rec-x.json").read_bytes(), b"old")

    def test_oversize_or_non_bytes_is_refused_and_nothing_written(self):
        store = tbs.store_for(self.home)
        for data in (b"x" * (brain_tools.MAX_RECORD_BYTES + 1), "text", bytearray(b"x"), None):
            self.assertEqual(store(data), tbs.Refused("bad_record"))
        self.assertEqual(self.files(), [])
        self.assertRegex(store(b"x" * brain_tools.MAX_RECORD_BYTES), NAME)  # the cap itself is fine

    def test_hostile_generated_names_are_refused(self):
        def check(text):
            self.assertEqual(tbs.store_for(self.home, name=lambda: text)(b"x"), tbs.Refused("bad_name"))
        each(self, [t for t in HOSTILE_TEXT if not (type(t) is str and re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,63}", t))]
             + ["..", ".hidden", "a/b", "a\\b", "x" * 65, None], check)
        self.assertEqual(self.files(), [])


class LayoutRefusalTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def test_non_layout_is_refused(self):
        home = talk_home.ensure(str(self.tmp / "svc"))
        for bad in (None, str(self.tmp), home.inbox, {"root": home.root, "inbox": home.inbox},
                    talk_home.Refusal("X", "y"), tuple(dataclasses.astuple(home))):
            self.assertEqual(tbs.store_for(bad), tbs.Refused("not_a_layout"))

    def test_layout_from_another_root_is_refused(self):
        home = talk_home.ensure(str(self.tmp / "svc"))
        other = talk_home.ensure(str(self.tmp / "other"))
        forged = dataclasses.replace(home, inbox=other.inbox)
        self.assertEqual(tbs.store_for(forged), tbs.Refused("not_a_layout"))
        self.assertEqual(os.listdir(other.inbox), [])

    def test_open_box_wraps_ensure(self):
        store = tbs.open_box(str(self.tmp / "svc"))
        self.assertTrue(callable(store))
        name = store(b"x")
        self.assertEqual((self.tmp / "svc" / "inbox" / (name + ".json")).read_bytes(), b"x")
        self.assertEqual(tbs.open_box("relative\\svc"), tbs.Refused("ROOT_INVALID"))
        (self.tmp / "file").write_bytes(b"")
        self.assertIs(type(tbs.open_box(str(self.tmp / "file"))), tbs.Refused)


class DedupeStateTests(unittest.TestCase):
    """POLISHC6 F1: a duplicate key (any depth) or a non-int version makes the state unreadable, like malformed JSON."""

    TURN = "in:pc:7"
    ROW = '{"turn": "in:pc:7", "sha256": "%s", "name": "rec-old"}' % hashlib.sha256(b"x").hexdigest()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = talk_home.ensure(str(Path(tmp.name) / "svc"))
        self.inbox = Path(self.home.inbox)
        self.state = self.inbox / tbs.STATE
        (self.inbox / "rec-old.json").write_bytes(b"old")

    def doc(self, version="1", entries=None):
        return ('{"version": %s, "entries": [%s]}' % (version, self.ROW if entries is None else entries)).encode()

    def refused_like_malformed(self, data):
        self.state.write_bytes(data)
        self.assertIsNone(tbs._load(str(self.state)))
        store = tbs.store_for(self.home, name=names("rec-new"), turn=lambda: self.TURN)
        self.assertEqual(store(b"x"), "rec-new")  # no dedupe answer from the refused state
        self.assertEqual(store.failed["state_unreadable"], 1)
        self.assertEqual((self.inbox / "rec-old.json").read_bytes(), b"old")
        self.assertEqual((self.inbox / "rec-new.json").read_bytes(), b"x")
        self.assertEqual([r["name"] for r in json.loads(self.state.read_bytes())["entries"]], ["rec-new"])
        (self.inbox / "rec-new.json").unlink()

    def test_good_state_still_dedupes(self):
        self.state.write_bytes(self.doc())
        self.assertEqual([r["name"] for r in tbs._load(str(self.state))], ["rec-old"])
        store = tbs.store_for(self.home, name=lambda: self.fail("stored"), turn=lambda: self.TURN)
        self.assertEqual(store(b"x"), "rec-old")
        self.assertEqual(store.failed, {})

    def test_duplicate_keys_are_refused_at_every_level(self):
        row, sha = self.ROW, hashlib.sha256(b"x").hexdigest()
        cases = [
            b"{not json",  # the malformed baseline these must match
            ('{"version": 1, "entries": [], "entries": [%s]}' % row).encode(),  # last-wins would load the row
            ('{"version": 2, "version": 1, "entries": [%s]}' % row).encode(),
            ('{"version": 1, "version": 1, "entries": [%s]}' % row).encode(),
            self.doc(entries='{"turn": "in:pc:7", "sha256": "%s", "name": "rec-evil", "name": "rec-old"}' % sha),
            self.doc(entries='{"turn": "x", "turn": "in:pc:7", "sha256": "%s", "name": "rec-old"}' % sha),
            self.doc(entries='%s, {"turn": "in:pc:7", "sha256": "%s", "sha256": "%s", "name": "rec-old"}'
                     % (row, sha, sha)),
        ]
        cases += [self.doc(entries='{"turn": "in:pc:7", "sha256": "%s", "name": "rec-old", %s: 1, %s: 2}'
                           % (sha, json.dumps(k), json.dumps(k))) for k in HOSTILE_TEXT[:8]]
        each(self, cases, self.refused_like_malformed)

    def test_version_must_be_the_int_one(self):
        bad = ["true", "1.0", '"1"', "1e0", "1.00", "false", "null", "[1]", "{}", "0", "2", "-1"]
        bad += [json.dumps(v) for v in HOSTILE_NUMBERS if not (type(v) is int and v == 1)]
        each(self, [self.doc(version=v) for v in bad], self.refused_like_malformed)


if __name__ == "__main__":
    unittest.main()
