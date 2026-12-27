"""The writer of <folder>/work_briefs/<item id>.json, in temporary folders only."""
from __future__ import annotations

import _winapi
import contextlib
import json
import os
import tempfile
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from unittest import mock

from jarvis import clarify, work_brief_store, work_intake
from jarvis.face import service_host
from jarvis.face.proposals import item_id
from jarvis.work_brief_store import Refused, read_brief_state, write_brief

ITEM = item_id({"part": "V2", "work": "tarif defteri", "status": "sırada", "tone": "wait"})
SECRET = "gizli-hedef-4711"
BRIEF = clarify.ProjectBrief(
    goal=f"tarif saklamak {SECRET}", users="ben", platform="Windows", target_location="C:\\işler\\proj",
    definition_of_done="tarif eklenip aranabiliyor",
    acceptance_examples=(clarify.AcceptanceExample("tarif ekle", "test_add"),
                         clarify.AcceptanceExample("ekrana bak", manual=True)),
    constraints="yok", out_of_scope="bulut", data_sensitivity="düşük", outgoing_or_money=False)
OTHER = replace(BRIEF, goal="başka bir hedef")


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="AC7BRIEF1-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.home = self.root / "home"
        self.home.mkdir()
        self.place = self.home / "work_briefs"
        self.target = self.place / f"{ITEM}.json"

    def put(self, brief=BRIEF, item=ITEM, folder=None, **more):
        return write_brief(self.home if folder is None else folder, item, brief, clarify.brief_hash(brief), **more)

    def assert_nothing(self, got, reason):
        self.assertEqual(got, Refused(reason))
        self.assertEqual(list(self.home.iterdir()), [])


class RefusalTests(Base):
    def test_neg_an_empty_slot_writes_nothing(self):
        for slot in clarify.SLOTS:
            with self.subTest(slot=slot):
                self.assert_nothing(self.put(replace(BRIEF, **{slot: None if slot == "outgoing_or_money" else " "})),
                                    "empty_slot")
        unchecked = replace(BRIEF, acceptance_examples=(clarify.AcceptanceExample("tarif ekle"),))
        self.assert_nothing(self.put(unchecked), "empty_slot")

    def test_neg_no_acceptance_example_writes_nothing(self):
        self.assert_nothing(self.put(replace(BRIEF, acceptance_examples=())), "no_example")

    def test_neg_another_hash_writes_nothing(self):
        class Yes(str):
            __hash__ = str.__hash__

            def __ne__(self, other):
                return False

        good = clarify.brief_hash(BRIEF)
        for approved in (clarify.brief_hash(OTHER), good.upper(), good[:-1], "", None, Yes("x")):
            with self.subTest(approved=str(approved)[:8]):
                self.assert_nothing(write_brief(self.home, ITEM, BRIEF, approved), "other_hash")

    def test_changed_brief_is_refused(self):
        # Rebuilding fills the missing key, so only the rebuilt brief has the approved hash.
        loose = replace(BRIEF, acceptance_examples=({"text": "ekrana bak", "manual": True},))
        whole = replace(BRIEF, acceptance_examples=(clarify.AcceptanceExample("ekrana bak", manual=True),))
        approved = clarify.brief_hash(whole)
        self.assertNotEqual(approved, clarify.brief_hash(loose))
        self.assert_nothing(write_brief(self.home, ITEM, loose, approved), "other_hash")

    def test_neg_a_bad_item_id_is_refused(self):
        class Text(str):
            pass

        for bad in ("", ITEM[:-1], ITEM + "0", ITEM.upper().replace("0", "A"), "../" + ITEM[3:], "g" * 16,
                    "٠" * 16, ITEM[:-1] + "\n", Text(ITEM), None, 7, ["a"] * 16):
            with self.subTest(bad=repr(bad)[:30]):
                self.assertFalse(service_host._is_item(bad))
                self.assert_nothing(self.put(item=bad), "bad_item")
                self.assertEqual(read_brief_state(self.home, bad), "broken")
        self.assertTrue(service_host._is_item(ITEM))

    def test_neg_over_the_cap_is_refused(self):
        full = tuple(clarify.AcceptanceExample("ş" * clarify.MAX_TEXT, "ş" * clarify.MAX_TEXT)
                     for _ in range(clarify.MAX_EXAMPLES))
        self.assert_nothing(self.put(replace(BRIEF, acceptance_examples=full)), "too_big")

    def test_neg_the_cap_is_the_intakes_own(self):
        size = len(self.put().read_bytes())
        os.unlink(self.target)
        with mock.patch.object(work_intake, "BRIEF_CAP", size - 1):
            self.assertEqual(self.put(), Refused("too_big"))
        with mock.patch.object(work_intake, "BRIEF_CAP", size):
            self.assertEqual(self.put(), self.target)
            self.assertEqual(read_brief_state(self.home, ITEM), "ready")

    def test_neg_a_brief_of_another_shape_is_refused(self):
        class Brief(clarify.ProjectBrief):
            pass

        deep: list = []
        for _ in range(100_000):
            deep = [deep]
        good = clarify.brief_hash(BRIEF)
        for bad in (None, asdict(BRIEF), Brief(**vars(BRIEF)), replace(BRIEF, goal=7), replace(BRIEF, goal=object()),
                    replace(BRIEF, goal="\ud800"), replace(BRIEF, goal=deep), replace(BRIEF, acceptance_examples=None),
                    replace(BRIEF, goal="x" * (clarify.MAX_TEXT + 1))):
            with self.subTest(kind=type(bad).__name__):
                self.assert_nothing(write_brief(self.home, ITEM, bad, good), "bad_brief")
        while deep:  # taken apart by hand: freeing it whole would nest as deep
            deep = deep[0]

    def test_neg_a_folder_that_is_not_a_plain_local_one_is_refused(self):
        file = self.root / "file"
        file.write_bytes(b"x")
        link = self.root / "link"
        _winapi.CreateJunction(str(self.home), str(link))
        self.enterContext(contextlib.chdir(self.root))  # a relative folder would be a real one here
        for bad in (self.root / "none", file, link, "home", "", None, 7, "C:\\a\0b"):
            with self.subTest(bad=repr(bad)[-20:]):
                self.assertEqual(self.put(folder=bad) if bad is not None
                                 else write_brief(None, ITEM, BRIEF, clarify.brief_hash(BRIEF)), Refused("bad_folder"))
        self.assertEqual(list(self.home.iterdir()), [])
        self.assertFalse((self.root / "none").exists())
        with mock.patch.object(work_brief_store, "_plain", return_value=True):  # no share is ever asked
            for bad in ("\\\\host\\share\\home", "//host/share/home", "home"):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    work_brief_store._home(bad)

    def test_neg_a_refusal_carries_no_text_of_the_brief(self):
        with self.assertNoLogs():
            seen = [self.put(replace(BRIEF, users="")), write_brief(self.home, ITEM, BRIEF, "x"), self.put(),
                    self.put(OTHER)]
        self.assertEqual([type(x) is Refused for x in seen], [True, True, False, True])
        self.assertNotIn(SECRET, repr(seen))


class PlaceTests(Base):
    def test_neg_a_link_in_its_place_is_refused(self):
        away = self.root / "away"
        away.mkdir()
        _winapi.CreateJunction(str(away), str(self.place))
        self.assertEqual(self.put(), Refused("bad_place"))
        self.assertEqual(read_brief_state(self.home, ITEM), "broken")
        self.assertEqual(list(away.iterdir()), [])
        os.rmdir(self.place)
        self.place.mkdir()
        _winapi.CreateJunction(str(away), str(self.target))
        self.assertEqual(self.put(replace=True), Refused("bad_place"))
        self.assertEqual(read_brief_state(self.home, ITEM), "broken")
        self.assertEqual(list(away.iterdir()), [])

    def test_neg_a_file_link_in_its_place_is_refused(self):
        self.put()
        plain, real = os.lstat(self.home), os.lstat

        def lstat(path):  # a file symlink needs a privilege, so its attribute is shown here
            st = real(path)
            if Path(path) != self.target:
                return st
            return mock.Mock(st_mode=st.st_mode, st_file_attributes=0x400)

        self.assertFalse(plain.st_file_attributes & 0x400)
        with mock.patch.object(work_brief_store.os, "lstat", lstat):
            self.assertEqual(self.put(OTHER, replace=True), Refused("bad_place"))
            self.assertEqual(read_brief_state(self.home, ITEM), "broken")

    def test_neg_a_folder_or_a_file_in_the_way_is_refused(self):
        self.target.mkdir(parents=True)
        self.assertEqual(self.put(replace=True), Refused("bad_place"))
        self.assertTrue(self.target.is_dir())
        os.rmdir(self.target)
        os.rmdir(self.place)
        self.place.write_bytes(b"x")
        self.assertEqual(self.put(), Refused("bad_place"))
        self.assertEqual(self.place.read_bytes(), b"x")

    def test_neg_a_broken_write_leaves_no_half_file(self):
        self.place.mkdir()
        for name in ("fsync", "rename"):
            with self.subTest(name=name), mock.patch.object(work_brief_store.os, name, side_effect=OSError(28, "full")):
                self.assertEqual(self.put(), Refused("write_failed"))
            self.assertEqual(list(self.place.iterdir()), [])
        self.put()
        before = self.target.read_bytes()
        for name in ("fsync", "replace"):
            with self.subTest(over=name), mock.patch.object(work_brief_store.os, name, side_effect=OSError(28, "full")):
                self.assertEqual(self.put(OTHER, replace=True), Refused("write_failed"))
            self.assertEqual([p.read_bytes() for p in self.place.iterdir()], [before])

    def test_neg_a_stop_in_the_middle_leaves_no_half_file(self):
        with mock.patch.object(work_brief_store.os, "fsync", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            self.put()
        self.assertEqual(list(self.place.iterdir()), [])

    def test_neg_an_existing_brief_stays_without_replace(self):
        self.put()
        before = self.target.read_bytes()
        for more in ({}, {"replace": False}, {"replace": 1}):
            with self.subTest(more=more):
                self.assertEqual(self.put(OTHER, **more), Refused("exists"))
                self.assertEqual(self.target.read_bytes(), before)
        self.assertEqual(self.put(OTHER, replace=True), self.target)
        self.assertEqual(work_intake._read_brief(self.target), OTHER)
        self.assertEqual(list(self.place.iterdir()), [self.target])

    def test_neg_a_brief_that_came_in_the_meantime_stays(self):
        self.place.mkdir()
        self.target.write_bytes(b"theirs")
        with mock.patch.object(work_brief_store, "_same", return_value=None):
            self.assertEqual(self.put(replace=True), Refused("exists"))
        self.assertEqual([p.read_bytes() for p in self.place.iterdir()], [b"theirs"])

    def test_the_same_brief_again_is_not_written_again(self):
        self.put()
        with mock.patch.object(work_brief_store, "_put", side_effect=AssertionError("written")):
            self.assertEqual(self.put(), self.target)
            self.assertEqual(self.put(replace=True), self.target)
        self.target.write_bytes(self.target.read_bytes() + b" ")  # longer, same start
        self.assertEqual(self.put(), Refused("exists"))


class ReadBackTests(Base):
    def test_the_intake_reads_exactly_this_brief(self):
        big = tuple(clarify.AcceptanceExample('ş"\n' * 300, f"test_{n}") for n in range(clarify.MAX_EXAMPLES))
        for brief in (BRIEF, replace(BRIEF, acceptance_examples=big, outgoing_or_money=True)):
            with self.subTest(examples=len(brief.acceptance_examples)):
                self.assertEqual(self.put(brief, replace=True), self.target)
                got = work_intake._read_brief(self.target)
                self.assertEqual(got, brief)
                self.assertEqual(clarify.brief_hash(got), clarify.brief_hash(brief))
        self.assertEqual(json.loads(self.target.read_bytes()).keys(), asdict(BRIEF).keys())

    def test_state_is_missing_ready_or_broken(self):
        self.assertEqual(read_brief_state(self.root / "none", ITEM), "missing")
        self.assertEqual(read_brief_state(self.home, ITEM), "missing")
        self.place.mkdir()
        self.assertEqual(read_brief_state(self.home, ITEM), "missing")
        self.put()
        self.assertEqual(read_brief_state(self.home, ITEM), "ready")
        self.assertEqual(read_brief_state(str(self.home), ITEM), "ready")
        for raw in (b"", b"{", b"[]", b"\xff", json.dumps(asdict(replace(BRIEF, goal=""))).encode()):
            with self.subTest(raw=raw[:8]):
                self.target.write_bytes(raw)
                self.assertEqual(read_brief_state(self.home, ITEM), "broken")
        for folder in (None, 7, "home", "C:\\a\0b"):
            with self.subTest(folder=folder):
                self.assertEqual(read_brief_state(folder, ITEM), "broken")
        with mock.patch.object(work_brief_store.os, "lstat", side_effect=PermissionError(13, "no")):
            self.assertEqual(read_brief_state(self.home, ITEM), "broken")


if __name__ == "__main__":
    unittest.main()
