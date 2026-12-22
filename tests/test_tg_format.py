import ast
import pathlib
import sys
import unittest

from jarvis import tg_format
from jarvis.tg_format import to_entities, validate_entities


def ent(kind, offset, length):
    return {"type": kind, "offset": offset, "length": length}


class _Sliced(str):
    """Counts the characters read out of the text by indexing/slicing, slices of slices included."""

    def __getitem__(self, key):
        part = _Sliced(str.__getitem__(self, key))
        part.tally = self.tally
        self.tally[0] += len(part)
        return part


def work(text):
    """Python lines run inside tg_format plus characters sliced out of text; no clock."""
    lines = [0]

    def tracer(frame, event, arg):
        if frame.f_code.co_filename != tg_format.__file__:
            return None
        if event == "line":
            lines[0] += 1
        return tracer

    s, old = _Sliced(text), sys.gettrace()
    s.tally = [0]
    sys.settrace(tracer)
    try:
        to_entities(s)
    finally:
        sys.settrace(old)
    return lines[0] + s.tally[0]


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
        for kind in ("text_link", "url", "mention", "BOLD", None, ["bold"], {}, {"bold"}, 1, ("bold",)):
            self.assertIn("type", validate_entities(plain, [ent(kind, 0, 5)]), kind)
        for bad_plain in (None, b"hello", 5):
            self.assertIn("not a string", validate_entities(bad_plain, [ent("bold", 0, 1)]))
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

    def test_neg_unclosed_runs_scan_linear(self):
        # every failed opener used to rescan to the end of the line (quadratic, ~16x here); 4x text
        # must cost < 6x work; both sizes are past the 100-entity cap
        units = ("_a", " _a", "(_a", "*a**", "* ", "*", "**a ", "`a", "``` _", '{"snake_key": "x_y", ',
                 "**x " + "_a" * 40 + " x** ", "**x " + "`a `` " * 20 + "x** ")
        for unit in units:
            short = unit * (2000 // len(unit) + 1)
            long = unit * (8000 // len(unit) + 1)
            self.assertLess(work(long), 6 * work(short), unit[:20])
        # outputs are unchanged: a long unclosed run is still literal, a closed one still formats
        self.assertEqual(to_entities("_a" * 3000), ("_a" * 3000, []))
        self.assertEqual(to_entities("_a" * 3000 + " *b*"), ("_a" * 3000 + " b", [ent("italic", 6001, 1)]))
        self.assertEqual(to_entities(" _a" * 3000 + " _b_"), (" " + "a _a" + " _a" * 2998 + " _b", [ent("italic", 1, 9001)]))

    def test_neg_far_closer_rejected_openers_linear(self):
        # a rejected opener used to copy up to its far closer before the cheap checks (quadratic,
        # ~15x here); 4x text must cost < 6x work, nested inner text included
        builds = (lambda k: "x" + "_a" * k + "_ ",            # alnum before every opener
                  lambda k: "ş" + "_ş" * k + "_ ",  # unicode letter before
                  lambda k: "1" + "_1" * k + "_",
                  lambda k: "*b* " * 100 + " _a" * k + "_ ",  # entity cap used up
                  lambda k: " _a" * k + " _",                 # whitespace before the closer
                  lambda k: " _a" * k + " _",
                  lambda k: "**x" + "_a" * k + "_ y**")       # inside an accepted bold
        for build in builds:
            self.assertLess(work(build(4000)), 6 * work(build(1000)), repr(build(2)))
        # outputs are unchanged: rejected openers stay literal, accepted ones still format
        for text in ("x_a_a_a_ ", " _a _a _", " _a _", "1_1_1_"):
            self.assertEqual(to_entities(text), (text, []), text)
        plain, ents = to_entities("*b* " * 100 + " _a_a_ ")
        self.assertEqual(plain, "b " * 100 + " _a_a_ ")
        self.assertEqual(len(ents), 100)
        self.assertEqual(to_entities("**x_a_a_ y**"), ("x_a_a_ y", [ent("bold", 0, 8)]))
        self.assertEqual(to_entities("a _b c_ d"), ("a b c d", [ent("italic", 2, 3)]))

    def test_neg_lone_surrogate_never_raises(self):
        self.assertEqual(to_entities("x\ud800y"), ("x\ud800y", []))
        self.assertEqual(to_entities("**\ud800**"), ("\ud800", [ent("bold", 0, 1)]))
        plain, ents = to_entities("\udfff `c\ud800` *i* ```\n\ud83d\n```")
        self.assertEqual(plain, "\udfff c\ud800 i \ud83d")
        self.assertEqual(ents, [ent("code", 2, 2), ent("italic", 5, 1), ent("pre", 7, 1)])
        self.assertIsNone(validate_entities(plain, ents))
        self.assertIsNone(validate_entities("x\ud800", []))
        self.assertIsNone(validate_entities("x\ud800", [ent("bold", 1, 1)]))
        self.assertIn("outside", validate_entities("x\ud800", [ent("bold", 1, 2)]))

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
        self.assertEqual(to_entities("**a `*b*` c**"), ("a `*b*` c", [ent("bold", 0, 9)]))
        self.assertEqual(to_entities("*x ```_y_``` z*"), ("x ```_y_``` z", [ent("italic", 0, 13)]))
        # an unclosed tick or fence inside bold/italic is plain text; markup after it still counts
        self.assertEqual(to_entities("**a ` *b* c**"), ("a ` b c", [ent("bold", 0, 7), ent("italic", 4, 1)]))
        self.assertEqual(to_entities("*x ``` _y_ z*"), ("x ``` y z", [ent("italic", 0, 9), ent("italic", 6, 1)]))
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
