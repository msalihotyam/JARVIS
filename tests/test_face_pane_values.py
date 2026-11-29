"""Contract tests for the values crossing the face pane boundary."""

import json
import random
import unittest
from collections import UserDict
from time import perf_counter

from jarvis.face import pane_values as panes
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each


class Text(str):
    def __hash__(self):
        raise AssertionError("non-plain key was hashed")

    def __eq__(self, other):
        raise AssertionError("non-plain key was compared")


class Items(UserDict):
    """Supply keys that cannot be inserted into a dict."""

    def items(self):
        yield "group", "Topics"
        yield "lanes_running", 7
        yield from ROW.items()
        yield Text("id"), "ignore"


class BrokenItems(UserDict):
    def items(self):
        yield from super().items()
        raise ValueError("iteration failed")


class ListSubclass(list):
    pass


ROW = {"part": "Part", "work": "Work", "status": "Status", "tone": "normal"}
DOC = {"v": 1, "title": "Remaining", "updated": 1.0, "rows": [ROW]}
LANE = {"id": "lane", "doing": "Working", "since": 2.0}
TOPIC = {"id": "Topic._:-09", "title": "Title", "last_at": 3.0, "summary": "Summary",
         "current": True, "needs_you": True}
MB = "x" * (1024 * 1024)
WRONG = (None, {}, [[]], MB, Text("text"))
NOT_TEXT = WRONG + HOSTILE_NUMBERS[:-2] + (-1,)
NOT_NUMBER = WRONG + HOSTILE_NUMBERS[:2] + HOSTILE_NUMBERS[3:-1] + (-1,)
NOT_BOOL = WRONG + HOSTILE_NUMBERS[2:-1] + (-1, 0, 1, "true")
COUNTS = ("lanes_running", "lanes_max", "waiting_for_salih", "ready_count", "today_passed")
PERCENTS = ("usage_pct", "plan_pct", "projected_pct")
TIMES = ("reset_at", "updated")


class PaneValuesTests(unittest.TestCase):
    def test_board_fields_and_key_order(self):
        expected = dict.fromkeys(COUNTS, 1_000_000)
        expected.update(dict.fromkeys(PERCENTS, 200.0))
        expected.update(dict.fromkeys(TIMES, 4_102_444_800))
        expected.update(stale=False, lanes=[LANE], queue_head=["q"])
        original = dict(reversed(list(expected.items())), unknown="drop")
        result = panes.board(original)
        self.assertEqual(result, expected)
        self.assertEqual(list(result), list(expected))
        self.assertEqual(list(result["lanes"][0]), ["id", "doing", "since"])
        self.assertIs(type(result["plan_pct"]), float)
        self.assertIs(type(result["lanes"][0]["since"]), float)
        self.assertEqual(panes.board(dict.fromkeys(COUNTS + PERCENTS + TIMES, 0)),
                         dict.fromkeys(COUNTS + PERCENTS + TIMES, 0))
        cases = {key: NOT_NUMBER + (1_000_001, 1.0) for key in COUNTS}
        cases.update({key: NOT_NUMBER + (201,) for key in PERCENTS})
        cases.update({key: NOT_NUMBER + (4_102_444_801,) for key in TIMES})
        cases.update(stale=NOT_BOOL, lanes=tuple(v for v in NOT_TEXT if type(v) is not list),
                     queue_head=tuple(v for v in NOT_TEXT if type(v) is not list))
        for key, values in cases.items():
            with self.subTest(key=key):
                without_key = {k: v for k, v in expected.items() if k != key}
                each(self, values, lambda value: self.assertEqual(
                    panes.board({**original, key: value}), without_key))

    def test_board_entry_fields_and_caps(self):
        def check_lane(key, values, expected):
            each(self, values, lambda value: self.assertEqual(
                panes.board({"lanes": [{**LANE, key: value}, LANE]}), {"lanes": [*expected, LANE]}))

        check_lane("id", NOT_TEXT + ("", "x" * 65), [])
        check_lane("doing", NOT_TEXT + ("x" * 201,), [{**LANE, "doing": ""}])
        check_lane("since", NOT_NUMBER + (4_102_444_801,), [{"id": "lane", "doing": "Working"}])
        ids = [str(i) for i in range(30)]
        self.assertEqual(panes.board({"lanes": [[], None] + [{"id": i} for i in ids],
                                      "queue_head": [*NOT_TEXT, "", "x" * 65, *ids]}),
                         {"lanes": [{"id": i, "doing": ""} for i in ids[:16]], "queue_head": ids[:8]})
        text = "x" * 64
        self.assertEqual(panes.board({"queue_head": [text], "lanes": [{"id": text, "doing": "x" * 200}]}),
                         {"queue_head": [text], "lanes": [{"id": text, "doing": "x" * 200}]})

    def test_remaining_fields_and_strict_shape(self):
        values = {"v": NOT_NUMBER + (0, 2, 1.0), "title": NOT_TEXT + ("x" * 201,),
                  "updated": NOT_NUMBER + (4_102_444_801,), "rows": NOT_TEXT}
        for key, bad in values.items():
            with self.subTest(key=key):
                each(self, bad, lambda value: self.assertIsNone(panes.remaining({**DOC, key: value})))
                self.assertIsNone(panes.remaining({k: v for k, v in DOC.items() if k != key}))
        for key in ROW:
            with self.subTest(row_key=key):
                bad = NOT_TEXT + (("x" * 1001,) if key != "tone" else ("NORMAL", "", "other"))
                each(self, bad, lambda value: self.assertIsNone(
                    panes.remaining({**DOC, "rows": [ROW, {**ROW, key: value}]})))
                self.assertIsNone(panes.remaining({**DOC, "rows": [{k: v for k, v in ROW.items() if k != key}]}))
        each(self, ({**DOC, "extra": 0}, {**DOC, 0: 0}, {**DOC, "rows": [{**ROW, "extra": 0}]},
                    {**DOC, "rows": [{**ROW, 0: 0}]}, {**DOC, "rows": [ROW] * 20 + [None]}),
             lambda value: self.assertIsNone(panes.remaining(value)))
        for tone in ("normal", "needs_you", "later"):
            row = {"part": "", "work": "x" * 1000, "status": "", "tone": tone}
            source = {"rows": [dict(reversed(list(row.items())))], "updated": 4_102_444_800.0,
                      "title": "x" * 200, "v": 1}
            out = panes.remaining(source)
            self.assertEqual(out, source)
            self.assertEqual(list(out), ["v", "title", "updated", "rows"])
            self.assertEqual(list(out["rows"][0]), list(ROW))
            self.assertIs(type(out["updated"]), float)
        self.assertEqual(panes.remaining({**DOC, "title": "", "rows": []}), {**DOC, "title": "", "rows": []})

    def test_topic_fields_deduplication_and_key_order(self):
        def check(key, values, expected):
            with self.subTest(topic_key=key):
                each(self, values, lambda value: self.assertEqual(
                    panes.topics({"group": "g", "topics": [{**TOPIC, key: value}, {"id": "keep", "title": "Keep"}]}),
                    {"group": "g", "topics": [*expected,
                     {"id": "keep", "title": "Keep", "summary": "", "current": False, "needs_you": False}]}))

        check("id", NOT_TEXT + ("", "x" * 65, "bad id", "a/b", "ä", "x\n"), [])
        check("title", NOT_TEXT + ("", "x" * 401), [])
        check("last_at", NOT_NUMBER + (4_102_444_801,), [{k: v for k, v in TOPIC.items() if k != "last_at"}])
        check("summary", NOT_TEXT + ("x" * 1001,), [{**TOPIC, "summary": ""}])
        for key in ("current", "needs_you"):
            check(key, NOT_BOOL + (False,), [{**TOPIC, key: False}])
        each(self, NOT_TEXT + ("x" * 201,), lambda value: self.assertEqual(
            panes.topics({"group": value, "topics": [TOPIC]}), {"group": "", "topics": [TOPIC]}))
        each(self, NOT_TEXT, lambda value: self.assertEqual(
            panes.topics({"group": "g", "topics": value}), {"group": "g", "topics": []}))
        topic = {**TOPIC, "id": "x" * 64, "title": "x" * 400, "summary": "x" * 1000}
        source = {"group": "x" * 200, "topics": [[], {"id": topic["id"]}, {**topic, "unknown": 1},
                                                {**topic, "title": "Duplicate"}]}
        out = panes.topics(source)
        self.assertEqual(out, {"group": "x" * 200, "topics": [topic]})
        self.assertEqual(list(out), ["group", "topics"])
        self.assertEqual(list(out["topics"][0]), list(TOPIC))
        self.assertIs(type(out["topics"][0]["last_at"]), float)

    def test_mappings_and_iteration_failure(self):
        self.assertEqual(panes.board(Items()), {"lanes_running": 7})
        self.assertEqual(panes.topics(Items()), {"group": "Topics", "topics": []})
        self.assertEqual(panes.remaining(UserDict({**DOC, "rows": [UserDict(ROW)]})), DOC)
        self.assertEqual(panes.board(UserDict({"lanes": [UserDict(LANE)]})), {"lanes": [LANE]})
        self.assertEqual(panes.topics(UserDict({"topics": [UserDict(TOPIC)]})), {"group": "", "topics": [TOPIC]})

        class DocumentItems(UserDict):
            def items(self):
                yield from super().items()
                yield Text("extra"), 0

        self.assertIsNone(panes.remaining(DocumentItems(DOC)))
        self.assertIsNone(panes.remaining({**DOC, "rows": [DocumentItems(ROW)]}))
        for normalize, source, list_key, item in (
            (panes.board, {"updated": 1, "lanes": [LANE]}, "lanes", LANE),
            (panes.remaining, DOC, "rows", ROW),
            (panes.topics, {"group": "g", "topics": [TOPIC]}, "topics", TOPIC),
        ):
            with self.subTest(normalize=normalize.__name__):
                default = normalize(None)
                self.assertEqual(normalize(BrokenItems(source)), default)
                self.assertEqual(normalize({**source, list_key: [item, BrokenItems(item)]}), default)

    def test_plain_fresh_output_and_canonical_predicates(self):
        for normalize, canonical, source, key, entry in (
            (panes.board, panes.is_canonical_board, {"lanes": [LANE]}, "lanes", LANE),
            (panes.remaining, panes.is_canonical_remaining, DOC, "rows", ROW),
            (panes.topics, panes.is_canonical_topics, {"group": "", "topics": [TOPIC]}, "topics", TOPIC),
        ):
            with self.subTest(normalize=normalize.__name__):
                out = normalize(source)
                self.assertEqual(out, source)
                self.assertIsNot(out, source)
                self.assertIsNot(out[key], source[key])
                self.assertIsNot(out[key][0], entry)
                out[key][0].clear()
                out[key].clear()
                self.assertEqual(source[key], [entry])
                self.assertTrue(canonical(source))
                self.assertFalse(canonical(UserDict(source)))
                self.assertFalse(canonical({**source, key: [UserDict(entry)]}))
                wrapped = {**source, key: ListSubclass([entry])}
                self.assertEqual(normalize(wrapped), source)
                self.assertFalse(canonical(wrapped))
                self.assertFalse(canonical({**source, 0: 0}))
                self.assertFalse(canonical({**source, "extra": 0}))
                self.assertEqual(canonical(None), normalize is panes.remaining)
        self.assertTrue(panes.is_canonical_board({}))
        self.assertFalse(panes.is_canonical_topics({}))
        self.assertFalse(panes.is_canonical_remaining({"v": True, **{k: DOC[k] for k in ("title", "updated", "rows")}}))

        class EqualToEmpty(tuple):
            def __eq__(self, other):
                return other == ""

        non_plain = {"group": EqualToEmpty(), "topics": []}
        self.assertEqual(panes.topics(non_plain), non_plain)
        self.assertFalse(panes.is_canonical_topics(non_plain))

    def test_lookalike_leaves_are_not_canonical(self):
        class AlwaysEqual:
            def __eq__(self, other):
                return True

            __hash__ = None

        class EmptyText(str):
            pass

        def topics_with(**changes):
            return {"group": "", "topics": [{**TOPIC, **changes}]}

        self.assertTrue(panes.is_canonical_topics(topics_with()))
        self.assertTrue(panes.is_canonical_board({"lanes": [LANE]}))
        for leaf in (AlwaysEqual(), EmptyText("")):
            with self.subTest(leaf=type(leaf).__name__):
                self.assertFalse(panes.is_canonical_topics(topics_with(summary=leaf)))
                self.assertFalse(panes.is_canonical_topics({"group": leaf, "topics": []}))
                self.assertFalse(panes.is_canonical_board({"lanes": [{**LANE, "doing": leaf}]}))
        for key in ("current", "needs_you"):
            for leaf in (0, 0.0, 1, 1.0, AlwaysEqual()):
                with self.subTest(key=key, leaf=leaf):
                    self.assertFalse(panes.is_canonical_topics(topics_with(**{key: leaf})))
        self.assertFalse(panes.is_canonical_board({"usage_pct": True}))

    def test_large_lists_respect_caps_within_five_seconds(self):
        examples = (
            (panes.board, {"lanes": [LANE] * 100_000}, "lanes", [LANE] * 16),
            (panes.remaining, {**DOC, "rows": [ROW] * 100_000}, "rows", [ROW] * 20),
            (panes.topics, {"topics": [{"id": str(i), "title": "T"} for i in range(100_000)]}, "topics",
             [{"id": str(i), "title": "T", "summary": "", "current": False, "needs_you": False} for i in range(64)]),
        )
        for normalize, source, key, expected in examples:
            with self.subTest(normalize=normalize.__name__):
                started = perf_counter()
                self.assertEqual(normalize(source)[key], expected)
                self.assertLess(perf_counter() - started, 5.0)

    def test_random_trees_are_idempotent_json_and_canonical(self):
        rng = random.Random(32)
        leaves = (None, True, False, 0, 1, 2, -1, 1.0, 200.5, "normal", "title", *HOSTILE_NUMBERS, *HOSTILE_TEXT[:8])
        keys = sorted(set(DOC) | set(ROW) | set(LANE) | set(TOPIC) | set(COUNTS + PERCENTS + TIMES)
                      | {"group", "topics", "lanes", "stale", "queue_head", "extra"})

        def tree(depth):
            kind = rng.randrange(3) if depth else 0
            if kind == 1:
                return [tree(depth - 1) for _ in range(rng.randrange(5))]
            if kind == 2:
                return {rng.choice(keys): tree(depth - 1) for _ in range(rng.randrange(5))}
            return rng.choice(leaves)

        for normalize, canonical, sample in (
            (panes.board, panes.is_canonical_board, {"lanes": [LANE], "queue_head": ["q"], "updated": 1}),
            (panes.remaining, panes.is_canonical_remaining, DOC),
            (panes.topics, panes.is_canonical_topics, {"group": "", "topics": [TOPIC]}),
        ):
            for index in range(300):
                source = tree(4) if index % 2 == 0 else {**sample, rng.choice(tuple(sample)): tree(3)}
                with self.subTest(normalize=normalize.__name__, index=index):
                    out = normalize(source)
                    self.assertEqual(normalize(out), out)
                    self.assertTrue(canonical(out))
                    self.assertIsInstance(canonical(source), bool)
                    json.dumps(out, allow_nan=False)
