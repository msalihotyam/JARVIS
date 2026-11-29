"""FACETOPICSVIEW1B: the pure Konular rail view (jarvis/face/topics_view.py)."""
import ast
import copy
import unittest
from pathlib import Path

from jarvis.face import topics_view
from jarvis.face.timefmt import ago
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each

NOW = 1_800_000_000  # frozen clock: no wall-clock reads in these tests
EMPTY = {"groupLabel": "", "items": []}
SOURCE = Path(topics_view.__file__)
SPEC_DROPPED = ({chr(c) for c in range(0x20)} | {chr(c) for c in range(0x7F, 0xA0)}
                | set("\u200b\u200c\u200d\ufeff\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"))


class _Text(str):
    def __str__(self):
        return "hijacked"


class _Forged:
    """Not a str/dict/list, but its __class__ claims one (isinstance reads __class__)."""
    def __init__(self, cls):
        self._cls = cls

    @property
    def __class__(self):
        return self._cls


class _RaisingClass:
    @property
    def __class__(self):
        raise ValueError("boom")


def topic(tid="t1", title="Başlık", last_at=NOW - 60, **extra):
    return {"id": tid, "title": title, "last_at": last_at, **extra}


def view(*topics, group="Grup", tz=180):
    return topics_view.to_face({"group": group, "topics": list(topics)}, NOW, tz)


class CleanTests(unittest.TestCase):
    def test_removes_controls_bidi_and_zero_width(self):
        removed = ["\x00", "\x01", "\x1f", "\x7f", "\x80", "\x9f", "\u200b", "\u200c", "\u200d", "\ufeff",
                   "\u200e", "\u200f", "\u202a", "\u202b", "\u202c", "\u202d", "\u202e",
                   "\u2066", "\u2067", "\u2068", "\u2069"]
        each(self, removed, lambda ch: self.assertEqual(topics_view.clean(f"a{ch}b", 60), "ab"))

    def test_newlines_tabs_become_one_space_and_ends_strip(self):
        self.assertEqual(topics_view.clean("  a\n\tb \r\n  c  ", 60), "a b c")

    def test_limit_after_cleaning(self):
        self.assertEqual(topics_view.clean("\u202e" + "x" * 100, 60), "x" * 60)
        self.assertEqual(topics_view.clean("ab   cd", 4), "ab c")

    def test_non_str_is_empty_and_subclass_uses_str_value(self):
        each(self, [None, 1, 1.5, True, b"ab", ["a"], {"a": 1}], lambda v: self.assertEqual(topics_view.clean(v, 9), ""))
        out = topics_view.clean(_Text(" ab "), 9)
        self.assertEqual((out, type(out)), ("ab", str))

    def test_hostile_text_never_raises_and_keeps_no_spec_controls(self):
        def check(text):
            out = topics_view.clean(text, 140)
            self.assertIs(type(out), str)
            self.assertLessEqual(len(out), 140)
            self.assertFalse(set(out) & SPEC_DROPPED)
            self.assertEqual(out, out.strip(" "))
            self.assertNotIn("  ", out)
        each(self, HOSTILE_TEXT, check)


class ToFaceTests(unittest.TestCase):
    def test_item_shape(self):
        out = view(topic("a.b:c-1_", " Plan \n yap ", NOW - 7200, summary=" kısa\tözet ", current=True, needs_you=True))
        self.assertEqual(out, {"groupLabel": "Grup", "items": [{
            "topicId": "a.b:c-1_", "title": "Plan yap", "ageLabel": ago(NOW - 7200, NOW, 180),
            "summary": "kısa özet", "current": True, "needsYou": True}]})

    def test_group_label_cleaned_to_40(self):
        self.assertEqual(view(group="\u202e" + "g" * 50)["groupLabel"], "g" * 40)
        self.assertEqual(view(group=_Text("Ev"))["groupLabel"], "Ev")

    def test_flags_need_exact_true(self):
        for flag in (1, "true", "True", 1.0, [True], None):
            item = view(topic(current=flag, needs_you=flag))["items"][0]
            self.assertEqual((item["current"], item["needsYou"]), (False, False), flag)

    def test_order_newest_first_ties_and_invalid_keep_input_order(self):
        out = view(topic("bad1", last_at="x"), topic("old", last_at=NOW - 500), topic("tieA", last_at=NOW - 10),
                   topic("bad2", last_at=float("nan")), topic("tieB", last_at=NOW - 10.0), topic("new", last_at=NOW))
        self.assertEqual([i["topicId"] for i in out["items"]], ["new", "tieA", "tieB", "old", "bad1", "bad2"])

    def test_invalid_last_at_goes_last_with_ago_label(self):
        bad = [True, False, None, "1", float("nan"), float("inf"), float("-inf"), 10**400, [1]]
        def check(value):
            items = view(topic("bad", last_at=value), topic("ok", last_at=NOW - 5))["items"]
            self.assertEqual([i["topicId"] for i in items], ["ok", "bad"])
            self.assertEqual(items[1]["ageLabel"], ago(value, NOW, 180))
        each(self, bad, check)
        each(self, HOSTILE_NUMBERS, lambda v: self.assertEqual(len(view(topic(last_at=v))["items"]), 1))

    def test_invalid_last_at_never_sorted_by_its_number(self):
        # each pair is in input order but reversed numeric order: a value wrongly treated as valid would swap them
        pairs = [(False, True), (float("-inf"), float("inf")), (-(10**400), 10**400)]
        def check(pair):
            items = view(topic("first", last_at=pair[0]), topic("second", last_at=pair[1]))["items"]
            self.assertEqual([i["topicId"] for i in items], ["first", "second"])
        each(self, pairs, check)
        each(self, [True, float("inf"), 10**400], lambda bad: self.assertEqual(
            [i["topicId"] for i in view(topic("bad", last_at=bad), topic("neg", last_at=-5))["items"]], ["neg", "bad"]))

    def test_only_first_current_in_output_order(self):
        out = view(topic("old", last_at=NOW - 99, current=True), topic("new", last_at=NOW, current=True))
        self.assertEqual([(i["topicId"], i["current"]) for i in out["items"]], [("new", True), ("old", False)])

    def test_duplicate_id_keeps_first_in_input(self):
        out = view(topic("same", "Birinci", NOW - 99), topic("same", "İkinci", NOW))
        self.assertEqual([i["title"] for i in out["items"]], ["Birinci"])

    def test_skipped_topic_does_not_claim_its_id(self):
        out = view(topic("x", "  \u200b "), topic("x", "Gerçek"))
        self.assertEqual([i["title"] for i in out["items"]], ["Gerçek"])

    def test_ago_result_used_as_is(self):
        self.assertEqual(view(topic(last_at=NOW - 86400 * 3), tz="bad")["items"][0]["ageLabel"],
                         ago(NOW - 86400 * 3, NOW, "bad"))

    def test_tz_is_forwarded(self):
        then = NOW - 12 * 3600  # crosses local midnight under tz 180 but not under -600
        self.assertNotEqual(ago(then, NOW, 180), ago(then, NOW, -600))
        for tz in (180, -600):
            self.assertEqual(view(topic(last_at=then), tz=tz)["items"][0]["ageLabel"], ago(then, NOW, tz), tz)


class NegativeTests(unittest.TestCase):
    def test_bad_shapes(self):
        each(self, [None, [], "x", 1, (("topics", []),), object()],
             lambda v: self.assertEqual(topics_view.to_face(v, NOW), EMPTY))
        each(self, [None, {}, "x", ({"id": "a", "title": "b"},), 5],
             lambda v: self.assertEqual(topics_view.to_face({"topics": v}, NOW), EMPTY))
        out = topics_view.to_face({"group": "G", "topics": [None, 1, "t", ["id"], topic("ok")]}, NOW)
        self.assertEqual([i["topicId"] for i in out["items"]], ["ok"])
        self.assertEqual(out["groupLabel"], "G")

    def test_shape_matrix_every_field(self):
        big = "x" * (1 << 20)
        for field, value in [("title", None), ("title", 5), ("title", big), ("title", "a\u202eb\x00"),
                             ("title", _Text("T")), ("summary", None), ("summary", ["s"]), ("summary", big),
                             ("summary", "\u2066s\x00\u200b"), ("summary", _Text("S")), ("group", 7), ("group", big),
                             ("last_at", True), ("last_at", float("nan")), ("last_at", 10**400), ("last_at", big),
                             ("current", "yes"), ("needs_you", 1), ("id", _Text("t1")), ("id", 5), ("id", big),
                             ("id", "a\u202eb"), ("id", "a\x00")]:
            with self.subTest(field=field, value=repr(value)[:30]):
                raw = topic()
                group = value if field == "group" else "G"
                if field != "group":
                    raw[field] = value
                out = topics_view.to_face({"group": group, "topics": [raw]}, NOW)
                self.assertLessEqual(len(out["groupLabel"]), 40)
                for item in out["items"]:
                    self.assertLessEqual(len(item["title"]), 60)
                    self.assertLessEqual(len(item["summary"]), 140)
                    self.assertTrue(all(type(item[k]) is str for k in ("topicId", "title", "ageLabel", "summary")))
                    self.assertTrue(all(type(item[k]) is bool for k in ("current", "needsYou")))
                if field == "id" or (field == "title" and value in (None, 5)):
                    self.assertEqual(out["items"], [])
                else:
                    self.assertEqual(len(out["items"]), 1)
        self.assertEqual(view(topic(title="a\u202eb\x00"))["items"][0]["title"], "ab")
        self.assertEqual(view(topic(summary=_Text("S")))["items"][0]["summary"], "S")

    def test_raising_or_forged_class_never_raises(self):
        def check(fake):
            self.assertEqual(topics_view.clean(fake, 9), "")
            self.assertEqual(topics_view.to_face(fake, NOW), EMPTY)
            self.assertEqual(topics_view.to_face({"group": fake, "topics": fake}, NOW), EMPTY)
            out = topics_view.to_face({"group": "G", "topics": [fake, topic("ok", title=fake), topic("ok", summary=fake)]}, NOW)
            self.assertEqual([(i["topicId"], i["summary"]) for i in out["items"]], [("ok", "")])
        each(self, [_Forged(cls) for cls in (str, dict, list, int, 5, None)] + [_RaisingClass()], check)

    def test_forged_class_on_real_subclass_uses_true_type(self):
        class Text(str):
            __class__ = property(lambda self: int)
        class Topic(dict):
            __class__ = property(lambda self: str)
        class Topics(list):
            __class__ = property(lambda self: dict)
        out = topics_view.to_face(Topic(group=Text("G"), topics=Topics([Topic(topic("ok", Text("T")))])), NOW)
        self.assertEqual((out["groupLabel"], [(i["topicId"], i["title"]) for i in out["items"]]), ("G", [("ok", "T")]))

    def test_bad_ids_skipped(self):
        bad = ["", "a b", "a/b", "a\\b", "x" * 65, " a", "ş", None, 1, ["a"]]
        each(self, bad, lambda tid: self.assertEqual(view(topic(tid))["items"], []))
        self.assertEqual(view(topic("x" * 64))["items"][0]["topicId"], "x" * 64)

    def test_thousand_topics_keep_newest_thirty(self):
        raw = [topic(f"t{n}", f"T{n}", NOW - 1000 + n) for n in range(1000)]
        out = topics_view.to_face({"topics": raw}, NOW)
        self.assertEqual([i["topicId"] for i in out["items"]], [f"t{n}" for n in range(999, 969, -1)])

    def test_deterministic_and_input_not_mutated(self):
        values = {"group": "G", "topics": [topic("a", current=True), topic("b", last_at=NOW, current=True)]}
        before = copy.deepcopy(values)
        first, second = topics_view.to_face(values, NOW), topics_view.to_face(values, NOW)
        self.assertEqual(first, second)
        self.assertEqual(values, before)
        self.assertIsNot(first["items"][0], second["items"][0])

    def test_static_imports_only_re_and_timefmt(self):
        tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        imports = {(n.module if isinstance(n, ast.ImportFrom) else a.name)
                   for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names}
        self.assertLessEqual(imports, {"re", "jarvis.face.timefmt", "dataclasses"})
        self.assertNotIn("jarvis.face.port", imports)
        text = SOURCE.read_text(encoding="utf-8")
        for word in ("def heartbeat", "project_folders", "os.environ", "subprocess", "socket", "open("):
            self.assertNotIn(word, text)


if __name__ == "__main__":
    unittest.main()
