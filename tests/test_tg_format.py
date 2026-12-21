import ast
import pathlib
import unittest

from jarvis import tg_format
from jarvis.tg_format import to_entities, validate_entities


def ent(kind, offset, length):
    return {"type": kind, "offset": offset, "length": length}


class TgFormatTests(unittest.TestCase):
    # negatives first

    def test_neg_unknown_markup_kept_plain(self):
        text = "~~strike~~ [link](http://x.y) ||spoiler|| __under__ <b>x</b> 2 * 3 * 4"
        plain, ents = to_entities(text)
        self.assertEqual(plain, text)
        self.assertEqual(ents, [])
        for snake in ("my_var_name", "a_b c_d", "x_y_ z", "_a_b"):
            self.assertEqual(to_entities(snake), (snake, []))

    def test_neg_unmatched_star_kept(self):
        for text in ("**bold", "*a", "a * b", "** x**", "*x *", "_open", "`code", "```py\nx",
                     "``", "**\n**", "*a\nb*", "`a\nb`", "``` ```"):
            self.assertEqual(to_entities(text), (text, []), text)

    def test_neg_validate_refuses_text_link(self):
        plain = "hello"
        for kind in ("text_link", "url", "mention", "BOLD", None):
            self.assertIn("type", validate_entities(plain, [ent(kind, 0, 5)]))
        extra = dict(ent("pre", 0, 5), language="python")
        self.assertIn("keys", validate_entities(plain, [extra]))
        self.assertIn("keys", validate_entities(plain, ["bold"]))
        self.assertIn("not a list", validate_entities(plain, ent("bold", 0, 5)))

    def test_neg_validate_refuses_bad_offset(self):
        plain = "a😀"  # 3 UTF-16 code units
        self.assertIsNone(validate_entities(plain, [ent("bold", 0, 3)]))
        for bad in (ent("bold", 0, 4), ent("bold", -1, 2), ent("bold", 1, 0), ent("bold", 3, 1)):
            self.assertIn("outside", validate_entities(plain, [bad]), bad)
        for bad in (ent("bold", "0", 1), ent("bold", 0, 1.0), ent("bold", True, 1)):
            self.assertIn("integers", validate_entities(plain, [bad]), bad)
        self.assertIn("overlap", validate_entities("abcdef", [ent("bold", 0, 3), ent("italic", 2, 3)]))
        self.assertIn("overlap", validate_entities("abcdef", [ent("italic", 2, 3), ent("bold", 0, 3)]))
        self.assertIsNone(validate_entities("abcdef", [ent("bold", 0, 6), ent("italic", 2, 3)]))
        self.assertIsNone(validate_entities("abcdef", [ent("italic", 2, 3), ent("bold", 0, 6)]))
        self.assertIsNone(validate_entities("abcdef", [ent("bold", 0, 3), ent("code", 3, 3)]))
        self.assertIn("nest", validate_entities("abcdef", [ent("bold", 0, 6), ent("code", 2, 2)]))
        self.assertIn("nest", validate_entities("abcdef", [ent("pre", 0, 6), ent("italic", 2, 2)]))

    def test_neg_entity_cap_100(self):
        text = " ".join(f"*w{k}*" for k in range(105))
        plain, ents = to_entities(text)
        self.assertEqual(len(ents), 100)
        self.assertIsNone(validate_entities(plain, ents))
        self.assertTrue(plain.endswith("w99 *w100* *w101* *w102* *w103* *w104*"))
        # the cap holds for every kind and for nested spans
        for one in ("`c`", "```\nc\n```", "**b**", "_i_"):
            plain, ents = to_entities(" ".join(["*w*"] * 100 + [one]))
            self.assertEqual(len(ents), 100, one)
            self.assertTrue(plain.endswith(one), one)
        plain, ents = to_entities(" ".join(["*w*"] * 99 + ["**a *b* c**"]))
        self.assertEqual(len(ents), 100)
        self.assertTrue(plain.endswith("a *b* c"))
        too_many = [ent("bold", 0, 1)] * 101
        self.assertIn("more than 100", validate_entities("x", too_many))

    def test_bold_italic_code(self):
        plain, ents = to_entities("say **hi** to *you* and _me_ run `ls -la` now")
        self.assertEqual(plain, "say hi to you and me run ls -la now")
        self.assertEqual(ents, [ent("bold", 4, 2), ent("italic", 10, 3), ent("italic", 18, 2),
                                ent("code", 25, 6)])
        self.assertIsNone(validate_entities(plain, ents))
        plain, ents = to_entities("**a *b* c** and ***x***")
        self.assertEqual(plain, "a b c and x")
        self.assertEqual(ents, [ent("bold", 0, 5), ent("italic", 2, 1), ent("bold", 10, 1),
                                ent("italic", 10, 1)])
        self.assertIsNone(validate_entities(plain, ents))

    def test_fence_to_pre_drops_language(self):
        plain, ents = to_entities("see:\n```python\nprint(1)\nx = 2\n```\ndone")
        self.assertEqual(plain, "see:\nprint(1)\nx = 2\ndone")
        self.assertEqual(ents, [ent("pre", 5, 14)])
        self.assertNotIn("python", plain)
        for e in ents:
            self.assertEqual(set(e), {"type", "offset", "length"})
        self.assertEqual(to_entities("```\nraw\n```"), ("raw", [ent("pre", 0, 3)]))
        self.assertEqual(to_entities("```one line```"), ("one line", [ent("pre", 0, 8)]))

    def test_markup_inside_code_literal(self):
        plain, ents = to_entities("`**not bold** _x_` and ```\n*a* `b` **c**\n```")
        self.assertEqual(plain, "**not bold** _x_ and *a* `b` **c**")
        self.assertEqual(ents, [ent("code", 0, 16), ent("pre", 21, 13)])
        # code inside bold stays literal (Telegram forbids nesting with code/pre)
        plain, ents = to_entities("**a `b` c**")
        self.assertEqual(plain, "a `b` c")
        self.assertEqual(ents, [ent("bold", 0, 7)])
        # a closing marker inside a code span does not close the bold
        plain, ents = to_entities("**x `y**z` w**")
        self.assertEqual(plain, "x `y**z` w")
        self.assertEqual(ents, [ent("bold", 0, 10)])

    def test_utf16_offsets_emoji_and_turkish(self):
        plain, ents = to_entities("😀 **çığır** 👍🏽 *şöyle* `ü😀`")
        self.assertEqual(plain, "😀 çığır 👍🏽 şöyle ü😀")
        # 😀 = 2 units, 👍🏽 = 4 units, Turkish letters = 1 unit each
        self.assertEqual(ents, [ent("bold", 3, 5), ent("italic", 14, 5), ent("code", 20, 3)])
        self.assertIsNone(validate_entities(plain, ents))
        self.assertIn("outside", validate_entities(plain, [ent("code", 20, 4)]))

    def test_module_is_pure(self):
        tree = ast.parse(pathlib.Path(tg_format.__file__).read_text(encoding="utf-8"))
        names = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        names |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        self.assertEqual(names, {"re"})


if __name__ == "__main__":
    unittest.main()
