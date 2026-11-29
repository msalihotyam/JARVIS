"""FACETOPICSRC1: read-only topic source for PaneFeed from the focus store."""

import ast
import pathlib
import re
import unittest

from jarvis import talk_topics_src as src
from jarvis.talk_focus import Focus, FocusState
from tests.adversarial import HOSTILE_TEXT, each

SOURCE = pathlib.Path(src.__file__)
ID = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
KEYS = {"id", "title", "last_at", "summary", "current", "needs_you"}


def view(focus):
    return src.loader(FocusState(focus))()


class ShapeTests(unittest.TestCase):
    def assert_shape(self, out):
        self.assertEqual(set(out), {"group", "topics"})
        self.assertIsInstance(out["group"], str)
        self.assertLessEqual(len(out["topics"]), 64)
        for t in out["topics"]:
            self.assertEqual(set(t), KEYS)
            self.assertRegex(t["id"], ID)
            self.assertTrue(1 <= len(t["title"]) <= 400)
            self.assertIs(t["needs_you"], False)

    def test_focused_topic_and_project(self):
        out = view(Focus("JARVIS", "Bütçe planı"))
        self.assert_shape(out)
        self.assertEqual(out["group"], "JARVIS")
        [topic] = out["topics"]
        self.assertEqual(topic["title"], "Bütçe planı")
        self.assertIs(topic["current"], True)
        self.assertEqual((topic["summary"], topic["last_at"]), ("", ""))

    def test_id_is_stable_and_distinct(self):
        a, b = view(Focus(None, "a")), view(Focus(None, "b"))
        self.assertEqual(a["topics"][0]["id"], view(Focus("x", "a"))["topics"][0]["id"])
        self.assertNotEqual(a["topics"][0]["id"], b["topics"][0]["id"])

    def test_no_project_gives_empty_group(self):
        out = view(Focus(None, "t"))
        self.assertEqual(out["group"], "")
        self.assertEqual(len(out["topics"]), 1)

    def test_no_topic_gives_no_topics(self):
        for topic in ("", "   ", "\u202e\u200b", None, 5):
            with self.subTest(topic=repr(topic)):
                out = view(Focus("p", topic))
                self.assert_shape(out)
                self.assertEqual(out["topics"], [])

    def test_hostile_labels(self):
        def check(text):
            out = view(Focus(text, text))
            self.assert_shape(out)
            for t in out["topics"]:
                self.assertNotRegex(t["title"], "[\x00\u202a-\u202e\u2066-\u2069\ud800-\udfff]")
        each(self, HOSTILE_TEXT + ("x" * (1 << 20), "a\x00" * 1000), check)

    def test_hostile_group_is_cleaned(self):
        def check(text):
            out = view(Focus(text, "t"))
            self.assert_shape(out)
            self.assertNotRegex(out["group"], "[\x00-\x1f\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff\ud800-\udfff]")
        each(self, HOSTILE_TEXT + ("a\x00" * 1000,), check)
        self.assertEqual(view(Focus("\u202ePr\u200boj\x00 \n\t x\ufeff", "t"))["group"], "Proj x")

    # FACETOPICSRC1FIX: group/title are data, not the PC-title display form.
    def test_separators_come_back_unchanged(self):
        for text in ("jarvis.ai/v1:x", "a\\b@c", "C:\\dev\\JARVIS", "user@host:22/path"):
            with self.subTest(text=text):
                out = view(Focus(text, text))
                self.assertEqual(out["group"], text)
                self.assertEqual(out["topics"][0]["title"], text)

    def test_long_text_is_whole_no_ellipsis(self):
        for n in (41, 60, 399, 400):
            with self.subTest(n=n):
                out = view(Focus("p" * n, "a" * n))
                self.assertEqual(out["topics"][0]["title"], "a" * n)
                self.assertEqual(out["group"], "p" * n)
                self.assertNotIn("\u2026", out["group"] + out["topics"][0]["title"])

    def test_title_over_400_dropped(self):
        for n in (401, 1000):
            with self.subTest(n=n):
                self.assertEqual(view(Focus("p", "a" * n))["topics"], [])

    def test_length_counts_after_cleaning(self):
        padded = "\u200b" * 50 + "a" * 400 + "  \n " + "\ufeff" * 50
        self.assertEqual(view(Focus(None, padded))["topics"][0]["title"], "a" * 400)
        self.assertEqual(view(Focus(None, "a" * 200 + " " + "b" * 200))["topics"], [])

    def test_nfc_whitespace_and_case(self):
        out = view(Focus("İstanbul  Proje", "Bu\u0308tc\u0327e \t PLANI\n"))
        self.assertEqual(out["group"], "İstanbul Proje")
        self.assertEqual(out["topics"][0]["title"], "Bütçe PLANI")

    def test_hostile_str_subclass_is_read_as_plain_text(self):
        class Evil(str):
            def __iter__(self): raise RuntimeError("iter")
            def __len__(self): raise RuntimeError("len")
            def split(self, *a): raise RuntimeError("split")
            def encode(self, *a, **k): raise RuntimeError("encode")
        out = view(Focus(Evil("a.b"), Evil("c:d")))
        self.assertEqual(out["group"], "a.b")
        self.assertEqual(out["topics"][0]["title"], "c:d")
        self.assertEqual(out["topics"][0]["id"], view(Focus(None, "c:d"))["topics"][0]["id"])

    # FACETOPICSRC1FIX2: isinstance trusts __class__; type() does not.
    def test_class_spoofing_value_is_not_text(self):
        class Pretender:
            __class__ = str

        class Raising:
            @property
            def __class__(self):
                raise RuntimeError("class")

        class SubAsInt(str):
            __class__ = int

        for value in (Pretender(), Raising(), b"bytes", 5):
            with self.subTest(value=type(value).__name__):
                out = view(Focus(value, value))
                self.assert_shape(out)
                self.assertEqual((out["group"], out["topics"]), ("", []))
        out = view(Focus(SubAsInt("p"), SubAsInt("t")))
        self.assertEqual((out["group"], out["topics"][0]["title"]), ("p", "t"))

    def test_hostile_focus_field_reads_as_missing(self):
        class Field:
            def __init__(self, bad):
                self.bad = bad

            @property
            def project(self):
                if self.bad == "project":
                    raise ValueError("project")
                return "p"

            @property
            def topic(self):
                if self.bad == "topic":
                    raise RuntimeError("topic")
                return "t"

        self.assertEqual(view(Field("project"))["group"], "")
        self.assertEqual(view(Field("project"))["topics"][0]["title"], "t")
        self.assertEqual(view(Field("topic")), {"group": "p", "topics": []})

    def test_nfc_after_dropped_char(self):
        for gap in ("​", "‮", "﻿", "⁦"):
            with self.subTest(gap=repr(gap)):
                out = view(Focus("e" + gap + "́", "Bu" + gap + "̈tc" + gap + "̧e"))
                self.assertEqual(out["group"], "é")
                self.assertEqual(out["topics"][0]["title"], "Bütçe")
        hangul = view(Focus(None, "ᄀ​ᅡ"))["topics"][0]["title"]
        self.assertEqual(hangul, "가")

    def test_cap_counts_nfc_form(self):
        kept = view(Focus(None, "x" * 399 + "e​́"))["topics"]
        self.assertEqual(kept[0]["title"], "x" * 399 + "é")
        self.assertEqual(view(Focus(None, "x" * 400 + "e​́"))["topics"], [])

    def test_bad_focus_shapes(self):
        for focus in (None, object(), "text", {"project": "p", "topic": "t"}, Focus(["p"], {"t": 1})):
            with self.subTest(focus=repr(focus)[:80]):
                out = view(focus)
                self.assert_shape(out)
                self.assertEqual(out["topics"], [])

    def test_focus_change_is_read_live(self):
        state = FocusState(Focus(None, "a"))
        feed = src.loader(state)
        state._focus = Focus("P", "b")
        self.assertEqual(feed()["group"], "P")


class RefusalTests(unittest.TestCase):
    def test_bad_state_is_refused_not_raised(self):
        class Hostile:
            def __getattr__(self, name):
                raise RuntimeError("boom")
        for state in (None, 3, "x", {"focus": 1}, Hostile()):
            with self.subTest(state=repr(state)[:80]):
                out = src.loader(state)
                self.assertIsInstance(out, src.Refused)

    def test_store_error_propagates_from_callable(self):
        class Broken:
            @property
            def focus(self):
                raise OSError("store")
        feed = src.loader(Broken())
        self.assertTrue(callable(feed))
        with self.assertRaises(OSError):
            feed()


class StaticTests(unittest.TestCase):
    def test_imports_and_no_side_effects(self):
        text = SOURCE.read_text(encoding="utf-8")
        tree = ast.parse(text)
        mods = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                mods |= {a.name for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                mods |= {f"{node.module}.{a.name}" for a in node.names}
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                self.assertNotIn(node.func.id, {"open", "print", "exec", "eval"})
            elif isinstance(node, ast.FunctionDef):
                self.assertNotEqual(node.name, "heartbeat")
        self.assertEqual(mods, {"dataclasses.dataclass", "hashlib", "re", "unicodedata", "jarvis.talk_label"})
        for word in ("project_folders", "subprocess", "socket", "logging", "environ", "write"):
            self.assertNotIn(word, text)


if __name__ == "__main__":
    unittest.main()
