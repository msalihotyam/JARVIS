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
        self.assertEqual(mods, {"dataclasses.dataclass", "hashlib", "re", "jarvis.talk_label"})
        for word in ("project_folders", "subprocess", "socket", "logging", "environ", "write"):
            self.assertNotIn(word, text)


if __name__ == "__main__":
    unittest.main()
