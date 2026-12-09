import json
import tempfile
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path
from types import MappingProxyType
from unittest import mock

from jarvis.face import pane_feed, pane_values, proposals, remaining
from tests.adversarial import HOSTILE_PATH_PARTS, each


EMPTY = {"board": {}, "remaining": None, "topics": {"group": "", "topics": []}}
DOC = {"v": 1, "title": "Remaining", "updated": 123, "rows": []}


def broken():
    raise OSError("private/source/path: private loader message")


class FeedTests(unittest.TestCase):
    def setUp(self):
        fixture_dir = Path(__file__).resolve().parent / "fixtures"
        scratch = tempfile.TemporaryDirectory(dir=fixture_dir)
        self.addCleanup(scratch.cleanup)
        self.base = Path(scratch.name)
        self.state = self.base / "talk" / "state"
        self.state.mkdir(parents=True)
        self.file = self.state / remaining.NAME
        self.now = 0

    def feed(self, board=dict, topics=dict, *, state=None, clock=None):
        return pane_feed.make(board, topics, self.state if state is None else state,
                              (lambda: self.now) if clock is None else clock)

    def assertSnapshot(self, feed, expected):
        snapshot = feed.snapshot()
        self.assertTrue(pane_values.is_canonical_board(snapshot["board"]))
        self.assertTrue(pane_values.is_canonical_remaining(snapshot["remaining"]))
        self.assertTrue(pane_values.is_canonical_topics(snapshot["topics"]))
        self.assertEqual(snapshot, expected)

    def test_factory_validates_arguments_and_refusal_is_frozen(self):
        valid = [dict, dict, self.state, lambda: self.now]
        for index in range(len(valid)):
            for bad in (None, [], 3, b"path"):
                with self.subTest(index=index, bad=bad):
                    arguments = valid.copy()
                    arguments[index] = bad
                    self.assertEqual(pane_feed.make(*arguments), pane_feed.Refused("argument"))
        self.assertEqual(pane_feed.make(*valid, proposals_load=3), pane_feed.Refused("argument"))  # F7: not callable
        refusal = pane_feed.make(None, *valid[1:])
        with self.assertRaises(FrozenInstanceError):
            refusal.reason = "other"
        self.assertIsInstance(self.feed(), pane_feed.Feed)
        self.assertIsInstance(self.feed(state=str(self.state)), pane_feed.Feed)

    def test_item_id_attaches_one_id_per_row_and_guards_fall_back_to_no_ids(self):
        # REMAININGADD1QR2FIX F2: the host half of option A
        rows = [{"part": "Yuz", "work": "kapi", "status": "", "tone": "normal"},
                {"part": "Beyin", "work": "tel", "status": "acik", "tone": "needs_you"}]
        doc = {**DOC, "rows": rows}
        self.file.write_text(json.dumps(doc), encoding="utf-8")
        ids = [proposals.item_id(row) for row in rows]
        feed = pane_feed.make(dict, dict, self.state, lambda: self.now, item_id=proposals.item_id)
        got = feed.snapshot()["remaining"]
        self.assertEqual({**doc, "ids": ids}, got)
        self.assertEqual(ids, list(pane_values.remaining_ids(got["ids"])))
        got["ids"].append("x")  # snapshots never share the ids list
        self.assertEqual(ids, feed.snapshot()["remaining"]["ids"])
        self.assertEqual(doc, self.feed().snapshot()["remaining"])  # no item_id: no ids (old construction)

        def raising(_row):
            raise ValueError("private")
        bad_ids = {"raising": raising, "upper": lambda row: proposals.item_id(row).upper(),
                   "short": lambda row: proposals.item_id(row)[:15], "not str": lambda _row: 7,
                   "one bad": lambda row: proposals.item_id(row) if row["part"] == "Yuz" else "x" * 16}
        for name, fn in bad_ids.items():
            with self.subTest(item_id=name):
                feed = pane_feed.make(dict, dict, self.state, lambda: self.now, item_id=fn)
                self.assertEqual(doc, feed.snapshot()["remaining"])  # rows still shown, no ids, never raises
        self.file.write_text(json.dumps(DOC), encoding="utf-8")  # no rows: nothing to attach
        self.assertEqual(DOC, pane_feed.make(dict, dict, self.state, lambda: 1, item_id=proposals.item_id)
                         .snapshot()["remaining"])
        self.file.unlink()  # no document: remaining stays None
        self.assertIsNone(pane_feed.make(dict, dict, self.state, lambda: 2, item_id=proposals.item_id)
                          .snapshot()["remaining"])

    def test_non_callable_item_id_is_refused(self):
        for bad in (3, "id", b"id", [], {}):
            with self.subTest(bad=repr(bad)):
                self.assertEqual(pane_feed.Refused("argument"),
                                 pane_feed.make(dict, dict, self.state, lambda: 0, item_id=bad))
        self.assertIsInstance(pane_feed.make(dict, dict, self.state, lambda: 0, item_id=None), pane_feed.Feed)

    def test_normalizes_mappings_and_snapshots_are_stable_and_independent(self):
        board = MappingProxyType({"lanes_running": 2, "updated": 123, "label": "relative time"})
        topics = MappingProxyType({"group": "Work", "topics": [{"id": "one", "title": "Topic", "last_at": 122}]})
        self.file.write_text(json.dumps(DOC), encoding="utf-8")
        feed = self.feed(lambda: board, lambda: topics)
        expected = {"board": {"lanes_running": 2, "updated": 123}, "remaining": DOC,
                    "topics": {"group": "Work", "topics": [{"id": "one", "title": "Topic", "last_at": 122,
                                                           "summary": "", "current": False, "needs_you": False}]}}
        self.assertSnapshot(feed, expected)
        feed.snapshot()["topics"]["topics"][0]["title"] = "Changed"
        self.now = 60
        self.assertSnapshot(feed, expected)

    def test_bad_loads_are_canonical_and_failure_counters_are_numeric(self):
        def check(case):
            load, failures = case
            feed = self.feed(load, load)
            self.assertSnapshot(feed, EMPTY)
            self.assertEqual(feed.counters(), {"board": {"loads": 1, "failures": failures},
                                               "topics": {"loads": 1, "failures": failures},
                                               "remaining": {"loads": 1, "failures": 0}})

        each(self, ((broken, 1), (lambda: None, 1), (lambda: [("group", "List")], 1),
                    (lambda: {"group": "x" * (1024 * 1024)}, 0),
                    (lambda: {"lanes_running": True, "topics": [{"id": "bad id", "title": "x"}]}, 0)), check)

    def test_bad_clock_values_are_canonical_and_count_failures(self):
        def check(clock):
            feed = self.feed(clock=clock)
            self.assertSnapshot(feed, EMPTY)
            self.assertEqual(feed.counters(), dict.fromkeys(EMPTY, {"loads": 0, "failures": 1}))

        each(self, (broken, lambda: False, lambda: float("nan"), lambda: float("inf"), lambda: None), check)

    def test_each_source_uses_its_own_interval(self):
        calls = {name: [] for name in EMPTY}

        def load(name, result):
            calls[name].append(self.now)
            return result

        with mock.patch.object(remaining, "load_doc", side_effect=lambda _: load("remaining", (None, "missing"))):
            feed = self.feed(lambda: load("board", {}), lambda: load("topics", {}))
            for self.now in range(61):
                self.assertSnapshot(feed, EMPTY)

        self.assertEqual(calls, {"board": [0, 30, 60], "topics": list(range(0, 61, 5)),
                                 "remaining": list(range(0, 61, 10))})

    def test_missing_then_malformed_retains_good_document_without_expiry(self):
        feed = self.feed()
        self.assertSnapshot(feed, EMPTY)
        self.assertEqual(feed.counters()["remaining"], {"loads": 1, "failures": 0})
        self.file.write_text(json.dumps(DOC), encoding="utf-8")
        self.now = 10
        self.assertSnapshot(feed, {**EMPTY, "remaining": DOC})
        self.file.write_bytes(b"malformed")
        self.now = 20
        self.assertSnapshot(feed, {**EMPTY, "remaining": DOC})
        self.now = 10_000
        self.assertSnapshot(feed, {**EMPTY, "remaining": DOC})
        self.assertEqual(feed.counters()["remaining"], {"loads": 4, "failures": 2})
        self.file.unlink()
        self.now += 10
        self.assertSnapshot(feed, EMPTY)
        self.assertEqual(feed.counters()["remaining"], {"loads": 5, "failures": 2})

    def test_board_and_topics_expire_independently_after_failures(self):
        def load(value):
            if self.now:
                broken()
            return value

        feed = self.feed(lambda: load({"lanes_running": 1}), lambda: load({"group": "Work"}))
        loaded = {**EMPTY, "board": {"lanes_running": 1}, "topics": {"group": "Work", "topics": []}}
        self.assertSnapshot(feed, loaded)
        self.now = 300
        self.assertSnapshot(feed, loaded)
        without_topics = {**EMPTY, "board": loaded["board"]}
        self.now = 301
        self.assertSnapshot(feed, without_topics)
        self.now = 900
        self.assertSnapshot(feed, without_topics)
        self.now = 901
        self.assertSnapshot(feed, EMPTY)

    def test_hostile_state_directories_count_failures_without_opening_files(self):
        def check(path):
            feed = self.feed(state=path)
            self.assertSnapshot(feed, EMPTY)
            self.assertEqual(feed.counters()["remaining"], {"loads": 1, "failures": 1})

        with mock.patch.object(remaining, "open", create=True) as opened:
            each(self, (form for part in HOSTILE_PATH_PARTS
                        for form in (part, f"{self.base}\\{part}\\talk\\state")), check)
        opened.assert_not_called()
