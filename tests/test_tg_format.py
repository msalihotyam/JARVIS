import ast
import pathlib
import sys
import unittest

from jarvis import tg_format
from jarvis.tg_format import table_to_pre, to_entities, validate_entities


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


def table(*rows):
    """Markdown lines of a table: header, separator, body."""
    lines = ["| " + " | ".join(r) + " |" for r in rows]
    return lines[:1] + ["|" + "---|" * len(rows[0])] + lines[1:]


class TgTableTests(unittest.TestCase):
    def refused(self, lines):
        """table_to_pre says no, and to_entities leaves the text as it was."""
        text = "\n".join(lines)
        self.assertIsNone(table_to_pre(lines), text[:80])
        self.assertEqual(to_entities(text), (text, []), text[:80])

    # negatives first

    def test_neg_table_too_wide_none(self):
        self.assertIsNotNone(table_to_pre(table(["a", "b"], ["x" * 15, "y" * 15])))  # 15 + 2 + 15 = 32
        self.refused(table(["a", "b"], ["x" * 15, "y" * 16]))
        # the widest cells may sit in different rows, or be the header
        self.refused(table(["a", "b"], ["x" * 15, "y"], ["x", "y" * 16]))
        self.refused(table(["h" * 33], ["x"]))
        self.assertIsNotNone(table_to_pre(table(["a"], ["漢" * 16])))
        self.refused(table(["a"], ["漢" * 16 + "x"]))

    def test_neg_table_too_many_rows_none(self):
        self.assertIsNotNone(table_to_pre(table(["a"], *[["x"]] * 15)))
        self.refused(table(["a"], *[["x"]] * 16))

    def test_neg_five_columns_none(self):
        self.assertIsNotNone(table_to_pre(table(list("abcd"), list("1234"))))
        self.refused(table(list("abcde"), list("12345")))

    def test_neg_malformed_table_plain(self):
        for lines in (
                ["| a | b |"], ["| a | b |", "|---|---|"], ["|---|---|", "| 1 | 2 |"],  # no separator or body
                ["| a | b |", "| 1 | 2 |", "| 3 | 4 |"],
                ["| a | b |", "|---|", "| 1 | 2 |"], ["| a |", "|---|---|", "| 1 | 2 |"],
                ["| a | b |", "|---|---|", "| 1 |"], ["| a | b |", "|---|---|", "| 1 | 2 | 3 |"],
                ["| a | b |", "|---|-x-|", "| 1 | 2 |"], ["| a | b |", "|---||", "| 1 | 2 |"],
                ["| a | b |", "|---|:|", "| 1 | 2 |"], ["| a | b |", "", "|---|---|", "| 1 | 2 |"],
                ["a", "---", "b"], ["a | b", "---", "1 | 2"]):
            self.refused(lines)
        self.assertIsNone(table_to_pre([]))
        self.assertIsNone(table_to_pre(["| a |", "|---|", "x"]))  # a body line without a pipe
        self.assertIsNone(table_to_pre(["a", "|---|", "| x |"]))
        # part of a refused table is never picked out as a table of its own
        self.refused(["| a | b |", "|---|---|", "| 1 |", "|---|", "| 2 |"])

    def test_neg_refused_table_keeps_markup(self):
        # whatever the reason, a refused table goes out character for character
        md = ["2*3", "4*5"]
        for lines in (
                table(list("abcde"), ["2*3", "4*5", "**b**", "`c`", "_i_"]),          # too many columns
                table(["**k**", "`c`"], ["_i_", "x" * 40], md),                       # too wide
                table(["*a*", "b"], *[md] * 16),                                      # too many rows
                table(["*a*", "**b**"]),                                              # no body row
                table(["a", "b"], md, ["*1*"]), table(["a", "b"], md + ["*6*"]),      # uneven rows
                ["| *a* | b | c |", "|---|---|", "| 2*3 | 4*5 |"],                    # separator does not match
                ["**a**", "|---|---|", "| 2*3 | 4*5 |"],                              # header without a pipe
                table(["*a*", "b"], ["👨\u200d👩\u200d👧", "**x**"]),                   # joined emoji
                table(["*a*", "b"], ["x\ty", "**x**"]),                               # unknown width
                table(["*a*", "b"], ["```c```", "**x**"], md),                        # code block inside a row
                table(["*a*", "b"], ["```", "**x**"], md),                            # marker that never closes
                table(["*a*", "[t](http://x.y)"], ["x" * 40, "__u__"])):
            self.refused(lines)
            self.refused([line + "\r" for line in lines])
            # the text around it is still formatted, and the offsets stay right
            text = "\n".join(lines)
            self.assertEqual(to_entities("*p* 😀\n" + text + "\n\n**q**"),
                             ("p 😀\n" + text + "\n\nq",
                              [ent("italic", 0, 1), ent("bold", 7 + len(text.encode("utf-16-le")) // 2, 1)]))

    def test_neg_refused_table_leaves_code_block(self):
        # a refused table inside a code block is code; a block opened in a row still becomes one
        body = "\n".join(table(list("abcde"), ["2*3", "4*5", "", "", ""]))
        self.assertEqual(to_entities("```\n" + body + "\n```"), (body, [ent("pre", 0, len(body))]))
        head = "| a | b |\n|---|---|\n| 2*3 | 4*5 |\n"
        self.assertEqual(to_entities(head + "| x | ```\ny*z*\n```"),
                         (head + "| x | y*z*", [ent("pre", len(head) + 6, 4)]))
        # a block that opens and closes in one row does not end the table, even with a block below
        row = head + "| ```c``` | *x* |"
        self.assertEqual(to_entities(row + "\n\n```\ny\n```"), (row + "\n\ny", [ent("pre", len(row) + 2, 1)]))

    def test_neg_span_running_into_table_keeps_cells(self):
        # a code block or an emphasis that reaches into a table never gets the cells parsed
        for text, want in (
                # an emphasis before backticks that close nothing, then the table
                ("*``a`b```\n|h|\n|-|\n|*v*|w|\n```z*",
                 ("*``ab``\n|h|\n|-|\n|*v*|w|\n```z*", [ent("code", 4, 1)])),
                ("**``a`b```\n|h|\n|-|\n|**v**|w|\n```z**",
                 ("**``ab``\n|h|\n|-|\n|**v**|w|\n```z**", [ent("code", 5, 1)])),
                ("_``a`b```\n|h|\n|-|\n|_v_|w|\n```z_",
                 ("_``ab``\n|h|\n|-|\n|_v_|w|\n```z_", [ent("code", 4, 1)])),
                # a stray marker in the text above closes in a cell; the rest of that row is literal too
                ("Wrap code in ``` like this:\n| Marker | Use |\n|---|---|\n| ``` | block |\n| **x** | bold |",
                 ("Wrap code in  like this:\n| Marker | Use |\n|---|---|\n|  | block |\n| **x** | bold |",
                  [ent("pre", 13, 41)])),
                ("a ``` b\n|h|k|\n|-|-|\n|``` *u*|`c`|\n|_x_|y|\n\n*z*",
                 ("a  b\n|h|k|\n|-|-|\n| *u*|`c`|\n|_x_|y|\n\nz", [ent("pre", 2, 16), ent("italic", 37, 1)])),
                # the block closes in the header line
                ("```\nx\n``` a | *b*\n|-|-|\n|*v*|w|", ("x a | *b*\n|-|-|\n|*v*|w|", [ent("pre", 0, 1)])),
                # a block inside the table, with an emphasis opened in one cell and closed after it
                ("|h|k|\n|-|-|\n|*a|```\ny\n```*|*v*|\n|**w**|z|",
                 ("|h|k|\n|-|-|\n|*a|y*|*v*|\n|**w**|z|", [ent("pre", 16, 1)])),
                # an emphasis before a block that closes in a row stops at the row
                ("*p ```\n|h|\n|-|\n|```*|*v*|\n|*w*|", ("*p |h|\n|-|\n|*|*v*|\n|*w*|", [ent("pre", 3, 9)])),
                # the block opens in the header line
                ("|*h*|```\n|-|\n```|*v*|", ("|*h*||-||*v*|", [ent("pre", 5, 3)])),
                # the row that closes the block has cells left: what follows is the same table
                ("```\n|h|\n|-|\n|x|``` c|d|\n|e|\n|-|\n|*v*|",
                 ("|h|\n|-|\n|x| c|d|\n|e|\n|-|\n|*v*|", [ent("pre", 0, 11)])),
                # one block closes at the end of a row and the next row opens another
                ("```\n|h|\n|-|\n|x|```\n```a|b\ny\n``` *v*|z",
                 ("|h|\n|-|\n|x|\na|b\ny *v*|z", [ent("pre", 0, 11), ent("pre", 12, 5)]))):
            self.assertEqual(to_entities(text), want, text)
            self.assertIsNone(validate_entities(*want), text)

    def test_neg_table_after_closing_fence_is_drawn(self):
        # the block ends in a row of its own table; the table below it is whole
        self.assertEqual(to_entities("```\n|a|\n|-|\n|x|```\n|h|\n|-|\n|*v*|"),
                         ("|a|\n|-|\n|x|\nh\n-\nv", [ent("pre", 0, 11), ent("pre", 12, 5)]))
        self.assertEqual(to_entities("```\nx\n```\n|h|\n|-|\n|*v*|"),
                         ("x\nh\n-\nv", [ent("pre", 0, 1), ent("pre", 2, 5)]))

    def test_neg_backtick_run_in_cell_counts_once(self):
        # the ``` in "`x```" belongs to an inline span and its tail, so the next one opens the block
        self.assertEqual(to_entities("|h|\n|-|\n|`x``` ```\ny\n```"),
                         ("|h|\n|-|\n|`x``` y", [ent("pre", 15, 1)]))
        self.assertEqual(to_entities("|h|\n|-|\n|*v*````\ny\n```\n*z*"),
                         ("|h|\n|-|\n|*v*`\ny\nz", [ent("pre", 12, 3), ent("italic", 16, 1)]))
        # the closer search and the parser agree on a run that is plain text
        self.assertEqual(to_entities("*``b a ``*"), ("``b a ``", [ent("italic", 0, 8)]))

    def test_row_ending_in_code_span_is_drawn(self):
        self.assertEqual(to_entities("h|`k`\n-|-\n1|2"), ("h  k\n-  -\n1  2", [ent("pre", 0, 14)]))

    def test_neg_tone_needs_modifier_base(self):
        for cell in ("漢🏽", "한🏽", "✅🏽", "😀🏽", "🏽🏽"):
            self.assertEqual(table_to_pre(table(["h"], [cell])), "h\n----\n" + cell, ascii(cell))
            self.refused(table(["h"], [cell * 16]))
        for cell in ("☝🏽", "👋🏿", "🤝🏻", "🫶🏼"):
            self.assertEqual(table_to_pre(table(["h"], [cell])), "h\n--\n" + cell, ascii(cell))
        self.assertIsNotNone(table_to_pre(table(["h"], ["👍🏽" * 16])))
        self.refused(table(["h"], ["☰" * 17]))
        self.refused(table(["h"], ["▶" * 17]))

    def test_crlf_after_table_stays(self):
        self.assertEqual(to_entities("*a*\r\n|h|\r\n|-|\r\n|1|\r\nnext\r\n"),
                         ("a\r\nh\n-\n1\r\nnext\r\n", [ent("italic", 0, 1), ent("pre", 3, 5)]))

    def test_neg_plain_rule_is_no_table(self):
        # a dash line without a pipe is a divider: formatting goes on, and a table below it is drawn
        self.assertEqual(to_entities("*a|b*\n---\n*c|d*"), ("a|b\n---\nc|d", [ent("italic", 0, 3), ent("italic", 8, 3)]))
        plain, ents = to_entities("**T**\n---\n" + "\n".join(table(["a"], ["2*3*"])))
        self.assertEqual((plain, ents), ("T\n---\na\n--\n23", [ent("bold", 0, 1), ent("pre", 6, 7)]))

    def test_neg_unknown_width_character_plain(self):
        for odd in ("a\tb", "a\x00b", "a\u200bb", "a\u200db", "a\u202eb", "a\u2028b", "\ud800", "a\rb"):
            self.refused(table(["h"], [odd]))

    def test_neg_fence_wins_over_table(self):
        rows = table(["a", "b"], ["1", "2"])
        body = "\n".join(rows)
        self.assertEqual(to_entities("```\n" + body + "\n```"), (body, [ent("pre", 0, len(body))]))
        text = "``` a | b\n---|---\n1 | 2\n```"
        self.assertIsNone(table_to_pre(text.split("\n")[:3]))
        self.assertEqual(to_entities(text)[0], " a | b\n---|---\n1 | 2")

    def test_neg_table_respects_entity_cap(self):
        text = "\n".join(table(["a"], ["1"]))
        plain, ents = to_entities("*w* " * 100 + "\n" + text)
        self.assertEqual((len(ents), plain), (100, "w " * 100 + "\n" + text))
        plain, ents = to_entities("*w* " * 99 + "\n" + text + "\n*x*")
        self.assertEqual((len(ents), plain), (100, "w " * 99 + "\na\n-\n1\n*x*"))

    def test_neg_table_scan_linear(self):
        for unit in ("| a | b |\n", "|---|---|\n", "| a |\n|---|\n", "| a |\n|---|\n| 1 |\n\n", "|", "-|", "\n",
                     "|a|\n|-|\n| *a | `b |\n", "|a|\n|-|\n| ``` |\n", "\\", "\\|", "`", "```\n|a|\n|-|\n",
                     "*``a`b```\n|h|\n|-|\n", "|a|\n|-|\n|x|```\n"):
            short, long = (unit * (size // len(unit)) for size in (2000, 8000))
            self.assertLess(work(long), 6 * work(short), unit)

    def test_table_fits_padded(self):
        want = "Name   Qty\n-----  ---\napple  3\nfig    120"
        self.assertEqual(table_to_pre(table(["Name", "Qty"], ["apple", "3"], ["fig", "120"])), want)
        # no outer pipes, alignment colons, indent and CRLF give the same block
        self.assertEqual(table_to_pre(["Name | Qty\r", ":-- | --:\r", "  apple|3\r", "fig |120 |"]), want)
        # empty cells, an escaped pipe, cell markup dropped
        self.assertEqual(table_to_pre(["| | x |", "|-|-|", "| **k** | `a\\|b` |", "| my_var_x | |"]),
                         "          x\n--------  ---\nk         a|b\nmy_var_x")
        # an escaped pipe at the end of a line is cell text; an all-empty column keeps its rule
        self.assertEqual(table_to_pre(["h | k", "-|-", "a | b\\|"]), "h  k\n-  --\na  b|")
        self.assertEqual(table_to_pre(["| a | |", "|-|-|", "| 1 | |"]), "a\n-  -\n1")

    def test_pipe_after_backslash_pairs_splits(self):
        # an even run of backslashes does not escape the pipe after it, an odd run does
        self.assertEqual(table_to_pre(["h | k", "-|-", "C:\\\\ | x"]), "h     k\n----  -\nC:\\\\  x")
        self.assertEqual(table_to_pre(["h | k", "-|-", "a\\\\|b"]), "h    k\n---  -\na\\\\  b")
        self.assertEqual(table_to_pre(["|h|", "|-|", "|a\\\\|"]), "h\n---\na\\\\")
        self.assertEqual(table_to_pre(["|h|", "|-|", "|a\\\\\\|b|"]), "h\n-----\na\\\\|b")
        self.assertEqual(table_to_pre(["|h|", "|-|", "|a\\\\\\|"]), "h\n----\na\\\\|")

    def test_empty_edge_rows_leave_no_newline(self):
        self.assertEqual(table_to_pre(table(["a", "b"], ["1", "2"], ["", ""], ["", ""])), "a  b\n-  -\n1  2")
        self.assertEqual(table_to_pre(table(["a"], [""], ["1"])), "a\n-\n\n1")  # an inner one stays
        self.assertEqual(table_to_pre(table(["", ""], ["1", "2"])), "-  -\n1  2")
        plain, ents = to_entities("\n".join(table(["a"], [""])) + "\nz")
        self.assertEqual((plain, ents), ("a\n-\nz", [ent("pre", 0, 3)]))

    def test_turkish_chars_width_one(self):
        self.assertEqual(table_to_pre(table(["Şehir", "ığüşöçİ"], ["Iğdır", "x"], ["Muş", "y"])),
                         "Şehir  ığüşöçİ\n-----  -------\nIğdır  x\nMuş    y")
        self.assertIsNotNone(table_to_pre(table(["a"], ["ğ" * 32])))
        self.assertIsNone(table_to_pre(table(["a"], ["ğ" * 33])))

    def test_display_width_marks_wide_emoji(self):
        for cell, width in (("s\u0327", 1), ("a\u20dd", 1), ("\u0e01\u0e34", 1), ("漢字", 4), ("ＡＢ", 4),
                            ("한", 2), ("か\u3099", 2), ("✅", 2), ("😀", 2), ("⚠", 2), ("⚠\ufe0f", 2),
                            ("1\ufe0f\u20e3", 2), ("©\ufe0f", 2), ("©\ufe0f\ufe0f", 2), ("👍🏽", 2), ("a🏽", 3), ("\ufe0f🏽", 2),
                            ("🇹🇷", 2), ("1\u00a0000", 5),
                            ("1\u202f0", 3), ("a_b·c", 5), ("–…│€₺", 5)):
            self.assertEqual(table_to_pre(table(["h"], [cell])), "h\n" + "-" * width + "\n" + cell, ascii(cell))

    def test_trigram_and_play_symbols_width_two(self):
        wide = [chr(c) for c in range(0x2630, 0x2638)] + ["\u25b6", "\u25c0"]
        cells = [(ch, 2) for ch in wide] + [(ch + "\ufe0f", 2) for ch in wide]  # the selector adds nothing
        cells += [(ch, 1) for ch in "\u25b5\u25b7\u25bf\u25c1\u262d"]  # neighbours stay narrow
        cells += [("\u2630\u2637", 4), ("\u25b6 x", 4)]
        for cell, width in cells:
            self.assertEqual(table_to_pre(table(["h"], [cell])), "h\n" + "-" * width + "\n" + cell, ascii(cell))
        # the padding of the next column follows the same width
        self.assertEqual(table_to_pre(table(["abc", "n"], ["\u2630", "1"], ["\u25b6", "2"])),
                         "abc  n\n---  -\n\u2630   1\n\u25b6   2")

    def test_table_becomes_pre_entity(self):
        text = "\n".join(["**Özet** 😀"] + table(["Ad", "Not"], ["Ali", "✅"], ["Ece", "*5*"]) + ["", "_son_"])
        plain, ents = to_entities(text)
        body = "Ad   Not\n---  ---\nAli  ✅\nEce  5"
        self.assertEqual(plain, "Özet 😀\n" + body + "\n\nson")
        self.assertEqual(ents, [ent("bold", 0, 4), ent("pre", 8, len(body)), ent("italic", 10 + len(body), 3)])
        self.assertIsNone(validate_entities(plain, ents))
        # two tables, text directly before and after
        one = "\n".join(table(["a"], ["1"]))
        plain, ents = to_entities("x\n" + one + "\ny\n" + one)
        self.assertEqual(plain, "x\na\n-\n1\ny\na\n-\n1")
        self.assertEqual(ents, [ent("pre", 2, 5), ent("pre", 10, 5)])
        # the length counts UTF-16 units: 😀 is two of them
        plain, ents = to_entities("\n".join(table(["a"], ["😀"])) + "\n*z*")
        self.assertEqual((plain, ents), ("a\n--\n😀\nz", [ent("pre", 0, 7), ent("italic", 8, 1)]))


if __name__ == "__main__":
    unittest.main()
