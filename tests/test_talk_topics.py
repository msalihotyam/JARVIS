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


class _Held:
    """The file opened by "another program" with share mode 0 (Windows)."""

    def __init__(self, path):
        self.path = path

    def __enter__(self):
        import ctypes
        self.api = ctypes.WinDLL("kernel32", use_last_error=True)
        self.api.CreateFileW.restype = ctypes.c_void_p
        self.handle = ctypes.c_void_p(self.api.CreateFileW(self.path, 0x80000000, 0, None, 3, 0, None))
        assert self.handle.value != ctypes.c_void_p(-1).value, ctypes.get_last_error()

    def __exit__(self, *_):
        self.api.CloseHandle(self.handle)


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

    def test_the_cap_of_topics_has_its_own_word(self):
        store = self.healthy()
        with mock.patch.object(tt, "MAX_TOPICS", 3):
            store.open("a")
            store.open("b")
            before = self.raw()
            self.refused(store.open("c"), "topics_full")
            self.refused(store.apply(chat("c"), ()), "topics_full")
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

    def test_a_title_with_or_without_end_marks_is_one_topic(self):  # FUVOICE1
        store = self.healthy()
        store.open("İstanbul gezisi.")
        store.open("Genel")
        self.assertEqual(store.open("istanbul gezisi"), Focus(None, "İstanbul gezisi."))
        self.assertEqual(store.open("İSTANBUL GEZİSİ ?!"), Focus(None, "İstanbul gezisi."))
        self.assertEqual(store.topics, ("Genel", "İstanbul gezisi."))

    def test_a_listed_title_opens_itself_before_one_that_differs_in_marks(self):  # FUVOICE1
        doc = {"version": 1, "topics": ["Genel", "A", "A."], "current": 0, "bound": {}}
        self.put(json.dumps(doc).encode())
        store = self.healthy()
        self.assertEqual(store.open("a."), Focus(None, "A."))
        self.assertEqual(store.open("a"), Focus(None, "A"))

    def test_alike_topics_are_never_guessed(self):  # PK5JOBS1
        doc = {"version": 1, "topics": ["Genel", "A", "A."], "current": 0, "bound": {}}
        self.put(json.dumps(doc).encode())
        store, before = self.healthy(), self.raw()
        self.refused(store.open("a!"), "topic_unclear")
        self.assertEqual(store.apply(chat("a!"), ()), Decision(Action.ASK, Focus(None, "Genel"), question="Which topic?"))
        self.assertEqual(store.apply(chat("a!", candidates=("p",)), ("p",)).focus, Focus(None, "Genel"))
        self.assertEqual((self.raw(), store.focus, store.topics), (before, Focus(None, "Genel"), ("Genel", "A", "A.")))
        self.assertEqual(store.apply(chat("a."), ()).focus, Focus(None, "A."))  # its own name is no guess

    def test_titles_of_marks_only_stay_apart(self):  # FUVOICE1
        store = self.healthy()
        store.open("...")
        self.assertEqual(store.open("?!"), Focus(None, "?!"))
        self.assertEqual(store.topics, ("Genel", "...", "?!"))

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

    def test_reader_lists_every_topic_with_the_current_one_first(self):  # TOPICWIRE1
        store = self.healthy()
        for title in ("ev", "araba", "ev"):
            store.open(title)
        got = [(t["title"], t["current"]) for t in loader(store)()["topics"]]
        self.assertEqual(got, [("ev", True)] + [(t, False) for t in store.topics if t != "ev"])
        self.assertEqual({t for t, _current in got}, {"Genel", "ev", "araba"})

    def test_reader_takes_no_list_it_cannot_trust(self):  # TOPICWIRE1
        for topics in (["b"], "b", None, tt.Refused("corrupt_file")):
            state = types.SimpleNamespace(focus=Focus(None, "a"), topics=topics)
            self.assertEqual([t["title"] for t in loader(state)()["topics"]], ["a"])
        for topic in (None, "", " ", 7):
            state = types.SimpleNamespace(focus=Focus(None, topic), topics=("b",))
            self.assertEqual(loader(state)()["topics"], [])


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

    def test_turn_topics_answers_like_topic_of_from_one_read(self):  # LONGFAST1
        store = self.healthy()
        store.bind("in:pc:1")
        store.open("a")
        store.bind("in:pc:2")
        store = self.fresh()
        keys = ("in:pc:1", "in:pc:2", "in:pc:3", "", None, 5, ["x"], "x" * 5000)
        want = [store.topic_of(key) for key in keys]
        self.assertEqual(want, ["Genel", "a", None, None, None, None, None, None])
        with mock.patch.object(store, "_now", wraps=store._now) as reads:
            read = store.turn_topics()
            store.bind("in:pc:3")  # after the read: this pass does not see it
            before = reads.call_count
            self.assertEqual([read(key) for key in keys], want)
            self.assertEqual(reads.call_count, before)
        self.assertEqual(store.turn_topics()("in:pc:3"), "a")

    def test_turn_topics_of_an_unreadable_file_knows_no_turn(self):  # LONGFAST1
        store = self.healthy()
        store.bind("in:pc:1")
        with mock.patch.object(store, "_now", return_value=tt.Refused("unreadable")) as reads:
            read = store.turn_topics()
            self.assertEqual([read("in:pc:1"), read("in:pc:2")], [None, None])
            self.assertEqual(reads.call_count, 1)

    def test_the_snapshot_after_room_was_made_knows_the_newest_turns(self):  # LONGFAST1 over LONGCAPS1
        store = self.healthy()
        store.open("a")
        names = ["in:pc:%d" % i for i in range(9)]
        with mock.patch.object(tt, "MAX_BOUND", 8):
            for name in names[:8]:
                store.bind(name)
            store.open("b")
            before = store.turn_topics()
            self.assertEqual(store.bind(names[8]), "b")  # full: the oldest quarter goes
            self.assertEqual([before(n) for n in names], ["a"] * 8 + [None])  # one read, taken before
            for each_store in (store, self.fresh()):
                read = each_store.turn_topics()
                self.assertEqual([read(n) for n in names], [None] * 2 + ["a"] * 6 + ["b"])

    def test_the_newest_bindings_stay_when_it_is_full(self):
        store = self.healthy()
        store.open("a")
        names = ["in:pc:%d" % i for i in range(12)]
        with mock.patch.object(tt, "MAX_BOUND", 8):
            for name in names[:8]:
                self.assertEqual(store.bind(name), "a")
            store.open("b")
            before = self.raw()
            self.assertEqual(store.bind("in:pc:0"), "a")  # the oldest one: known, so it neither moves nor makes room
            self.assertEqual(self.raw(), before)
            self.assertEqual(store.bind("in:pc:8"), "b")
            for each_store in (store, self.fresh()):  # the oldest quarter went, the order lives through a reload
                self.assertEqual([each_store.topic_of(n) for n in names[:9]], [None] * 2 + ["a"] * 6 + ["b"])
                self.assertFalse(each_store.same_topic("in:pc:0"))
            store = self.fresh()
            for name in names[9:]:
                self.assertEqual(store.bind(name), "b")
            self.assertEqual([store.topic_of(n) for n in names], [None] * 4 + ["a"] * 4 + ["b"] * 4)

    def test_neg_a_full_store_that_cannot_be_saved_keeps_every_binding(self):
        store = self.healthy()
        store.open("a")
        with mock.patch.object(tt, "MAX_BOUND", 4):
            for i in range(4):
                store.bind("in:pc:%d" % i)
            before = self.raw()
            with mock.patch.object(tt.os, "replace", side_effect=OSError(28, "full disk")):
                self.assertIsInstance(store.bind("in:pc:4"), tt.Refused)
            self.assertEqual(self.raw(), before)
            self.assertEqual([self.fresh().topic_of("in:pc:%d" % i) for i in range(5)], ["a"] * 4 + [None])

    def test_the_smallest_full_store_still_binds(self):
        store = self.healthy()
        with mock.patch.object(tt, "MAX_BOUND", 1):
            self.assertEqual([store.bind("in:pc:0"), store.bind("in:pc:1")], ["Genel", "Genel"])
            self.assertEqual([self.fresh().topic_of("in:pc:%d" % i) for i in range(2)], [None, "Genel"])

    def test_prune_makes_room_and_a_pruned_turn_binds_again(self):
        store = self.healthy()
        store.open("a")
        with mock.patch.object(tt, "MAX_BOUND", 3):
            for i in range(3):
                store.bind("in:pc:%d" % i)
            store.open("b")
            self.assertEqual(store.prune(["in:pc:0", "reply:1", "in:pc:never"]), 1)
            self.assertIsNone(store.topic_of("in:pc:0"))
            self.assertEqual(store.bind("in:pc:0"), "b")
            for store in (store, self.fresh()):
                self.assertEqual([store.topic_of("in:pc:%d" % i) for i in range(3)], ["b", "a", "a"])
            self.assertEqual([store.prune(kind("in:pc:%d" % i for i in range(3))) for kind in (tuple, set)], [3, 0])

    def test_a_turn_bound_between_the_read_and_the_prune_keeps_its_topic(self):
        """TOPICWIRE1: the list names what is gone, so a turn that came after it was read is not in it."""
        store = self.healthy()
        store.bind("in:pc:old")
        store.bind("in:pc:kept")
        log = {"in:pc:kept"}
        gone = [entry for entry in ("in:pc:old", "in:pc:kept") if entry not in log]
        store.open("a")
        self.assertEqual(store.bind("in:pc:new"), "a")
        self.assertEqual(store.prune(gone), 1)
        for store in (store, self.fresh()):
            self.assertEqual([store.topic_of("in:pc:" + name) for name in ("old", "kept", "new")],
                             [None, "Genel", "a"])

    def test_prune_with_a_bad_list_removes_nothing(self):
        store = self.healthy()
        store.bind("in:pc:1")
        for bad in (None, 7, "in:pc:1", {"in:pc:1": 0}, iter(["in:pc:1"]), ["1"], [None], [["in:pc:1"]],
                    ["in:pc:1", "in:pc:"], [type("S", (str,), {})("in:pc:1")]):
            with self.subTest(repr(bad)):
                self.refused(store.prune(bad), "bad_entries")
        hostile = type("H", (), {"__hash__": lambda self: 1 // 0})()
        self.refused(store.prune([hostile]), "bad_entries")
        meta = type("M", (type,), {"__eq__": lambda cls, other: 1 // 0, "__hash__": type.__hash__})
        self.refused(store.prune(meta("L", (list,), {})(["in:pc:1"])), "bad_entries")
        self.assertIsNone(store.topic_of(None))
        self.assertIsNone(store.topic_of(["in:pc:1"]))
        self.assertEqual(store.topic_of("in:pc:1"), "Genel")


    def test_caller_owned_lists_may_change_during_the_call(self):
        """TOPICNEW1FIX2 F2: the store looks at its own copy only."""
        store = self.healthy()
        store.bind("in:pc:1")
        store.bind("in:pc:2")
        entries = {"in:pc:1"}

        def grow(entry):
            entries.update(("in:pc:2", "in:pc:%d" % (len(entries) + 9)))
            return True
        with mock.patch.object(tt, "KEY_RE", types.SimpleNamespace(fullmatch=grow)):
            self.assertEqual(store.prune(entries), 1)
        self.assertEqual((store.topic_of("in:pc:1"), store.topic_of("in:pc:2")), (None, "Genel"))

        candidates, projects, real = ["p"], ["p"], tt._load

        def load(*args):
            candidates.append("q")
            projects.clear()
            return real(*args)
        with mock.patch.object(tt, "_load", load):
            self.assertEqual(store.apply(chat("a", candidates=candidates), projects).focus, Focus("p", "a"))

    def test_apply_runs_nothing_of_the_caller_under_the_locks(self):
        """TOPICNEW1FIX2: a caller's object that calls the store back would hang every thread for good."""
        store, calls = self.healthy(), []
        store.open("a")

        class Late(Proposal):
            def __getattribute__(self, name):
                calls.append((name, store._io.locked()))
                return super().__getattribute__(name)
        self.assertEqual(store.apply(Late(Intent.CHAT, "b", ("p",)), ("p",)).focus, Focus("p", "b"))
        self.assertEqual(sorted(calls), [(name, False) for name in ("candidates", "explicit", "intent", "topic")])

        ran = []
        nosy = type("N", (), {"__eq__": lambda self, other: ran.append(1), "__hash__": None,
                              "__class__": property(lambda self: ran.append(1) or Intent)})()
        for bad, projects in ((chat("c", candidates=(nosy,)), ("p",)), (chat("c", candidates=("p",)), (nosy,)),
                              (chat("c", candidates=(["p"],)), (["p"],)), (Proposal(nosy, "c"), ())):
            self.refused(store.apply(bad, projects), "bad_proposal")
        self.assertEqual((ran, store.focus), ([], Focus("p", "b")))

    def test_apply_without_projects(self):
        store = self.healthy()
        plain = FocusState(Focus(None, "Genel"))
        self.assertEqual(store.apply(chat("a"), None).focus, plain.apply(chat("a"), None).focus)
        for candidates, projects in ((("p",), None), (iter("p"), ("p",)), (("p",), iter("p")),
                                     ("p", ("p",)), (("p",), "p")):
            self.refused(store.apply(chat("b", candidates=candidates), projects), "bad_proposal")
        self.assertEqual(store.focus.topic, "a")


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
        self.assertEqual(one.prune(["in:pc:1"]), 1)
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
        self.assertEqual((errors, len(again.topics), len(json.loads(self.raw())["bound"])), ([], 17, 16))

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
            self.refused(store.topics, reason)
            self.assertIs(self.raw() == data, True)
        self.put(good)
        self.assertEqual((store.topics, store.open("b").topic), (("Genel", "a"), "b"))
        os.unlink(self.path)  # gone is not bad: an empty store, and no old picture is written back
        self.assertEqual((store.topics, store.open("c").topic), (("Genel",), "c"))
        self.assertEqual(self.fresh().topics, ("Genel", "c"))

    def test_reads_see_a_change_made_elsewhere(self):
        """TOPICNEW1FIX2: no change of its own is needed first, also when only the time of the file differs."""
        one, two = self.healthy(), self.fresh()
        one.open("a")
        one.bind("in:pc:1")
        self.assertEqual((two.topics, two.topic_of("in:pc:1"), two.same_topic("in:pc:1")), (("Genel", "a"), "a", True))
        one.open("Genel")
        self.assertEqual((two.focus.topic, two.same_topic("in:pc:1")), ("Genel", False))
        data = self.raw().replace(b'"a"', b'"b"')
        self.put(data)
        os.utime(self.path, ns=(1, 1))
        self.assertEqual((two.topics, two.topic_of("in:pc:1")), (("Genel", "b"), "b"))

    def test_own_change_is_seen_when_size_and_time_say_nothing(self):
        store = self.healthy()
        with mock.patch.object(tt, "_look", return_value=(1, 1, 1)):
            self.refused(store.topics, "unreadable")  # no file behind the answer: not an empty store
        store.open("a")
        with mock.patch.object(tt, "_look", return_value=(1, 1, 1)):
            self.assertEqual(store.topics, ("Genel", "a"))
            self.assertEqual((store.open("b").topic, store.topics), ("b", ("Genel", "a", "b")))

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
                self.refused(store.open("a"), "unreadable")
                self.refused(store.bind("in:pc:1"), "unreadable")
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
        """Every change and every read is refused or unknown, and the file stays as it is."""
        before = self.raw()
        store = self.store()
        self.assertEqual(store.problem, reason)
        for got in (store.topics, store.focus, store.open("yeni"), store.bind("in:pc:1"), store.prune([]),
                    store.apply(chat("ev"), ())):
            self.refused(got, reason)
        self.assertEqual((store.topic_of("in:pc:1"), store.same_topic("in:pc:1")), (None, False))
        self.assertEqual((self.raw() == before, os.listdir(self.dir)), (True, ["topics.json", "topics.json.lock"]))

    def test_corrupt_file_is_refused_and_not_overwritten(self):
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
            self.assertEqual(self.store().problem, "corrupt_file")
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

    def held_then_free(self, held):
        """TOPICNEW1FIX2 F1: refused while the file is held, and the same object works and saves once it is free."""
        self.no_wait()
        self.put(json.dumps(self.GOOD).encode())
        tt._STORES.clear()
        with held():
            store = self.store()
            self.unread(store)
            self.assertIs(self.store(), store)
        self.assertEqual((self.raw(), self.store() is store), (json.dumps(self.GOOD).encode(), True))
        self.assertEqual((store.problem, store.topics, store.topic_of("in:pc:1")), (None, ("Genel", "a"), "a"))
        self.assertEqual((store.bind("in:pc:2"), store.open("z").topic), ("a", "z"))
        self.assertEqual(store.topics, ("Genel", "a", "z"))
        os.utime(self.path, ns=(1, 1))
        with held():
            self.unread(store)  # the picture it knows may be old now, so it is not shown
        again = self.fresh()
        self.assertEqual((again.topics, again.focus.topic, again.topic_of("in:pc:2")), (("Genel", "a", "z"), "z", "a"))

    def unread(self, store):
        self.assertEqual(store.problem, "unreadable")
        for got in (store.topics, store.focus, store.open("no"), store.bind("in:pc:9"), store.prune([]),
                    store.apply(chat("no"), ())):
            self.refused(got, "unreadable")
        self.assertEqual((store.topic_of("in:pc:1"), store.same_topic("in:pc:1")), (None, False))

    def test_file_that_cannot_be_read_is_refused_only_while_it_cannot(self):
        for where, name in ((tt, "open"), (tt.os, "lstat")):
            with self.subTest(name):
                self.held_then_free(lambda: mock.patch.object(where, name, side_effect=PermissionError, create=True))

    def test_file_another_program_holds_is_refused_only_while_it_does(self):
        """The real thing on Windows: a handle that shares nothing."""
        if os.name == "nt":
            self.held_then_free(lambda: _Held(self.path))

    def test_file_gone_between_look_and_read_is_not_an_empty_store(self):
        self.put(json.dumps(self.GOOD).encode())
        store = self.store()
        with mock.patch.object(tt, "open", side_effect=FileNotFoundError, create=True):
            self.unread(store)
        self.assertEqual(self.raw(), json.dumps(self.GOOD).encode())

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
            self.refused(store.open("b"), "unreadable")
            self.refused(store.bind("in:pc:1"), "unreadable")
            self.refused(store.apply(chat("b", candidates=("p",)), ("p",)), "unreadable")
        self.assertEqual((store.topics, store.focus), (("Genel", "a"), Focus(None, "a")))
        self.assertIsNone(store.topic_of("in:pc:1"))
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
        self.refused(store.open("a"), "unreadable")


class RaceTests(_Case):
    def test_every_change_is_saved_under_the_lock(self):
        store, held, real = self.healthy(), [], tt._save

        def save(path, doc):
            held.append(store._lock.locked() and tt._lock_writer(path) is None)  # thread lock and file lock
            return real(path, doc)

        with mock.patch.object(tt, "_save", save):
            store.open("a")
            store.apply(chat("b"), ())
            store.bind("in:pc:1")
            store.prune(["in:pc:1"])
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
                    store.same_topic(entry), store.focus, store.topics  # readers in between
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

    def test_reader_in_another_setup_never_sees_an_old_or_half_picture(self):
        """TOPICNEW1FIX2: the phone process reads while the PC process writes: a refusal or a list that only grows."""
        writer, reader = self.healthy(), self.fresh()
        titles, done, errors = ("Genel", *("t%d" % i for i in range(20))), threading.Event(), []

        def read():
            try:
                last = 1
                while not done.is_set():
                    got = reader.topics
                    if type(got) is tt.Refused:
                        self.assertEqual(got.reason, "unreadable")
                        continue
                    self.assertEqual(got, titles[:len(got)])
                    self.assertGreaterEqual(len(got), last)
                    last = len(got)
            except BaseException as err:
                errors.append(err)

        threads = [threading.Thread(target=read) for _ in range(2)]
        for thread in threads:
            thread.start()
        try:
            for title in titles[1:]:
                got = writer.open(title)
                while got in (tt.Refused("busy"), tt.Refused("unreadable")):  # a reader has the file open
                    got = writer.open(title)
                self.assertEqual(got, Focus(None, title))
        finally:
            done.set()
            for thread in threads:
                thread.join()
        self.assertEqual((errors, reader.topics), ([], titles))


if __name__ == "__main__":
    unittest.main()
