import ast
import importlib.util
from pathlib import Path
import unittest


def entry(**overrides):
    return {
        "id": 7, "source": "pc", "who": "salih", "kind": "text",
        "text": "Merhaba", "needs_you": False, "delivered": {},
        **overrides,
    }


class TalkMirrorTests(unittest.TestCase):
    def plan(self, **overrides):
        from jarvis.talk_mirror import plan_mirror

        return plan_mirror(entry(**overrides))

    def test_planner_exists(self):
        self.assertIsNotNone(importlib.util.find_spec("jarvis.talk_mirror"))

    def test_salih_pc_is_labelled_and_silent(self):
        self.assertEqual(self.plan(), [{
            "entry_id": 7, "view": "telegram", "kind": "text",
            "text": "Sen (PC): Merhaba", "silent": True,
        }])

    def test_salih_telegram_gets_phone_label_on_pc(self):
        action, = self.plan(source="telegram")
        self.assertEqual((action["view"], action["text"]), ("pc", "Telefon: Merhaba"))

    def test_jarvis_routes_to_both_views_and_only_alerts_when_needed(self):
        for needs_you in (False, True):
            with self.subTest(needs_you=needs_you):
                actions = self.plan(who="jarvis", needs_you=needs_you)
                self.assertEqual([a["view"] for a in actions], ["pc", "telegram"])
                self.assertEqual([a["silent"] for a in actions], [False, not needs_you])

    def test_long_text_splits_at_paragraph_boundary(self):
        first, second = "a" * 2500, "b" * 1500
        actions = self.plan(who="jarvis", text=first + "\n\n" + second,
                            delivered={"pc": True})
        self.assertEqual([a["text"] for a in actions],
                         ["(1/2) " + first + "\n\n", "(2/2) " + second])

    def assert_split(self, text, head, prefix="", **overrides):
        overrides.setdefault("delivered", {"pc": True})
        actions = self.plan(text=text, **overrides)
        parts = [a["text"] for a in actions]
        self.assertEqual(len(parts), 2)
        self.assertEqual(parts[0], f"{prefix}(1/2) {head}")
        self.assertTrue(all(len(part) <= 4000 for part in parts))
        rest = parts[1][len(f"{prefix}(2/2) "):]
        self.assertEqual(head + rest, text)
        return rest

    def test_separator_straddling_cut_splits_before_it(self):
        # jarvis, no label: capacity 4000 - (2 * 1 + 4) = 3994
        for separator in ("\n\n", "\r\n\r\n"):
            for inside in range(1, len(separator)):
                with self.subTest(separator=separator, inside=inside):
                    head = "a" * (3994 - inside)
                    rest = self.assert_split(head + separator + "b" * 10, head, who="jarvis")
                    self.assertEqual(rest, separator + "b" * 10)

    def test_separator_ending_at_cut_stays_with_first_part(self):
        for separator in ("\n\n", "\r\n\r\n"):
            with self.subTest(separator=separator):
                head = "a" * (3994 - len(separator)) + separator
                self.assertEqual(self.assert_split(head + "b" * 10, head, who="jarvis"), "b" * 10)

    def test_straddle_with_label_and_earlier_paragraph(self):
        # salih telegram -> pc label "Telefon: " (9): capacity 3985
        head = "a" * 100 + "\n\n" + "c" * 3882
        rest = self.assert_split(head + "\r\n\r\n" + "b" * 10, head, prefix="Telefon: ",
                                 who="salih", source="telegram", delivered={})
        self.assertEqual(rest, "\r\n\r\n" + "b" * 10)

    def test_newline_run_across_cut_keeps_whole_separator_in_first_part(self):
        head = "a" * 3992 + "\n\n"
        self.assertEqual(self.assert_split(head + "\nb" + "b" * 10, head, who="jarvis"),
                         "\nb" + "b" * 10)

    def test_cut_never_splits_a_crlf_pair(self):
        for middle in ("\n\r\n", "\r\n\n", "\r\n"):
            with self.subTest(middle=middle):
                # place the "\r" as the last char inside capacity 3994
                prefix = "a" * (3993 - middle.index("\r"))
                head = prefix + middle[:middle.index("\r")]
                rest = self.assert_split(prefix + middle + "b" * 10, head, who="jarvis")
                self.assertTrue(rest.startswith("\r\n"))

    def test_single_newline_is_not_a_paragraph_boundary(self):
        head = "a" * 3993 + "\n"
        tail = "b\nb\nb" + "b" * 10
        self.assertEqual(self.assert_split(head + tail, head, who="jarvis"), tail)

    def test_long_word_splits_and_every_part_keeps_pc_label(self):
        word = "x" * 4001
        actions = self.plan(text=word)
        self.assertEqual(len(actions), 2)
        segments = []
        for index, action in enumerate(actions, 1):
            prefix = f"Sen (PC): ({index}/2) "
            self.assertTrue(action["text"].startswith(prefix))
            self.assertLessEqual(len(action["text"]), 4000)
            segments.append(action["text"][len(prefix):])
        self.assertEqual("".join(segments), word)

    def test_voice_reply_audio_stays_on_request_view(self):
        from jarvis.talk_mirror import plan_mirror

        for source in ("pc", "telegram"):
            with self.subTest(source=source):
                actions = plan_mirror(entry(who="jarvis", source=source, kind="voice"),
                                      audio="reply-ref")
                by_view = {action["view"]: action for action in actions}
                other = "telegram" if source == "pc" else "pc"
                self.assertEqual(by_view[source]["kind"], "voice")
                self.assertEqual(by_view[source]["audio"], "reply-ref")
                self.assertEqual(by_view[other]["kind"], "text")
                self.assertEqual(by_view[other]["text"], "Merhaba")
                self.assertNotIn("audio", by_view[other])

    def test_delivered_views_are_skipped(self):
        self.assertEqual([a["view"] for a in self.plan(
            who="jarvis", delivered={"pc": False, "telegram": True},
        )], ["pc"])
        self.assertEqual(self.plan(who="jarvis", delivered={"pc": True, "telegram": True}), [])

    def test_unknown_source_or_kind_raises(self):
        for field in ("source", "kind"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.plan(**{field: "unknown"})

    def test_needs_you_is_reserved_for_jarvis(self):
        for who in ("salih", "system"):
            with self.subTest(who=who), self.assertRaises(ValueError):
                self.plan(who=who, needs_you=True)

    def test_planner_has_no_imports(self):
        source = Path(__file__).resolve().parents[1] / "jarvis" / "talk_mirror.py"
        tree = ast.parse(source.read_text(encoding="utf-8"))
        self.assertFalse(any(isinstance(node, (ast.Import, ast.ImportFrom))
                             for node in ast.walk(tree)))


class FenceSplitTests(unittest.TestCase):
    """TGFENCE1: a part boundary inside a fence closes it and reopens it in the next part."""

    def parts(self, text, **overrides):
        from jarvis.talk_mirror import plan_mirror

        overrides = {"who": "jarvis", "delivered": {"pc": True}, **overrides}
        texts = [a["text"] for a in plan_mirror(entry(text=text, **overrides))]
        self.assertTrue(all(len(part) <= 4000 for part in texts))
        for part in texts:  # every part carries whole fences only
            self.assertEqual(sum(line.lstrip(" ").startswith(("```", "~~~"))
                                 for line in part.split("\n")) % 2, 0, part[:80])
        return texts

    def test_neg_text_without_fence_splits_as_before(self):
        head = "metin `kod` ``x`` ```satir ici```\n\n```py\nx = 1\n```\n\n" + "a" * 2500 + "\n\n"
        tail = "b" * 1500
        self.assertEqual(self.parts(head + tail), ["(1/2) " + head, "(2/2) " + tail])
        word = "x" * 8000
        self.assertEqual(self.parts(word),
                         ["(1/3) " + word[:3994], "(2/3) " + word[3994:7988], "(3/3) " + word[7988:]])

    def test_long_fence_two_closed_parts(self):
        code = "".join(f"def f{i:03d}():\n    return {i}\n\n" for i in range(200))
        text = "Kod:\n\n```python\n" + code + "```\n\nBitti."
        first, second = self.parts(text)
        first, second = first.removeprefix("(1/2) "), second.removeprefix("(2/2) ")
        self.assertTrue(first.startswith("Kod:\n\n```python\n"))
        self.assertTrue(first.endswith("\n```"))
        self.assertTrue(second.startswith("\n```python\n"))
        self.assertEqual(first[:-3] + second[len("\n```python\n"):], text)

    def test_fence_closing_inside_the_part_moves_the_cut_past_it(self):
        text = "a" * 3000 + "\n\n```py\nx\n\ny\n```\n" + "b" * 1000
        self.assertEqual(self.parts(text), ["(1/2) " + text[:3017], "(2/2) " + "b" * 1000])

    def test_neg_opener_line_over_100_chars_splits_as_plain_text(self):
        from jarvis.talk_mirror import plan_mirror

        text = "Not:\n```" + "i" * 120 + "\n" + "satir\n" * 900 + "```\n"
        actions = plan_mirror(entry(text=text, who="jarvis", delivered={"pc": True}))
        self.assertEqual([a["text"] for a in actions], ["(1/2) " + text[:3994], "(2/2) " + text[3994:]])

    def test_long_fence_line_longer_than_a_part_is_cut_and_closed(self):
        text = "Kod:\n\n```python\nx = '" + "y" * 6000 + "'\n```"
        parts = self.parts(text)
        self.assertEqual(len(parts), 3)
        self.assertEqual(parts[0], "(1/3) Kod:\n\n")
        self.assertTrue(parts[1].startswith("(2/3) \n```python\nx = 'y") and parts[1].endswith("y\n```"))
        self.assertTrue(parts[2].startswith("(3/3) \n```python\ny"))
        self.assertEqual("".join(parts).replace("```python", "").count("y"), 6000)

    def test_fence_info_string_reopened(self):
        for opener, newline in (("```js linenums", "\n"), ("````md", "\n"), ("~~~ sh", "\n"), ("```py", "\r\n")):
            with self.subTest(opener=opener, newline=newline):
                marker = opener[:len(opener) - len(opener.lstrip(opener[0]))]
                text = "Not:" + newline + opener + newline + ("satir" + newline) * 900 + marker + newline
                first, second = self.parts(text)
                first, second = first.removeprefix("(1/2) "), second.removeprefix("(2/2) ")
                self.assertTrue(first.endswith(newline + marker))
                reopen = "\n" + opener + newline
                self.assertTrue(second.startswith(reopen + "satir"))
                self.assertEqual(first[:-len(marker)] + second[len(reopen):], text)

    def test_part_prefix_kept(self):
        text = "```sh\n" + "echo hi\n" * 1500 + "```"
        parts = self.parts(text, who="salih", delivered={})
        self.assertEqual(len(parts), 4)
        for index, part in enumerate(parts, 1):
            self.assertTrue(part.startswith(f"Sen (PC): ({index}/4) \n```sh\necho hi\n"), part[:40])
            self.assertTrue(part.endswith("echo hi\n```"))
        self.assertEqual(sum(part.count("echo hi\n") for part in parts), 1500)
