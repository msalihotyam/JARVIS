"""TOPICNEW1: the topic store. Every file lives in a TemporaryDirectory; no clock, no sleep."""

import json
import os
import stat
import tempfile
import threading
import types
import unittest
from unittest import mock

from jarvis import talk_remaining
from jarvis import talk_topics as tt
from jarvis.talk_focus import Action, Decision, Focus, FocusState, Intent, Proposal
from jarvis.talk_topics_src import loader


def chat(topic, **more):
    return Proposal(Intent.CHAT, topic, **more)


class _Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.path = os.path.join(tmp.name, "topics.json")

    def store(self):
        store = tt.open_store(self.path)
        self.assertIsNot(type(store), tt.Refused)
        return store

    def healthy(self):
        store = self.store()
        self.assertIsNone(store.problem)
        return store

    def fresh(self):
        """A store that read the file again, as one in another process would: never the object already held."""
        getattr(tt, "_STORES", {}).clear()
        return self.healthy()

    def refused(self, got, reason):
        self.assertEqual(got, tt.Refused(reason))

    def no_wait(self):
        """Patches the sleep between two tries at a file another program holds: the list of the waits."""
        naps = []
        patch = mock.patch.object(talk_remaining, "time", types.SimpleNamespace(sleep=naps.append))
        patch.start()
        self.addCleanup(patch.stop)
        return naps

    def raw(self):
        with open(self.path, "rb") as fh:
            return fh.read()

    def put(self, data):
        with open(self.path, "wb") as fh:
            fh.write(data)


class RefusalTests(_Case):
    def test_empty_or_overlong_title_refused(self):
        store = self.healthy()
        for title in ("", "   ", "\u200d\u200b"):
            self.refused(store.open(title), "title_empty")
        self.refused(store.open("a" * (tt.TITLE_MAX + 1)), "title_too_long")
        for title in (None, 7, b"x", ["x"], type("S", (str,), {})("x")):
            self.refused(store.open(title), "title_not_str")
        self.assertEqual((store.topics, os.listdir(self.dir)), (("Genel",), ["topics.json.lock"]))
        self.assertEqual(store.open("a" * tt.TITLE_MAX).topic, "a" * tt.TITLE_MAX)

    def test_overlong_title_refused_before_it_is_read(self):
        with mock.patch.object(tt.unicodedata, "category", side_effect=AssertionError("read")):
            self.refused(self.healthy().open("a" * (tt.TITLE_MAX + 1)), "title_too_long")

    def test_title_that_grows_past_the_cap_refused(self):
        self.refused(self.healthy().open("\u0958" * tt.TITLE_MAX), "title_too_long")  # NFC doubles it

    def test_control_characters_refused(self):
        store = self.healthy()
        for ch in ("\n", "\t", "\x00", "\x7f", "\x85", "\u2028", "\u2029", "\ud800"):
            with self.subTest(ascii(ch)):
                self.refused(store.open("a" + ch + "b"), "title_control_character")
        self.assertEqual(store.topics, ("Genel",))

    def test_topic_cap_refused(self):
        store = self.healthy()
        with mock.patch.object(tt, "MAX_TOPICS", 3):
            store.open("a")
            store.open("b")
            before = self.raw()
            self.refused(store.open("c"), "too_many_topics")
            self.refused(store.apply(chat("c"), ()), "too_many_topics")
            self.assertEqual((store.topics, store.focus.topic, self.raw()), (("Genel", "a", "b"), "b", before))
            self.assertEqual(store.open("a").topic, "a")  # an existing one still opens

    def test_path_is_required(self):
        with self.assertRaises(TypeError):
            tt.open_store()

        class Hostile:
            def __fspath__(self):
                raise ValueError("no")

        for path in (None, "", 7, b"x", "a\x00b", Hostile()):
            with self.subTest(repr(path)):
                self.refused(tt.open_store(path), "bad_path")

    def test_bad_entry_refused(self):
        store = self.healthy()
        for entry in (None, 7, "", "x", "in:pc:", "in:pc:a b", "in:pc:a\n", "in:pc:" + "a" * 129, "reply:a",
                      ["in:pc:a"], type("S", (str,), {})("in:pc:a")):
            with self.subTest(repr(entry)):
                self.refused(store.bind(entry), "bad_entry")
                self.assertIs(store.same_topic(entry), False)
        self.assertEqual(os.listdir(self.dir), [])

    def test_bad_proposal_refused(self):
        store = self.healthy()
        store.open("a")
        for proposal in (None, "a", Proposal("chat", "b"), object()):
            self.refused(store.apply(proposal, ()), "bad_proposal")
        self.refused(store.apply(chat("b", candidates=("p",)), None), "bad_proposal")
        self.refused(store.apply(chat(""), ()), "title_empty")
        self.assertEqual((store.topics, store.focus), (("Genel", "a"), Focus(None, "a")))


class TopicTests(_Case):
    def test_fresh_title_becomes_current(self):
        store = self.healthy()
        self.assertEqual(store.focus, Focus(None, "Genel"))
        self.assertEqual(store.open("  Tatil\u00a0 plan\u0131 "), Focus(None, "Tatil plan\u0131"))
        self.assertEqual(store.open("ev"), Focus(None, "ev"))
        self.assertEqual(store.topics, ("Genel", "Tatil plan\u0131", "ev"))
        again = self.fresh()
        self.assertEqual((again.topics, again.focus), (store.topics, store.focus))

    def test_duplicate_title_opens_existing(self):
        store = self.healthy()
        store.open("I\u015f\u0131k")
        store.open("ev")
        self.assertEqual(store.open("\u0131\u015fIK").topic, "I\u015f\u0131k")
        self.assertEqual(store.open("GENEL").topic, "Genel")
        self.assertEqual(store.topics, ("Genel", "I\u015f\u0131k", "ev"))

    def test_apply_matches_focus_state(self):
        store, plain = self.healthy(), FocusState(Focus(None, "Genel"))
        steps = [chat("a"), chat("b", candidates=("p",)), chat("c", candidates=()),
                 Proposal(Intent.WRITE, "d", candidates=("q",)), Proposal(Intent.START_PROJECT, "e", ("q",)),
                 chat("a")]
        actions = []
        for step in steps:
            want, got = plain.apply(step, ("p", "q")), store.apply(step, ("p", "q"))
            self.assertIs(type(got), Decision)
            self.assertEqual((got, store.focus), (want, plain.focus))
            actions.append(got.action)
        self.assertEqual(actions.count(Action.ASK), 2)
        self.assertEqual(store.topics, ("Genel", "a", "b", "e"))  # an ASK adds nothing

    def test_only_true_is_explicit(self):
        store = self.healthy()
        for word in ("false", "true", 1, ["x"]):
            got = store.apply(Proposal(Intent.WRITE, "a", ("p",), word), ("p",))
            self.assertEqual((got.action, store.focus), (Action.ASK, Focus(None, "Genel")))
        got = store.apply(Proposal(Intent.WRITE, "a", ("p",), True), ("p",))
        self.assertEqual((got.action, store.focus), (Action.SWITCH, Focus("p", "a")))

    def test_reader_title_applies_back_to_the_same_topic(self):
        store = self.healthy()
        title = "\u011f" * tt.TITLE_MAX
        store.open(title)
        item = loader(store)()["topics"][0]
        store.open("ev")
        self.assertEqual(store.apply(chat(item["title"]), ()).focus.topic, title)
        self.assertEqual(len(store.topics), 3)


class BindTests(_Case):
    def test_bound_turn_stays_with_its_topic(self):
        store = self.healthy()
        store.open("a")
        self.assertEqual(store.bind("in:pc:1"), "a")
        self.assertIs(store.same_topic("in:pc:1"), True)
        store.open("b")
        before = self.raw()
        self.assertEqual(store.bind("in:pc:1"), "a")  # sent again after a switch: does not move
        self.assertEqual(self.raw(), before)
        self.assertIs(store.same_topic("in:pc:1"), False)
        again = self.fresh()
        again.open("a")
        self.assertIs(again.same_topic("in:pc:1"), True)


class UnknownTurnTests(_Case):
    """TOPICNEW1FIX F1: "no binding" and "belongs to Genel" are two answers, and no binding goes in silence."""

    def test_unbound_turn_is_unknown_in_every_topic(self):
        store = self.healthy()
        for title in ("Genel", "a"):
            store.open(title)
            self.assertIs(store.same_topic("in:pc:old"), False)
            self.assertIsNone(store.topic_of("in:pc:old"))

    def test_turn_bound_to_genel_is_genels(self):
        self.assertEqual(self.healthy().bind("in:pc:1"), "Genel")
        store = self.fresh()
        self.assertEqual((store.same_topic("in:pc:1"), store.topic_of("in:pc:1")), (True, "Genel"))
        store.open("a")
        self.assertEqual((store.same_topic("in:pc:1"), store.topic_of("in:pc:1")), (False, "Genel"))

    def test_full_store_refuses_and_keeps_every_binding(self):
        store = self.healthy()
        store.open("a")
        with mock.patch.object(tt, "MAX_BOUND", 3):
            for i in range(3):
                self.assertEqual(store.bind("in:pc:%d" % i), "a")
            before = self.raw()
            self.refused(store.bind("in:pc:3"), "full")
            self.assertEqual(self.raw(), before)
            store.open("b")
            self.assertEqual(store.bind("in:pc:0"), "a")  # the oldest one: known, so it neither moves nor is refused
            for store in (store, self.fresh()):
                self.assertEqual([store.topic_of("in:pc:%d" % i) for i in range(4)], ["a", "a", "a", None])

    def test_prune_makes_room_and_a_pruned_turn_binds_again(self):
        store = self.healthy()
        store.open("a")
        with mock.patch.object(tt, "MAX_BOUND", 3):
            for i in range(3):
                store.bind("in:pc:%d" % i)
            store.open("b")
            self.assertEqual(store.prune(["in:pc:1", "reply:1", "in:pc:2", "in:pc:never"]), 1)
            self.assertIsNone(store.topic_of("in:pc:0"))
            self.assertEqual(store.bind("in:pc:0"), "b")
            for store in (store, self.fresh()):
                self.assertEqual([store.topic_of("in:pc:%d" % i) for i in range(3)], ["b", "a", "a"])
            self.assertEqual([store.prune(kind()) for kind in (tuple, set)], [3, 0])

    def test_prune_with_a_bad_list_removes_nothing(self):
        store = self.healthy()
        store.bind("in:pc:1")
        for bad in (None, 7, "in:pc:1", {"in:pc:1": 0}, iter(["in:pc:1"]), ["1"], [None], [["in:pc:1"]],
                    ["in:pc:1", "in:pc:"], [type("S", (str,), {})("in:pc:1")]):
            with self.subTest(repr(bad)):
                self.refused(store.prune(bad), "bad_entries")
        self.assertIsNone(store.topic_of(None))
        self.assertIsNone(store.topic_of(["in:pc:1"]))
        self.assertEqual(store.topic_of("in:pc:1"), "Genel")


class SharedFileTests(_Case):
    """TOPICNEW1FIX F2, F3, F5, F6: one object per file, one writer across objects, any path without a raise."""

    def test_one_object_per_file(self):
        store = self.healthy()
        store.open("a")
        other = os.path.join(self.dir, ".", "x", "..", "topics.json")
        self.assertIs(tt.open_store(other), store)
        if os.name == "nt":
            self.assertIs(tt.open_store(self.path.upper()), store)
        self.assertIsNot(tt.open_store(os.path.join(self.dir, "other.json")), store)

    def test_two_objects_on_one_file_keep_each_others_changes(self):
        one, two = self.healthy(), self.fresh()
        self.assertIsNot(one, two)
        one.apply(chat("A", candidates=("p",)), ("p",))
        self.assertEqual(two.open("B"), Focus(None, "B"))
        self.assertEqual(two.bind("in:pc:1"), "B")
        self.assertEqual(one.bind("in:pc:1"), "B")
        self.assertEqual(one.focus, Focus("p", "B"))  # topic of the file, project of this object
        self.assertEqual(one.topics, ("Genel", "A", "B"))
        self.assertEqual(one.prune([]), 1)
        self.assertEqual(two.bind("in:pc:1"), "B")
        self.assertEqual(self.fresh().topics, ("Genel", "A", "B"))

    def test_two_objects_race_without_loss(self):
        """PC process and phone process: each its own object, every change survives in the file."""
        stores, start, errors = [self.healthy(), self.fresh()], threading.Barrier(2), []

        def work(n):
            try:
                start.wait()
                for i in range(8):
                    for call, arg in ((stores[n].open, "t%d-%d" % (n, i)), (stores[n].bind, "in:pc:%d-%d" % (n, i))):
                        got = call(arg)
                        while got == tt.Refused("busy"):  # a loaded machine may outwait the bounded wait
                            got = call(arg)
                        if type(got) is tt.Refused:
                            errors.append(got)
            except Exception as err:
                errors.append(err)

        threads = [threading.Thread(target=work, args=(n,)) for n in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        again = self.fresh()
        self.assertEqual((errors, len(again.topics), len(again._state.bound)), ([], 17, 16))

    def test_held_file_is_busy_after_a_bounded_wait(self):
        store, naps = self.healthy(), []
        store.open("a")
        held = tt._lock_writer(self.path)
        try:
            with mock.patch.object(tt, "time", types.SimpleNamespace(sleep=naps.append)):
                self.refused(store.open("b"), "busy")
                self.assertEqual(self.fresh().topics, ("Genel", "a"))  # looking needs no lock in the end
        finally:
            tt._unlock_writer(held)
        self.assertTrue(0 < sum(naps) < 10)
        self.assertEqual((store.topics, store.open("b").topic), (("Genel", "a"), "b"))

    def test_file_that_went_bad_is_not_overwritten(self):
        store = self.healthy()
        store.open("a")
        good = self.raw()
        for data, reason in ((b"{", "corrupt_file"), (b" " * (tt.MAX_BYTES + 1), "too_large")):
            self.put(data)
            self.refused(store.open("b"), reason)
            self.refused(store.bind("in:pc:1"), reason)
            self.refused(store.prune([]), reason)
            self.assertEqual((self.raw() == data, store.topics), (True, ("Genel", "a")))
        self.put(good)
        self.assertEqual(store.open("b").topic, "b")
        os.unlink(self.path)  # gone is not bad: what this object knows is written again
        self.assertEqual((store.open("c").topic, self.fresh().topics), ("c", ("Genel", "a", "b", "c")))

    def test_relative_path_stays_in_its_first_folder(self):
        self.addCleanup(os.chdir, os.getcwd())
        first, second = os.path.join(self.dir, "1"), os.path.join(self.dir, "2")
        os.mkdir(first), os.mkdir(second)
        os.chdir(first)
        store = tt.open_store("topics.json")
        store.open("a")
        os.chdir(second)
        with open("topics.json", "wb") as fh:
            fh.write(b"mine")
        self.assertEqual(store.open("b").topic, "b")
        with open("topics.json", "rb") as fh:
            self.assertEqual(fh.read(), b"mine")
        with open(os.path.join(first, "topics.json"), "rb") as fh:
            self.assertEqual(json.loads(fh.read())["topics"], ["Genel", "a", "b"])

    def test_long_path_never_raises(self):
        self.refused(tt.open_store("a" * 40000), "bad_path")
        self.refused(tt.open_store(os.path.join(self.dir, "a\\" * 20000)), "bad_path")
        for size in (300, *range(32700, 32772, 3)):  # the name fits, name.lock or name.<hex>.part may not
            path = os.path.join(self.dir, "")
            path += ("a" * 200 + os.sep) * ((size - len(path) - 1) // 201)  # few folders: realpath walks each
            path += "t" * (size - len(path))
            store = tt.open_store(path)
            if type(store) is not tt.Refused:
                self.refused(store.open("a"), "write_failed")
                self.refused(store.bind("in:pc:1"), "write_failed")
                self.assertFalse(tt._save(path, {}))

    def test_second_spelling_or_stream_of_a_file_refused(self):
        for path in ("\\\\?\\" + self.path, "//?/" + self.path, self.path + ":x"):
            with self.subTest(path):
                self.refused(tt.open_store(path), "bad_path")
        self.assertEqual(os.listdir(self.dir), [])

    def test_open_store_is_the_only_way_in(self):
        public = [n for n, v in vars(tt).items() if isinstance(v, type) and v.__module__ == tt.__name__ and n[0] != "_"]
        self.assertEqual(public, ["Refused"])


class FileTests(_Case):
    GOOD = {"version": 1, "topics": ["Genel", "a"], "current": 1, "bound": {"in:pc:1": 1}}

    def unused(self, reason):
        """The store starts empty, works in memory and never writes the file."""
        before = self.raw()
        store = self.store()
        self.assertEqual((store.problem, store.topics, store.focus), (reason, ("Genel",), Focus(None, "Genel")))
        self.assertEqual(store.open("yeni").topic, "yeni")
        self.assertEqual(store.bind("in:pc:9"), "yeni")
        self.assertIs(store.apply(chat("ev"), ()).action, Action.SWITCH)
        self.assertEqual((self.raw() == before, os.listdir(self.dir)), (True, ["topics.json", "topics.json.lock"]))

    def test_corrupt_file_starts_empty_and_is_not_overwritten(self):
        for data in (b"", b"{", b"\xff\xfe", b"[" * 100000, b"[]", b"null", '{"a":"\u011f"}'.encode()):
            with self.subTest(data[:9]):
                self.put(data)
                self.unused("corrupt_file")

    def test_raw_non_ascii_letter_is_corrupt(self):
        doc = {**self.GOOD, "topics": ["Genel", "\u011f"]}
        self.put(json.dumps(doc).encode())
        self.assertEqual(self.healthy().focus.topic, "\u011f")  # the same document as _save writes it
        self.put(json.dumps(doc, ensure_ascii=False).encode("utf-8"))
        self.unused("corrupt_file")

    def test_wrong_content_is_corrupt(self):
        self.put(json.dumps(self.GOOD).encode())
        self.assertEqual(self.healthy().focus.topic, "a")
        many = ["Genel"] + ["t%d" % i for i in range(tt.MAX_TOPICS)]
        for change in ({"version": 2}, {"version": True}, {"extra": 1}, {"topics": "Genel"}, {"topics": []},
                       {"topics": {"Genel": 0, "a": 1}}, {"topics": ["a", "Genel"]}, {"topics": ["Genel", " a"]},
                       {"topics": ["Genel", "a\n"]}, {"topics": ["Genel", 1]}, {"topics": ["Genel", "a", "A"]},
                       {"topics": many}, {"current": 2}, {"current": -1}, {"current": True}, {"current": "1"},
                       {"bound": []}, {"bound": {"x": 1}}, {"bound": {"in:pc:1": 2}}, {"bound": {"in:pc:1": True}},
                       {"bound": {"in:pc:%d" % i: 0 for i in range(tt.MAX_BOUND + 1)}}):
            with self.subTest(str(change)[:60]):
                self.put(json.dumps({**self.GOOD, **change}).encode())
                self.unused("corrupt_file")
        self.put(json.dumps(self.GOOD).replace('"current": 1', '"current": 0, "current": 1').encode())
        self.unused("corrupt_file")

    def test_too_large_file_is_not_used(self):
        self.put(json.dumps(self.GOOD).encode())
        os.truncate(self.path, tt.MAX_BYTES + 1)
        self.unused("too_large")

    def test_read_is_bounded(self):
        self.put(json.dumps(self.GOOD).encode())
        opener = mock.mock_open(read_data=b"{")
        with mock.patch.object(tt, "open", opener, create=True):
            self.store()
        opener.return_value.read.assert_called_once_with(tt.MAX_BYTES + 1)

    def test_store_full_to_every_cap_loads_again(self):
        topics = ["Genel"] + [("%02d" % i).ljust(tt.TITLE_MAX, "\U00020000") for i in range(1, tt.MAX_TOPICS)]
        bound = {"in:pc:" + ("%d-" % i).ljust(128, "x"): tt.MAX_TOPICS - 1 for i in range(tt.MAX_BOUND)}
        self.assertTrue(tt._save(self.path, {"version": 1, "topics": topics, "current": 63, "bound": bound}))
        self.assertGreater(os.path.getsize(self.path), 2_300_000)
        store = self.healthy()
        self.assertEqual((store.topics, store.focus.topic), (tuple(topics), topics[63]))
        self.assertTrue(all(store.same_topic(e) for e in bound))

    def test_link_or_folder_is_not_opened(self):
        os.mkdir(self.path)
        self.assertEqual(self.store().problem, "not_plain_file")
        os.rmdir(self.path)
        self.put(json.dumps(self.GOOD).encode())
        fake = types.SimpleNamespace(st_mode=stat.S_IFREG, st_file_attributes=tt._REPARSE)
        with mock.patch.object(tt.os, "lstat", return_value=fake):
            self.assertEqual(self.store().problem, "not_plain_file")

    def test_unreadable_file_is_not_used(self):
        self.no_wait()
        self.put(json.dumps(self.GOOD).encode())
        before = self.raw()
        for where, name in ((tt, "open"), (tt.os, "lstat")):
            with self.subTest(name):
                getattr(tt, "_STORES", {}).clear()
                with mock.patch.object(where, name, side_effect=PermissionError, create=True):
                    store = self.store()
                self.assertEqual(store.problem, "unreadable")
                self.assertEqual((store.open("z").topic, self.raw()), ("z", before))

    def test_file_held_for_a_moment_is_read_and_written(self):
        """A scanner that has the file open makes one read or replace fail with PermissionError on Windows."""
        naps = self.no_wait()
        self.put(json.dumps(self.GOOD).encode())
        with mock.patch.object(tt, "open", side_effect=[PermissionError, open(self.path, "rb")], create=True):
            store = self.healthy()
        real, tries = os.replace, []

        def held_once(src, dst):
            tries.append(dst)
            if len(tries) == 1:
                raise PermissionError
            real(src, dst)
        with mock.patch.object(tt.os, "replace", held_once):
            self.assertEqual(store.open("z").topic, "z")
        self.assertEqual((len(naps), len(tries), self.fresh().focus.topic), (2, 2, "z"))

    def test_failed_write_changes_nothing(self):
        self.no_wait()
        store = self.healthy()
        store.open("a")
        before = self.raw()
        with mock.patch.object(tt.os, "replace", side_effect=PermissionError):
            self.refused(store.open("b"), "write_failed")
            self.refused(store.bind("in:pc:1"), "write_failed")
            self.refused(store.apply(chat("b"), ()), "write_failed")
        self.assertEqual((store.topics, store.focus.topic, store._state.bound), (("Genel", "a"), "a", {}))
        self.assertEqual((self.raw(), os.listdir(self.dir)), (before, ["topics.json", "topics.json.lock"]))
        self.assertEqual(store.open("b").topic, "b")

    def test_unchanged_topic_is_not_written_again(self):
        store = self.healthy()
        store.open("a")
        with mock.patch.object(tt, "_save", side_effect=AssertionError("written")):
            self.assertEqual(store.open("A").topic, "a")
            self.assertEqual(store.apply(chat("a", candidates=("p",)), ("p",)).focus, Focus("p", "a"))

    def test_missing_folder_is_a_failed_write(self):
        store = tt.open_store(os.path.join(self.dir, "none", "topics.json"))
        self.refused(store.open("a"), "write_failed")


class RaceTests(_Case):
    def test_every_change_is_saved_under_the_lock(self):
        store, held = self.healthy(), []

        def save(path, doc):
            held.append(store._lock.locked() and tt._lock_writer(path) is None)  # thread lock and file lock
            return True

        with mock.patch.object(tt, "_save", save):
            store.open("a")
            store.apply(chat("b"), ())
            store.bind("in:pc:1")
            store.prune([])
        self.assertEqual(held, [True, True, True, True])

    def test_two_setups_lose_no_change(self):
        """PC window and phone route share one store object: every topic and binding survives, in memory and on disk."""
        store, start, got, errors = self.healthy(), threading.Barrier(4), {}, []

        def work(n):
            try:
                start.wait()
                for i in range(6):
                    title, entry = "t%d-%d" % (n, i), "in:pc:%d-%d" % (n, i)
                    (store.open(title) if n % 2 else store.apply(chat(title), ()))
                    got[entry] = store.bind(entry)
                    store.same_topic(entry), store.focus, store.topics  # lock-free readers in between
            except Exception as err:
                errors.append(err)

        threads = [threading.Thread(target=work, args=(n,)) for n in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual((errors, len(got), len(store.topics)), ([], 24, 25))
        again = self.fresh()
        self.assertEqual((again.topics, again.focus), (store.topics, store.focus))
        for entry, title in got.items():
            again.open(title)
            self.assertIs(again.same_topic(entry), True)


if __name__ == "__main__":
    unittest.main()
