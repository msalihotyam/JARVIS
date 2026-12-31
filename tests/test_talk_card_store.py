"""CARDSTORE1: the insert-only approval card store (restart rebuild, single use, fail closed)."""

import contextlib
import io
import itertools
import json
import os
import stat
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock

from jarvis import talk_card
from jarvis import talk_card_store as cs
from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, HOSTILE_TEXT, deep_json, each

TEXT, ACTION, CITED = "Send the report", "send_mail", ["t1"]


def rng(start=1):
    n = itertools.count(start)
    return lambda k: next(n).to_bytes(k, "big")


def tap(card_id, choice="approve", time=1010.0, seq=1, view="pc"):
    return talk_card.Tap(card_id, choice, view, seq, time)


class _Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.path = os.path.join(tmp.name, "cards.jsonl")

    def open(self, path=None):
        store = cs.open_store(path or self.path)
        self.assertIsInstance(store, cs.CardStore)
        return store

    def make(self, store, start=1, now=1000.0, ttl=60.0):
        out = store.create(TEXT, ACTION, CITED, now, ttl, rng(start))
        self.assertEqual(out.verdict, talk_card.CREATED)
        return out.card

    def data(self):
        with open(self.path, "rb") as fh:
            return fh.read()

    def write(self, data):
        with open(self.path, "wb") as fh:
            fh.write(data)

    def assert_refused(self, reasons, path=None):
        got = cs.open_store(path or self.path)
        self.assertIsInstance(got, cs.Refused)
        self.assertIn(got.reason, (reasons,) if isinstance(reasons, str) else reasons)


class StoreTest(_Base):
    def test_restart_rebuilds_the_card(self):
        card = self.make(self.open())
        again = self.open()  # a new store on the same file: the service restarted
        self.assertEqual(again.cards, {card.card_id: card})
        self.assertEqual(card.status, talk_card.PENDING)

    def test_resolve_once_then_refused_even_after_restart(self):
        store = self.open()
        card = self.make(store)
        first = store.resolve(tap(card.card_id))
        self.assertTrue(first.approved)
        self.assertTrue(talk_card.verify(first.card, TEXT, ACTION, CITED))
        second = store.resolve(tap(card.card_id, seq=2))
        self.assertEqual((second.verdict, second.reason), (talk_card.REFUSED, "already resolved"))
        again = self.open()
        self.assertEqual(again.cards[card.card_id].status, talk_card.APPROVED)
        third = again.resolve(tap(card.card_id, choice="reject", seq=3))
        self.assertEqual((third.verdict, third.reason), (talk_card.REFUSED, "already resolved"))
        self.assertEqual(len(self.data().splitlines()), 2)

    def test_a_decision_taken_back_closes_the_card_for_good(self):
        """F5: a stored yes or no whose ledger write never happened is closed by the store's own record."""
        for start, choice in ((1, "approve"), (50, "reject")):
            with self.subTest(choice):
                store = self.open()
                card = self.make(store, start=start)
                store.resolve(tap(card.card_id, choice=choice))
                lines = len(self.data().splitlines())
                out = store.take_back(card.card_id, 1011.0)
                self.assertEqual((out.verdict, out.record), (cs.TAKEN_BACK, {
                    "event": cs.TAKEN_BACK_EVENT, "card_id": card.card_id, "time": 1011.0}))
                self.assertEqual(len(self.data().splitlines()), lines + 1)
                for seen in (store, self.open()):  # now and after a restart
                    self.assertEqual(seen.cards[card.card_id].status, cs.TAKEN_BACK)
                    self.assertFalse(seen.resolve(tap(card.card_id, seq=2)).approved)
                    self.assertEqual(seen.take_back(card.card_id, 1012.0).reason, "not_decided")

    def test_neg_only_a_decided_card_is_taken_back(self):
        store = self.open()
        card = self.make(store)
        before = self.data()
        for card_id in (card.card_id, "c" * 32, "", None, 7, [card.card_id]):
            out = store.take_back(card_id, 1011.0)
            self.assertEqual((out.verdict, out.reason), (talk_card.REFUSED, "not_decided"))
        store.resolve(tap(card.card_id))
        before = self.data()
        for now in (999.0, float("nan"), float("inf"), "1011", None, True):
            out = store.take_back(card.card_id, now)
            self.assertEqual((out.verdict, out.reason), (talk_card.REFUSED, "bad_time"), now)
        self.assertEqual(self.data(), before)
        self.assertEqual(store.cards[card.card_id].status, talk_card.APPROVED)

    def test_neg_a_huge_time_is_a_bad_time(self):
        """CDX F10: an int too large for a float is refused like any bad time, by the call and by a start on its record."""
        store = self.open()
        card = self.make(store)
        store.resolve(tap(card.card_id))
        before = self.data()
        for now in (10 ** 400, -10 ** 400, 2 * int(sys.float_info.max)):
            with self.subTest(now=str(now)[:8]):
                self.write(before)
                out = store.take_back(card.card_id, now)
                self.assertEqual((out.verdict, out.reason), (talk_card.REFUSED, "bad_time"))
                self.assertEqual((self.data(), store.cards[card.card_id].status), (before, talk_card.APPROVED))
                record = {"event": cs.TAKEN_BACK_EVENT, "card_id": card.card_id, "time": now}
                self.write(before + (json.dumps(record) + "\n").encode("ascii"))
                self.assertEqual(cs.open_store(self.path).reason, "corrupt_log")

    def test_neg_a_forged_taking_back_refuses_the_file(self):
        store = self.open()
        card = self.make(store)
        created = self.data()
        store.resolve(tap(card.card_id))
        answered = self.data()

        def back(**changes):
            record = {"event": cs.TAKEN_BACK_EVENT, "card_id": card.card_id, "time": 1011.0, **changes}
            return (json.dumps(record) + "\n").encode("ascii")
        self.write(answered + back())
        self.assertEqual(self.open().cards[card.card_id].status, cs.TAKEN_BACK)  # the true form opens
        for name, data in (("before its answer", created + back() + answered[len(created):]),
                           ("no answer at all", created + back()),
                           ("twice", answered + back() + back()),
                           ("extra key", answered + back(why="x")),
                           ("other card", answered + back(card_id="c" * 32)),
                           ("time before the card", answered + back(time=1.0)),
                           ("time as text", answered + back(time="1011"))):
            with self.subTest(name):
                self.write(data)
                self.assert_refused("corrupt_log")

    def test_expired_card_is_refused_and_stays_expired(self):
        store = self.open()
        card = self.make(store)
        out = store.resolve(tap(card.card_id, time=card.expires_at))
        self.assertEqual((out.verdict, out.reason), (talk_card.REFUSED, "card expired"))
        self.assertFalse(out.approved)
        again = self.open()
        self.assertEqual(again.cards[card.card_id].status, talk_card.EXPIRED)
        late = again.resolve(tap(card.card_id, time=1001.0, seq=2))
        self.assertEqual((late.verdict, late.reason), (talk_card.REFUSED, "already resolved"))

    def test_file_bytes_only_grow(self):
        store = self.open()
        a, b = self.make(store), self.make(store, start=9)
        steps = [
            (lambda: store.resolve(tap(a.card_id)), True),
            (lambda: store.resolve(tap(a.card_id, seq=2)), False),
            (lambda: store.resolve(tap(b.card_id, choice="reject", seq=3)), True),
            (lambda: store.create("", ACTION, CITED, 1000.0, 60.0, rng(20)), False),
            (lambda: store.resolve(tap("card-" + "0" * 32, seq=4)), False),
        ]
        prev = self.data()
        for step, grows in steps:
            step()
            now = self.data()
            self.assertTrue(now.startswith(prev))  # an existing record is never rewritten
            self.assertEqual(len(now) > len(prev), grows)
            prev = now
        self.assertEqual(len(prev.splitlines()), 4)

    def test_open_never_writes(self):
        self.assertEqual(self.open().cards, {})
        self.assertFalse(os.path.exists(self.path))
        refused = self.open().create("", ACTION, CITED, 1000.0, 60.0, rng())
        self.assertEqual(refused.verdict, talk_card.REFUSED)
        self.assertFalse(os.path.exists(self.path))
        self.make(self.open())
        before = self.data()
        self.open(), self.open()
        self.assertEqual(self.data(), before)

    def test_full_store_refuses_new_records_and_keeps_the_file(self):
        store = self.open()
        card = self.make(store)
        before = self.data()
        with mock.patch.object(cs, "MAX_BYTES", len(before) + 10):
            out = store.create(TEXT, ACTION, CITED, 1000.0, 60.0, rng(9))
        self.assertEqual((out.verdict, out.reason), (talk_card.REFUSED, "store_full"))
        self.assertEqual(self.data(), before)
        self.assertEqual(store.cards, {card.card_id: card})

    def test_store_full_leaves_memory_equal_to_file(self):
        store, other = self.open(), self.open()
        card = self.make(other)
        self.assertTrue(other.resolve(tap(card.card_id)).approved)
        with mock.patch.object(cs, "MAX_BYTES", len(self.data())):
            out = store.create(TEXT, ACTION, CITED, 1000.0, 60.0, rng(9))
        self.assertEqual((out.verdict, out.reason), (talk_card.REFUSED, "store_full"))
        self.assertEqual(self.open().cards[card.card_id].status, talk_card.APPROVED)
        self.assertEqual(store.cards, self.open().cards)

    def test_write_failure_is_a_refusal(self):
        store = self.open(os.path.join(self.dir, "missing", "cards.jsonl"))
        out = store.create(TEXT, ACTION, CITED, 1000.0, 60.0, rng())
        self.assertEqual((out.verdict, out.reason), (talk_card.REFUSED, "write_failed"))
        self.assertEqual(store.cards, {})

    def test_hostile_input_never_raises_nor_corrupts_the_file(self):
        store = self.open()
        card = self.make(store)
        ids = rng(100)

        def text(value):
            before = self.data()
            out = store.create(value, ACTION, CITED, 1000.0, 60.0, ids)
            if out.verdict == talk_card.REFUSED:
                self.assertEqual(self.data(), before)
            else:  # visible text is a card like any other and reads back exactly
                self.assertEqual(self.open().cards[out.card.card_id], out.card)

        def unchanged(out):
            before = self.data()
            self.assertEqual(out().verdict, talk_card.REFUSED)
            self.assertEqual(self.data(), before)

        each(self, HOSTILE_TEXT, text)
        each(self, HOSTILE_NUMBERS, lambda v: unchanged(lambda: store.create(TEXT, ACTION, CITED, 1000.0, v, ids)))
        each(self, HOSTILE_NUMBERS, lambda v: unchanged(lambda: store.resolve(tap(card.card_id, time=v))))
        each(self, HOSTILE_NUMBERS, lambda v: unchanged(lambda: store.resolve(tap(card.card_id, seq=v))))
        each(self, [None, {"card_id": card.card_id}, card], lambda v: unchanged(lambda: store.resolve(v)))
        each(self, [None, 5, b"x", "", "a\x00b"], lambda v: self.assertEqual(cs.open_store(v), cs.Refused("bad_path")))
        self.assertEqual(self.open().cards[card.card_id].status, talk_card.PENDING)


class TamperTest(_Base):
    def test_corrupt_file_gives_no_cards_and_a_reason(self):
        store = self.open()
        card = self.make(store)
        good = self.data()
        bad = [b"garbage\n", b"{}\n", b"[]\n", b"\xff\n", good.replace(b"\n", b"\r\n"), b"\n",
               good + b"\n", b"\t" + good, good + b"\x00\n", b'{"x":NaN}\n', b'{"x":-Infinity}\n',
               good[:-2] + b',"event":"created"}\n', deep_json().encode("ascii") + b"\n"]
        bad += [v.encode("utf-8", "surrogatepass") + b"\n" for v in HOSTILE_JSON]
        bad += [good + v for v in bad]

        def check(value):
            self.write(value)
            self.assert_refused(("corrupt_file", "corrupt_log"))
            out = store.resolve(tap(card.card_id))  # an open store fails closed too, memory cleared
            self.assertEqual(out.verdict, talk_card.REFUSED)
            self.assertIn(out.reason, ("corrupt_file", "corrupt_log"))
            self.assertEqual(store.cards, {})
            self.assertEqual(self.data(), value)

        each(self, bad, check)
        for value in (b'{"x":NaN}\n', b'{"x":-Infinity}\n', good[:-2] + b',"event":"created"}\n'):
            self.write(value)
            self.assert_refused("corrupt_file")  # refused while parsing, before any record is looked at

    def test_replayed_or_forged_records_never_approve(self):
        store = self.open()
        card = self.make(store)
        created = self.data()
        store.resolve(tap(card.card_id))
        approved = self.data()
        tap_line = approved[len(created):]
        record = json.loads(tap_line)

        def line(**changes):
            return json.dumps(dict(record, **changes), separators=(",", ":")).encode("ascii") + b"\n"

        forged = [
            approved + tap_line,  # the same approval replayed
            approved + line(sequence=2),  # a second approval
            created + line(time=card.expires_at),  # approved at expiry
            created + line(time=card.expires_at + 3600),  # approved after expiry
            created + line(time=card.created_at - 1),  # approved before creation
            created + line(choice="reject"),  # status edited against the choice
            approved.replace(b'"status":"APPROVED"', b'"status":"REJECTED"'),
            created + line(card_id="card-" + "0" * 32),  # a tap on no card
            created + line(extra=1),  # an extra field
            created + created,  # the same card created twice
            tap_line + created,  # tap before its card
        ]
        each(self, forged, lambda v: (self.write(v), self.assert_refused("corrupt_log")))

    def test_oversize_file_is_refused_unread(self):
        self.write(b"")
        os.truncate(self.path, cs.MAX_BYTES + 1)  # sparse: nothing past the cap is written
        self.assert_refused("too_large")

    def test_hard_link_and_folder_are_never_read(self):
        store = self.open()
        card = self.make(store)
        before = self.data()
        other = os.path.join(self.dir, "other.jsonl")
        os.link(self.path, other)
        self.assert_refused("not_plain_file")
        self.assert_refused("not_plain_file", other)
        out = store.resolve(tap(card.card_id))
        self.assertEqual((out.verdict, out.reason), (talk_card.REFUSED, "not_plain_file"))
        self.assertEqual(store._file.save(b"x\n", len(before)), cs.Refused("not_plain_file"))
        self.assertEqual(self.data(), before)
        os.unlink(other)
        self.assertEqual(self.open().cards, {card.card_id: card})
        folder = os.path.join(self.dir, "folder")
        os.mkdir(folder)
        self.assert_refused("not_plain_file", folder)

    def test_symlink_is_never_read(self):
        self.make(self.open())
        link = os.path.join(self.dir, "link.jsonl")
        try:
            os.symlink(self.path, link)
        except OSError:
            self.skipTest("symlinks are not allowed here")
        self.assert_refused("not_plain_file", link)


class ParentTest(_Base):
    """PPCARD1: a folder above the card file that is a junction is never followed."""

    def setUp(self):
        super().setUp()
        self.folder = os.path.join(self.dir, "state")
        self.path = os.path.join(self.folder, "cards.jsonl")
        os.mkdir(self.folder)

    def junction(self, target, link):
        import _winapi
        _winapi.CreateJunction(target, link)
        self.addCleanup(os.rmdir, link)  # the link only, never what is behind it

    def swap(self):
        """The folder moves away and a junction to it takes its name."""
        moved = os.path.join(self.dir, "moved")
        os.rename(self.folder, moved)
        self.junction(moved, self.folder)

    @unittest.skipUnless(os.name == "nt", "junctions")
    def test_junction_parent_refused(self):
        link = os.path.join(self.dir, "link")
        self.junction(self.folder, link)
        os.mkdir(os.path.join(self.folder, "sub"))
        paths = [os.path.join(link, "cards.jsonl"), os.path.join(link, "sub", "cards.jsonl"),
                 os.path.join(link, "missing", "cards.jsonl")]
        each(self, paths, lambda path: self.assert_refused("not_plain_file", path))  # no card file yet
        self.assertEqual(os.listdir(self.folder), ["sub"])
        self.make(self.open())
        before = self.data()
        self.assert_refused("not_plain_file", paths[0])  # a good file behind the junction is not read either
        with contextlib.chdir(link):
            self.assert_refused("not_plain_file", "cards.jsonl")
        self.assertEqual(self.data(), before)

    def test_plain_parent_still_opens(self):
        card = self.make(self.open())
        self.assertEqual(self.open().cards, {card.card_id: card})
        with contextlib.chdir(self.folder):
            self.assertEqual(self.open("cards.jsonl").cards, {card.card_id: card})
        self.assertEqual(self.open(os.path.join(self.dir, "none", "sub", "cards.jsonl")).cards, {})

    @unittest.skipUnless(os.name == "nt", "junctions")
    def test_junction_with_an_odd_name_is_not_followed(self):
        """lstat of such a folder looks at another name and finds nothing, the open goes through it."""
        self.make(self.open())
        before = self.data()

        def check(name):
            link = os.path.join(self.dir, name)
            self.junction(self.folder, "\\\\?\\" + link)
            for folder in (link, "\\\\?\\" + link, link.replace("\\", "/")):
                self.assert_refused("not_plain_file", os.path.join(folder, "cards.jsonl"))
                self.assert_refused("not_plain_file", os.path.join(folder, "new.jsonl"))
                self.assertEqual(cs._CardFile(os.path.join(folder, "new.jsonl")).save(b"x\n", 0),
                                 cs.Refused("not_plain_file"))
                self.assertEqual(cs._CardFile(os.path.join(folder, "cards.jsonl")).save(b"x\n", len(before)),
                                 cs.Refused("not_plain_file"))

        each(self, ["name ", "two  ", "dot.", "dot.. ", "nul", "CON", "aux.d"], check)
        self.assertEqual(os.listdir(self.folder), ["cards.jsonl"])
        self.assertEqual(self.data(), before)

    @unittest.skipUnless(os.name == "nt", "junctions")
    def test_relative_path_below_a_junction_with_an_odd_name_is_refused(self):
        os.mkdir(os.path.join(self.folder, "sub"))

        def check(name):
            link = os.path.join(self.dir, name)
            self.junction(self.folder, "\\\\?\\" + link)
            with contextlib.chdir(os.path.join(link, "sub")):
                for path in ("cards.jsonl", os.path.splitdrive(link)[0] + "cards.jsonl"):
                    self.assert_refused("not_plain_file", path)
                    self.assertEqual(cs._CardFile(path).save(b"x\n", 0), cs.Refused("not_plain_file"))

        each(self, ["name ", "nul"], check)
        self.assertEqual(os.listdir(os.path.join(self.folder, "sub")), [])

    def test_odd_name_anywhere_in_the_path_is_refused(self):
        names = ["name ", "name.", "a. .", " ", ".", "..", "...", "nul", "Nul.txt", "nul .txt", "nul:s", "name :s",
                 "CON", "prn", "aux", "com0", "COM1", "com\u00b9", "lpt9", "lpt\u00b3.a.b", "CONIN$", "conout$", "clock$"]

        def check(name):
            for path in (os.path.join(self.folder, name, "cards.jsonl"), os.path.join(self.folder, name),
                         os.path.join(self.folder, name, "sub", "cards.jsonl"), name, "C:" + name):
                self.assert_refused("not_plain_file", path)
                self.assertEqual(cs._CardFile(path).save(b"x\n", 0), cs.Refused("not_plain_file"))

        each(self, names, check)
        self.assertEqual(os.listdir(self.folder), [])

    def test_name_that_only_looks_odd_still_opens(self):
        def check(name):
            folder = os.path.join(self.folder, name)
            os.mkdir(folder)
            for path in [os.path.join(folder, name)] + ["\\\\?\\" + os.path.join(folder, "ext")] * (os.name == "nt"):
                card = self.make(self.open(path))
                self.assertEqual(self.open(path).cards, {card.card_id: card})

        each(self, ["a b.c", " lead", ".hidden", "null", "console", "com10", "com", "x.nul", "nul_", "conin",
                    "CON\u0130N$.txt", "con\u0131n$", "cloc\u212a$"], check)  # no ASCII i or k: no device name

    @unittest.skipUnless(os.name == "nt", "junctions")
    def test_parent_turned_junction_refuses_an_open_store(self):
        store = self.open()
        card = self.make(store)
        before = self.data()
        self.swap()
        out = store.resolve(tap(card.card_id))
        self.assertEqual((out.verdict, out.reason), (talk_card.REFUSED, "not_plain_file"))
        self.assertEqual(store.cards, {})
        self.assertEqual(self.data(), before)

    @unittest.skipUnless(os.name == "nt", "junctions")
    def test_parent_turned_junction_between_read_and_append_is_refused(self):
        store = self.open()

        def swap_then_bytes(k):  # the card operation runs after the read and before the append
            self.swap()
            return bytes(k)

        out = store.create(TEXT, ACTION, CITED, 1000.0, 60.0, swap_then_bytes)
        self.assertEqual((out.verdict, out.reason), (talk_card.REFUSED, "not_plain_file"))
        self.assertEqual(os.listdir(os.path.join(self.dir, "moved")), [])

    def after_look(self, number, act):
        """act() runs right after the number-th look at the folders has answered."""
        real, looks = cs._parents, itertools.count(1)

        def look(path):
            answer = real(path)
            if next(looks) == number:
                act()
            return answer

        return mock.patch.object(cs, "_parents", look)

    @contextlib.contextmanager
    def detour(self, number):
        """After that look the folder is a junction to "other"; right after the open it is itself again."""
        import _winapi
        other, moved = os.path.join(self.dir, "other"), os.path.join(self.dir, "moved")
        os.makedirs(other, exist_ok=True)
        real, opened = os.open, []

        def away():
            os.rename(self.folder, moved)
            _winapi.CreateJunction(other, self.folder)

        def open_then_back(path, *args, **kwargs):
            fd = real(path, *args, **kwargs)
            if os.path.exists(moved):
                os.rmdir(self.folder)  # the junction only
                os.rename(moved, self.folder)
                opened.append(path)
            return fd

        with self.after_look(number, away), mock.patch.object(os, "open", open_then_back):
            yield other
        self.assertEqual(opened, [self.path])

    @contextlib.contextmanager
    def two_swaps(self, number):
        """After that look "state" is a junction to "other". The next look sees other/sub, and before it comes
        to "state" that is a plain folder again, with a junction "sub" to other/sub in it."""
        import _winapi
        sub, other = os.path.dirname(self.path), os.path.join(self.dir, "other")
        real, steps = os.lstat, []

        def first():
            os.rename(self.folder, os.path.join(self.dir, "moved"))
            _winapi.CreateJunction(other, self.folder)
            steps.append(1)

        def lstat(path):
            answer = real(path)
            if path == sub and steps == [1]:
                steps.append(2)
                os.rmdir(self.folder)  # the junction only
                os.mkdir(self.folder)
                self.junction(os.path.join(other, "sub"), sub)
            return answer

        with self.after_look(number, first), mock.patch.object(os, "lstat", lstat):
            yield
        self.assertEqual(steps, [1, 2])

    def below_sub(self):
        """The card file is state/sub/cards.jsonl with one card in it, and other/sub holds a copy."""
        self.path = os.path.join(self.folder, "sub", "cards.jsonl")
        os.mkdir(os.path.dirname(self.path))
        store = self.open()
        card = self.make(store)
        copy = os.path.join(self.dir, "other", "sub", "cards.jsonl")
        os.makedirs(os.path.dirname(copy))
        with open(copy, "wb") as fh:
            fh.write(self.data())
        return store, card, copy

    @unittest.skipUnless(os.name == "nt", "junctions")
    def test_load_refuses_two_swaps_around_the_second_look(self):
        self.below_sub()
        with self.two_swaps(1):
            self.assert_refused("file_changed")

    @unittest.skipUnless(os.name == "nt", "junctions")
    def test_save_refuses_two_swaps_around_the_second_look(self):
        store, card, copy = self.below_sub()
        before = self.data()
        with self.two_swaps(3):  # load looks twice, then save looks
            out = store.resolve(tap(card.card_id))
        self.assertEqual((out.verdict, out.reason), (talk_card.REFUSED, "file_changed"))
        for path in (copy, os.path.join(self.dir, "moved", "sub", "cards.jsonl")):
            with open(path, "rb") as fh:
                self.assertEqual(fh.read(), before)

    def test_another_plain_folder_in_the_place_of_a_parent_is_refused(self):
        store, card, _ = self.below_sub()
        before, moved = self.data(), os.path.join(self.dir, "moved")

        def new_top():  # "sub" stays the same folder, only the one above it is another
            os.rename(self.folder, moved)
            os.mkdir(self.folder)
            os.rename(os.path.join(moved, "sub"), os.path.dirname(self.path))

        def other_folder():
            os.rename(self.folder, moved + "2")
            os.rename(os.path.join(self.dir, "other"), self.folder)

        with self.after_look(1, new_top):
            self.assert_refused("file_changed")
        with self.after_look(3, other_folder):
            out = store.resolve(tap(card.card_id))
        self.assertEqual((out.verdict, out.reason), (talk_card.REFUSED, "file_changed"))
        self.assertEqual(self.data(), before)  # the other folder's file

    def test_a_refused_load_reads_no_byte(self):
        self.make(self.open())
        reads = []

        class Raw(io.FileIO):
            def readinto(self, buffer):
                reads.append(len(buffer))
                return super().readinto(buffer)

            def readall(self):
                reads.append(-1)
                return super().readall()

        def spy(fd, mode):
            self.assertEqual(mode, "rb")
            return io.BufferedReader(Raw(fd, mode))

        with mock.patch.object(cs, "open", spy, create=True):
            self.open()
            self.assertTrue(reads)  # the spy sees the read of a good load
            reads.clear()
            with mock.patch.object(cs, "_in_place", return_value=False) as asked:
                self.assert_refused("file_changed")
            asked.assert_called_once()
            self.assertEqual(reads, [])

    @unittest.skipUnless(os.name == "nt", "junctions")
    def test_load_refuses_a_parent_swapped_after_the_check(self):
        self.make(self.open())
        before = self.data()
        with self.after_look(1, self.swap):
            self.assert_refused("file_changed")
        self.assertEqual(self.data(), before)

    @unittest.skipUnless(os.name == "nt", "junctions")
    def test_save_refuses_a_parent_swapped_after_the_check(self):
        store = self.open()
        card = self.make(store)
        before = self.data()
        with self.after_look(3, self.swap):  # load looks twice, then save looks
            out = store.resolve(tap(card.card_id))
        self.assertEqual((out.verdict, out.reason), (talk_card.REFUSED, "file_changed"))
        self.assertEqual(store.cards, {card.card_id: card})
        self.assertEqual(self.data(), before)

    @unittest.skipUnless(os.name == "nt", "junctions")
    def test_first_save_writes_nothing_behind_a_parent_swapped_after_the_check(self):
        store = self.open()
        with self.after_look(2, self.swap):  # no file yet: load looks once
            out = store.create(TEXT, ACTION, CITED, 1000.0, 60.0, rng())
        self.assertEqual((out.verdict, out.reason), (talk_card.REFUSED, "file_changed"))
        self.assertEqual(store.cards, {})
        self.assertEqual(self.data(), b"")  # accepted limit: the new file stays, empty

    @unittest.skipUnless(os.name == "nt", "junctions")
    def test_load_refuses_a_parent_swapped_and_swapped_back(self):
        self.make(self.open())
        with self.detour(1) as other:
            with open(os.path.join(other, "cards.jsonl"), "wb") as fh:
                fh.write(self.data())
            self.assert_refused("file_changed")

    @unittest.skipUnless(os.name == "nt", "junctions")
    def test_save_refuses_a_parent_swapped_and_swapped_back(self):
        store = self.open()
        with self.detour(2) as other:
            out = store.create(TEXT, ACTION, CITED, 1000.0, 60.0, rng())
        self.assertEqual((out.verdict, out.reason), (talk_card.REFUSED, "file_changed"))
        self.assertEqual(os.listdir(self.folder), [])
        self.assertEqual(os.path.getsize(os.path.join(other, "cards.jsonl")), 0)
        os.unlink(os.path.join(other, "cards.jsonl"))
        card = self.make(store)
        before = self.data()
        with self.detour(3):
            with open(os.path.join(other, "cards.jsonl"), "wb") as fh:
                fh.write(before)
            out = store.resolve(tap(card.card_id))
        self.assertEqual((out.verdict, out.reason), (talk_card.REFUSED, "file_changed"))
        self.assertEqual(self.data(), before)
        with open(os.path.join(other, "cards.jsonl"), "rb") as fh:
            self.assertEqual(fh.read(), before)

    def test_symlink_or_unreadable_parent_is_refused(self):
        self.make(self.open())
        real = os.lstat
        link = types.SimpleNamespace(st_mode=stat.S_IFLNK | 0o777)  # as a POSIX lstat answers: no attributes

        for name, answer in {"symlink": {"return_value": link}, "denied": {"side_effect": PermissionError}}.items():
            fake = mock.Mock(**answer)
            with self.subTest(name), mock.patch.object(
                    os, "lstat", lambda p, fake=fake: fake(p) if p == self.folder else real(p)):
                self.assert_refused("not_plain_file")
                fake.assert_called_once_with(self.folder)


class RaceTest(_Base):
    def test_a_stale_second_store_cannot_approve_again(self):
        a = self.open()
        card = self.make(a)
        b = self.open()
        self.assertTrue(a.resolve(tap(card.card_id)).approved)
        self.assertEqual(b.cards[card.card_id].status, talk_card.PENDING)  # b is stale
        out = b.resolve(tap(card.card_id, seq=2))
        self.assertEqual((out.verdict, out.reason), (talk_card.REFUSED, "already resolved"))
        self.assertEqual(b.cards[card.card_id].status, talk_card.APPROVED)
        one, two = self.make(a, start=10), self.make(b, start=20)
        self.assertEqual(set(self.open().cards), {card.card_id, one.card_id, two.card_id})

    def test_stores_racing_on_one_card_approve_once(self):
        card = self.make(self.open())
        stores = [self.open() for _ in range(4)]
        barrier = threading.Barrier(len(stores))
        results = []

        def run(i):
            barrier.wait(timeout=30)
            results.append(stores[i].resolve(tap(card.card_id, seq=i)))

        threads = [threading.Thread(target=run, args=(i,)) for i in range(len(stores))]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        self.assertEqual(len(results), len(stores))
        self.assertEqual(sum(o.approved for o in results), 1)
        self.assertEqual(sorted(o.reason for o in results if not o.approved), ["already resolved"] * 3)
        self.assertEqual(len(self.data().splitlines()), 2)

    def test_append_refuses_when_the_file_moved_on(self):
        self.make(self.open())
        before = self.data()
        self.assertEqual(cs._CardFile(self.path).save(b"x\n", 0), cs.Refused("file_changed"))
        self.assertEqual(self.data(), before)


CUT = b'{"event":"tap","card_id":"SECRET'


class TornTailTest(_Base):
    """A write that a power cut stopped half way: left out, and it opens nothing."""

    def closed(self, store, card, seq=9):
        out = store.resolve(tap(card.card_id, seq=seq))
        self.assertEqual(out.verdict, talk_card.REFUSED)
        self.assertFalse(out.approved)

    def torn(self, tail=CUT, cards=1):
        store = self.open()
        made = [self.make(store, start=1 + 40 * n) for n in range(cards)]
        self.write(self.data() + tail)
        return made

    def test_neg_a_torn_tail_never_reopens_a_used_card(self):
        store = self.open()
        card = self.make(store)
        before = len(self.data())
        self.assertTrue(store.resolve(tap(card.card_id)).approved)
        whole = self.data()
        for cut in range(before + 1, len(whole)):  # the answer itself is what the power cut stopped
            with self.subTest(cut=cut):
                self.write(whole[:cut])
                again = self.open()
                self.assertNotIn(talk_card.PENDING, [c.status for c in again.cards.values()])
                self.closed(again, card)
                self.closed(store, card)  # a store that was open all the time
                self.assertEqual(self.data(), whole[:cut])  # a refused tap writes nothing

    def test_neg_an_approved_card_before_a_torn_tail_is_closed(self):
        store = self.open()
        card = self.make(store)
        self.assertTrue(store.resolve(tap(card.card_id)).approved)
        self.write(self.data() + CUT)
        self.closed(self.open(), card)
        self.make(self.open(), start=60)  # and after the tail went too
        self.closed(self.open(), card)
        self.assertNotIn(CUT, self.data())

    def test_neg_a_damaged_whole_line_is_still_refused(self):
        self.make(self.open())
        good = self.data()
        for bad in (CUT + b"\n", good[: len(good) // 2] + b"\n", b"\x00" * 8 + b"\n"):
            for data in (bad, good + bad, good + bad + CUT, bad + good, good + bad + good):
                with self.subTest(data=data[-60:]):
                    self.write(data)
                    self.assert_refused("corrupt_file")
                    self.assertEqual(self.data(), data)

    def test_neg_two_writers_after_a_cut_lose_no_line(self):
        for _ in range(5):
            self.write(b"")
            old = self.torn(cards=2)
            stores = [self.open(), self.open()]
            gate, results = threading.Barrier(2), []

            def run(store, start, gate=gate, results=results):
                gate.wait(timeout=30)
                results.append(store.create(TEXT, ACTION, CITED, 1000.0, 60.0, rng(start)))

            threads = [threading.Thread(target=run, args=(s, 100 + 40 * n)) for n, s in enumerate(stores)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=60)
            self.assertEqual([out.verdict for out in results], [talk_card.CREATED] * 2)
            made = [out.card for out in results]
            cards = self.open().cards
            self.assertEqual({c.card_id for c in made + old}, set(cards))
            self.assertNotIn(CUT, self.data())
            for card in old:
                self.closed(self.open(), card)

    def test_a_new_card_works_after_a_cut(self):
        old = self.torn(cards=2)
        store = self.open()
        with self.assertLogs(cs._log, "WARNING") as told:
            new = self.make(store, start=100)
            self.assertTrue(store.resolve(tap(new.card_id)).approved)  # says nothing a second time
        self.assertEqual(len(told.output), 1)
        self.assertIn("yarım kalan kayıt atıldı", told.output[0])
        self.assertNotIn("SECRET", told.output[0])
        for line in self.data().splitlines():
            json.loads(line)
        again = self.open()
        self.assertEqual(again.cards[new.card_id].status, talk_card.APPROVED)
        for card in old:
            self.assertEqual(again.cards[card.card_id].status, talk_card.REJECTED)
            self.closed(again, card)

    def test_what_a_tail_may_be(self):
        for tail in (b"\x00" * 300, b" ", b"{", b"\xff\xfe", b"\r", CUT * 40):
            with self.subTest(tail=tail[:8]):
                self.write(b"")
                old, = self.torn(tail)
                before = self.data()
                self.assertEqual(self.open().cards[old.card_id].status, talk_card.REJECTED)
                self.assertEqual(self.data(), before)  # opening writes nothing
                new = self.make(self.open(), start=100)
                self.assertEqual({c.card_id: c.status for c in self.open().cards.values()},
                                 {old.card_id: talk_card.REJECTED, new.card_id: talk_card.PENDING})

    def test_only_a_tail_is_an_empty_log(self):
        self.write(CUT)
        self.assertEqual(self.open().cards, {})
        card = self.make(self.open())
        self.assertEqual(self.open().cards, {card.card_id: card})

    def test_neg_a_stop_at_any_step_reopens_nothing(self):
        for tail in (b"{", CUT * 60):  # shorter and longer than what takes its place
            for step in range(1, 12):
                with self.subTest(tail=len(tail), step=step):
                    self.write(b"")
                    old = self.torn(tail, cards=2)
                    if not self.stopped(step):
                        break
                    now = self.open()
                    self.assertNotIn(talk_card.PENDING,
                                     [now.cards[c.card_id].status for c in old])
                    for card in old:
                        self.closed(now, card)
                    self.make(self.open(), start=300)
                    for card in old:
                        self.closed(self.open(), card)
            self.assertGreater(step, 6)

    def test_neg_a_stop_at_a_line_end_reopens_nothing(self):
        for tail in (b"{", CUT * 60):
            for lines in (1, 2, 3):  # two closings and the new card: what landed looks whole
                with self.subTest(tail=len(tail), lines=lines):
                    self.write(b"")
                    old = self.torn(tail, cards=2)
                    self.assertTrue(self.stopped(1 + 2 * lines, lines))  # 1 and 2: the text and its sync, then each line end
                    self.assertEqual(self.data().count(b"\n"), 2 + lines)
                    now = self.open()
                    self.assertNotIn(talk_card.PENDING, [card.status for card in now.cards.values()])
                    for card in old:
                        self.closed(now, card)

    def test_second_power_cut_keeps_every_card(self):
        for tail in (b"{", CUT * 60):
            for step in range(1, 12):
                with self.subTest(tail=len(tail), step=step):
                    self.write(b"")
                    old = self.torn(tail, cards=2)
                    if not self.stopped(step, late=True):
                        break
                    now = self.open()  # a whole line that landed in part would refuse them all
                    self.assertLessEqual({card.card_id for card in old}, set(now.cards))
                    for card in old:
                        self.closed(now, card)
                    self.make(now, start=300)
            self.assertEqual(step, 11)  # the text, three line ends and the cut, each with its sync

    def stopped(self, step, lines=0, late=False):
        """create() dies at the given write, sync or cut of the file; False: it got through.

        A write lands two thirds, or that many whole lines; late: only its last third, as a disk may do it."""
        left, real = [step], cs._replace_tail

        def due():
            left[0] -= 1
            return left[0] == 0

        class Disk:
            def __init__(self, fh):
                self.fh = fh

            def write(self, data):
                if due():
                    if late:
                        self.fh.seek(len(data) * 2 // 3, 1)
                        self.fh.write(data[len(data) * 2 // 3:])
                        raise OSError("power")
                    whole = b"".join(data.splitlines(True)[:lines])
                    self.fh.write(whole or data[: len(data) * 2 // 3])
                    raise OSError("power")
                return self.fh.write(data)

            def truncate(self, size):
                if due():
                    raise OSError("power")
                return self.fh.truncate(size)

            def __getattr__(self, name):
                return getattr(self.fh, name)

        def sync(fd, real_sync=os.fsync):
            if due():
                raise OSError("power")
            real_sync(fd)

        with mock.patch.object(cs, "_replace_tail", lambda fh, *a: real(Disk(fh), *a)), \
                mock.patch.object(cs.os, "fsync", sync):
            out = self.open().create(TEXT, ACTION, CITED, 1000.0, 60.0, rng(200))
        if left[0] > 0:
            self.assertEqual(out.verdict, talk_card.CREATED)
            return False
        self.assertEqual((out.verdict, out.reason), (talk_card.REFUSED, "write_failed"))
        return True

    def test_the_cap_counts_the_byte_that_a_tail_needs(self):
        self.torn()
        before = self.data()
        with mock.patch.object(cs, "MAX_BYTES", 10 ** 6):
            self.make(self.open(), start=100)
            size = len(self.data())
        self.write(before)
        with mock.patch.object(cs, "MAX_BYTES", size):
            out = self.open().create(TEXT, ACTION, CITED, 1000.0, 60.0, rng(100))
        self.assertEqual((out.verdict, out.reason), (talk_card.REFUSED, "store_full"))
        self.assertEqual(self.data(), before)
        with mock.patch.object(cs, "MAX_BYTES", size + 1):
            self.make(self.open(), start=100)
        self.assertEqual(len(self.data()), size)


if __name__ == "__main__":
    unittest.main()
